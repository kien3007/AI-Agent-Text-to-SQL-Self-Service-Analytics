"""
SQLAlchemy Generic Database Client.
Hỗ trợ kết nối và truy vấn đa cơ sở dữ liệu qua SQLAlchemy:
- PostgreSQL (postgresql://...)
- MySQL (mysql://...)
- SQLite (sqlite:///...)
- ClickHouse, Snowflake, SQL Server và bất kỳ dialect nào có SQLAlchemy driver.
"""

import re
import logging
from contextlib import contextmanager
from typing import Dict, Any, List, Tuple, Optional
import sqlalchemy
from sqlalchemy import create_engine, text, inspect
from app.db.base_client import BaseDatabaseClient

logger = logging.getLogger("SQLAlchemyClient")

# Ánh xạ tên dialect SQLAlchemy -> sqlglot
_SQLGLOT_DIALECTS = {"mssql": "tsql", "postgresql": "postgres", "mariadb": "mysql"}


class SQLAlchemyClient(BaseDatabaseClient):
    """Client CSDL linh hoạt hỗ trợ mọi hệ quản trị CSDL qua SQLAlchemy Engine."""

    def __init__(self, connection_url: str, default_schema: Optional[str] = None, **kwargs):
        self.connection_url = connection_url
        self.default_schema = default_schema
        self.engine = create_engine(connection_url, pool_pre_ping=True, **kwargs)
        self.dialect_name = self.engine.dialect.name.lower()
        self.sql_dialect = _SQLGLOT_DIALECTS.get(self.dialect_name, self.dialect_name)

    def get_tables(self, schema: Optional[str] = None) -> List[str]:
        """Lấy toàn bộ tên bảng và view trong database (hỗ trợ schema trong MSSQL/PostgreSQL)."""
        try:
            inspector = inspect(self.engine)
            target_schema = schema or self.default_schema
            tables = inspector.get_table_names(schema=target_schema)
            try:
                views = inspector.get_view_names(schema=target_schema)
                tables.extend([v for v in views if v not in tables])
            except Exception:
                pass

            # Nếu là MSSQL hoặc PostgreSQL mà chưa có bảng ở schema mặc định, tự động quét qua các business schemas
            if not tables and not target_schema and any(d in self.dialect_name for d in ("mssql", "sqlserver", "postgresql")):
                try:
                    all_schemas = inspector.get_schema_names()
                    system_schemas = {
                        "sys", "information_schema", "guest", "db_owner", "db_securityadmin",
                        "db_ddladmin", "db_backupoperator", "db_datareader", "db_datawriter",
                        "db_denydatareader", "db_denydatawriter", "cdc", "db_accessadmin", "pg_catalog"
                    }
                    business_schemas = [s for s in all_schemas if s.lower() not in system_schemas]
                    for s in business_schemas:
                        s_tables = inspector.get_table_names(schema=s)
                        tables.extend([f"{s}.{t}" for t in s_tables])
                except Exception:
                    pass

            return tables
        except Exception as e:
            logger.error(f"Lỗi lấy danh sách bảng qua SQLAlchemy: {e}")
            return []

    @contextmanager
    def _readonly_connection(self):
        """
        Kết nối trong transaction chỉ-đọc (khi dialect hỗ trợ) và LUÔN rollback khi kết thúc,
        để mọi thay đổi lọt qua guardrail cũng không được commit.
        Lưu ý: nên cấu hình connection URL bằng tài khoản DB chỉ có quyền đọc (defense-in-depth).
        """
        with self.engine.connect() as conn:
            try:
                if self.dialect_name in ("postgresql", "mysql", "mariadb"):
                    conn.execute(text("SET TRANSACTION READ ONLY"))
                elif self.dialect_name == "sqlite":
                    conn.execute(text("PRAGMA query_only = ON"))
            except Exception as e:
                logger.debug(f"Không bật được chế độ read-only cho {self.dialect_name}: {e}")
            try:
                yield conn
            finally:
                conn.rollback()

    def execute_query(self, sql: str, max_rows: int = 1000) -> Tuple[List[str], List[Tuple]]:
        """Thực thi câu truy vấn SQL chỉ đọc và trả về (columns, rows)."""
        cleaned_sql = sql.strip().rstrip(";")
        with self._readonly_connection() as conn:
            result = conn.execute(text(cleaned_sql))
            cols = list(result.keys())
            rows = result.fetchmany(max_rows)
            return cols, [tuple(r) for r in rows]

    def execute_query_dict(self, sql: str, max_rows: int = 1000) -> List[Dict[str, Any]]:
        """Thực thi truy vấn chỉ đọc và trả về danh sách dictionary."""
        cleaned_sql = sql.strip().rstrip(";")
        with self._readonly_connection() as conn:
            result = conn.execute(text(cleaned_sql))
            rows = result.mappings().fetchmany(max_rows)
            return [dict(r) for r in rows]

    def explain_query(self, sql: str) -> Dict[str, Any]:
        """EXPLAIN kế hoạch truy vấn theo dialect, trả về dict thống nhất với DuckDBClient."""
        cleaned_sql = sql.strip().rstrip(";")
        base = {"success": True, "cardinality": 0, "bytes_scanned": 0, "raw_explain": ""}
        if "mssql" in self.dialect_name:
            # SQL Server không hỗ trợ EXPLAIN; chỉ kiểm tra biên dịch bằng SET PARSEONLY không khả dụng qua pymssql
            base["raw_explain"] = "EXPLAIN không hỗ trợ trên SQL Server; bỏ qua ước tính chi phí."
            return base
        try:
            with self._readonly_connection() as conn:
                res = conn.execute(text(f"EXPLAIN {cleaned_sql}")).fetchall()
            lines = [str(r[0]) if len(r) == 1 else " | ".join(str(v) for v in r) for r in res]
            explain_text = "\n".join(lines)
            m = re.search(r"rows=(\d+)", explain_text)
            base["cardinality"] = int(m.group(1)) if m else 0
            base["raw_explain"] = explain_text[:2000]
            return base
        except Exception as e:
            return {"success": False, "error": str(e), "cardinality": 0, "bytes_scanned": 0, "raw_explain": ""}

    def get_columns(self, table_name: str, schema: Optional[str] = None) -> Optional[List[str]]:
        """Lấy danh sách cột của bảng qua SQLAlchemy Inspector."""
        try:
            cols = inspect(self.engine).get_columns(table_name, schema=schema or self.default_schema)
            return [c["name"] for c in cols] or None
        except Exception as e:
            logger.debug(f"Không lấy được cột của bảng {table_name}: {e}")
            return None

    def get_distinct_categories(
        self,
        table_name: Optional[str] = None,
        categorical_columns: Optional[List[str]] = None,
        max_distinct: int = 50
    ) -> Dict[str, List[Any]]:
        """Trích xuất các giá trị phân loại thực tế cho các cột chuỗi (tương thích cả MSSQL TOP và PostgreSQL/MySQL LIMIT)."""
        distinct_vals: Dict[str, List[Any]] = {}
        tables = [table_name] if table_name else self.get_tables()
        if not tables:
            return distinct_vals

        inspector = inspect(self.engine)
        for t in tables[:5]:
            try:
                schema_part, actual_tbl = (t.split(".", 1) if "." in t else (self.default_schema, t))
                cols = inspector.get_columns(actual_tbl, schema=schema_part)
                target_cols = categorical_columns or [
                    c["name"] for c in cols 
                    if any(t_name in str(c["type"]).lower() for t_name in ("varchar", "text", "string", "char"))
                    and not c["name"].lower().endswith(("_id", "_guid", "uuid"))
                ]
                with self.engine.connect() as conn:
                    for col in target_cols[:5]:
                        if "mssql" in self.dialect_name:
                            q = text(f"SELECT DISTINCT TOP ({max_distinct}) [{col}] FROM [{schema_part}].[{actual_tbl}] WHERE [{col}] IS NOT NULL" if schema_part else f"SELECT DISTINCT TOP ({max_distinct}) [{col}] FROM [{actual_tbl}] WHERE [{col}] IS NOT NULL")
                        else:
                            q = text(f"SELECT DISTINCT {col} FROM {t} WHERE {col} IS NOT NULL LIMIT {max_distinct}")
                        rows = conn.execute(q).fetchall()
                        vals = [r[0] for r in rows if r[0] is not None]
                        if vals:
                            distinct_vals[f"{t}.{col}"] = vals
            except Exception as e:
                logger.warning(f"Lỗi lấy categories cho bảng {t}: {e}")
        return distinct_vals

    def close(self):
        """Đóng connection pool."""
        self.engine.dispose()
