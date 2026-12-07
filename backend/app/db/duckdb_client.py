"""
DuckDB Client Module.
Client kết nối và thực thi truy vấn phân tích (OLAP) trên DuckDB Embedded Engine.
- Không cần server daemon/Docker
- Chạy in-process với hiệu năng Vectorized Columnar Engine
- Hỗ trợ an toàn đa luồng ở chế độ read-only
"""

import os
import re
import sys
import logging
from typing import Dict, Any, List, Tuple, Optional
from pathlib import Path
import duckdb
from app.db.base_client import BaseDatabaseClient

logger = logging.getLogger("DuckDBClient")

# Cấu hình cho mọi kết nối CHỈ ĐỌC: chặn truy cập file/mạng bên ngoài (COPY TO, ATTACH,
# read_csv('/etc/passwd'), httpfs...). Chế độ read_only của DuckDB không chặn COPY ... TO.
READONLY_CONFIG = {"enable_external_access": False}


def connect_readonly(db_path: str) -> duckdb.DuckDBPyConnection:
    """Mở kết nối DuckDB chỉ đọc, không truy cập được tài nguyên bên ngoài."""
    return duckdb.connect(db_path, read_only=True, config=dict(READONLY_CONFIG))


class DuckDBClient(BaseDatabaseClient):
    """
    Client kết nối DuckDB tối ưu cho Text-to-SQL Self-Service Analytics.
    Cung cấp:
    - Thực thi SQL phân tích với giới hạn kết quả an toàn.
    - EXPLAIN kế hoạch thực thi cho Plan Validator & Safety Guardrails.
    - Tự động phát hiện và trích xuất danh mục giá trị thực tế cho Semantic Layer.
    """

    def __init__(self, db_path: Optional[str] = None, read_only: bool = True):
        current_dir = Path(__file__).resolve().parent
        backend_dir = current_dir.parent.parent
        project_root = backend_dir.parent

        if db_path:
            self.db_path = str(Path(db_path).resolve()) if not Path(db_path).is_absolute() else db_path
        else:
            default_path = project_root / "data" / "warehouse.duckdb"
            env_path = os.getenv("DUCKDB_PATH")
            if env_path:
                self.db_path = str(Path(env_path).resolve())
            else:
                self.db_path = str(default_path)

        self.read_only = read_only

    sql_dialect = "duckdb"

    def get_connection(self, read_only: Optional[bool] = None) -> duckdb.DuckDBPyConnection:
        """Tạo kết nối tới database DuckDB."""
        ro = self.read_only if read_only is None else read_only
        
        # Nếu file chưa tồn tại thì không thể mở ở chế độ read_only=True
        if not os.path.exists(self.db_path) and ro:
            ro = False
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)

        if ro:
            return connect_readonly(self.db_path)
        return duckdb.connect(self.db_path, read_only=False)

    def get_tables(self) -> List[str]:
        """Lấy danh sách các bảng/views người dùng trong DuckDB."""
        conn = self.get_connection(read_only=True)
        try:
            rows = conn.execute("SHOW TABLES;").fetchall()
            return [r[0] for r in rows]
        except Exception:
            return []
        finally:
            conn.close()

    def execute_query(self, sql: str, max_rows: int = 1000) -> Tuple[List[str], List[Tuple]]:
        """
        Thực thi câu truy vấn SQL an toàn.
        Trả về (tên_các_cột, danh_sách_dòng_kết_quả).
        """
        cleaned_sql = sql.strip().strip(";")
        is_write = cleaned_sql.lstrip().upper().startswith(("CREATE", "INSERT", "UPDATE", "DELETE", "DROP", "ALTER"))
        conn = self.get_connection(read_only=False if is_write else self.read_only)
        try:
            rel = conn.sql(cleaned_sql)
            columns = rel.columns if hasattr(rel, "columns") else []
            rows = rel.fetchmany(max_rows) if rel is not None else []
            return columns, list(rows)
        finally:
            conn.close()

    def execute_query_dict(self, sql: str, max_rows: int = 1000) -> List[Dict[str, Any]]:
        """Thực thi câu truy vấn và trả về danh sách Dictionary."""
        cleaned_sql = sql.strip().strip(";")
        conn = self.get_connection(read_only=True)
        try:
            rel = conn.sql(cleaned_sql)
            df = rel.limit(max_rows).df()
            
            # Xử lý datetime/timestamps và NaNs để JSON serialize an toàn
            records = df.to_dict(orient="records")
            cleaned_records = []
            for row in records:
                cleaned_row = {}
                for k, v in row.items():
                    if hasattr(v, "isoformat"):
                        cleaned_row[k] = v.isoformat()
                    elif v != v:  # NaN check
                        cleaned_row[k] = None
                    else:
                        cleaned_row[k] = v
                cleaned_records.append(cleaned_row)
            return cleaned_records
        finally:
            conn.close()

    def explain_query(self, sql: str) -> Dict[str, Any]:
        """
        Thực thi EXPLAIN để ước tính chi phí, cấu trúc kế hoạch thực thi.
        Tương thích với Plan Validator Agent và HITL Guardrails.
        """
        cleaned_sql = sql.strip().strip(";")
        explain_sql = f"EXPLAIN {cleaned_sql}"
        conn = self.get_connection(read_only=True)
        try:
            rows = conn.sql(explain_sql).fetchall()
            explain_text = "\n".join(str(r[1]) if len(r) > 1 else str(r[0]) for r in rows)

            cardinality = 0
            # Tìm ước tính số dòng từ DuckDB EXPLAIN (ví dụ: ~3,574,390 rows hoặc cardinality: 1000)
            card_match = re.search(r"~?([0-9,]+)\s*rows", explain_text, re.IGNORECASE)
            if not card_match:
                card_match = re.search(r"(?:cardinality|count)[=:\s]+([0-9,]+)", explain_text, re.IGNORECASE)
            if card_match:
                cardinality = int(card_match.group(1).replace(",", ""))

            # Với DuckDB (local columnar), quét dung lượng thường rất nhỏ do SIMD
            bytes_scanned = cardinality * 64

            return {
                "success": True,
                "cardinality": cardinality,
                "bytes_scanned": bytes_scanned,
                "is_partition_pruned": True,
                "raw_explain": explain_text[:2000]
            }
        except Exception as e:
            return {
                "success": False,
                "error": str(e),
                "cardinality": 0,
                "bytes_scanned": 0,
                "is_partition_pruned": False,
                "raw_explain": ""
            }
        finally:
            conn.close()

    def get_columns(self, table_name: str, schema: Optional[str] = None) -> Optional[List[str]]:
        """Lấy danh sách cột thật của bảng/view từ information_schema."""
        conn = self.get_connection(read_only=True)
        try:
            sql = "SELECT column_name FROM information_schema.columns WHERE lower(table_name) = lower(?)"
            params: List[Any] = [table_name]
            if schema:
                sql += " AND lower(table_schema) = lower(?)"
                params.append(schema)
            rows = conn.execute(sql + " ORDER BY ordinal_position", params).fetchall()
            return [r[0] for r in rows] or None
        except Exception as e:
            logger.debug(f"Không lấy được cột của bảng {table_name}: {e}")
            return None
        finally:
            conn.close()

    def get_distinct_categories(
        self,
        table_name: Optional[str] = None,
        categorical_columns: Optional[List[str]] = None,
        max_distinct: int = 50
    ) -> Dict[str, Any]:
        """
        Trích xuất danh mục phân loại thực tế từ CSDL DuckDB.
        Hỗ trợ:
        - Động cho bất kỳ bảng và cột phân loại nào (Dynamic / Schema-agnostic).
        - Tự động phát hiện các cột dạng chuỗi (VARCHAR/TEXT) nếu không truyền danh sách cột.
        """
        result: Dict[str, Any] = {}
        conn = self.get_connection(read_only=True)

        try:
            # 1. Nếu chỉ định rõ table_name
            if table_name:
                cols_to_check = categorical_columns
                if not cols_to_check:
                    # Tự động quét các cột dạng chuỗi trong bảng
                    col_info = conn.sql(f"""
                        SELECT column_name, data_type 
                        FROM duckdb_columns 
                        WHERE table_name = '{table_name}' AND NOT internal
                    """).fetchall()
                    cols_to_check = [
                        r[0] for r in col_info 
                        if any(t in str(r[1]).upper() for t in ("VARCHAR", "TEXT", "STRING", "CHAR"))
                    ]

                for col in (cols_to_check or []):
                    try:
                        rows = conn.sql(f"""
                            SELECT DISTINCT "{col}" 
                            FROM "{table_name}" 
                            WHERE "{col}" IS NOT NULL AND TRIM(CAST("{col}" AS VARCHAR)) != '' 
                            LIMIT {max_distinct}
                        """).fetchall()
                        result[col] = [str(r[0]).strip() for r in rows if r[0] is not None]
                    except Exception as col_err:
                        logger.debug(f"Không thể lấy distinct cho cột {col}: {col_err}")
                return result

            # 2. Với cơ sở dữ liệu bất kỳ: Tự động khám phá các cột phân loại qua toàn bộ các bảng
            tables = [r[0] for r in conn.sql("SELECT table_name FROM duckdb_tables WHERE NOT internal").fetchall()]
            for tbl in tables[:10]: # Giới hạn 10 bảng đầu tiên để đảm bảo hiệu năng

                col_info = conn.sql(f"""
                    SELECT column_name, data_type 
                    FROM duckdb_columns 
                    WHERE table_name = '{tbl}' AND NOT internal
                """).fetchall()
                str_cols = [
                    r[0] for r in col_info 
                    if any(t in str(r[1]).upper() for t in ("VARCHAR", "TEXT", "STRING", "CHAR"))
                    and not r[0].lower().endswith(("_id", "_guid", "uuid", "description", "content", "image"))
                ]
                for c in str_cols[:5]:
                    try:
                        vals = conn.sql(f"""
                            SELECT DISTINCT "{c}" 
                            FROM "{tbl}" 
                            WHERE "{c}" IS NOT NULL AND TRIM(CAST("{c}" AS VARCHAR)) != '' 
                            LIMIT {max_distinct}
                        """).fetchall()
                        clean_vals = [str(v[0]).strip() for v in vals if v[0] is not None]
                        if clean_vals:
                            result[f"{tbl}.{c}"] = clean_vals
                            if c not in result:
                                result[c] = clean_vals
                    except Exception:
                        pass

        except Exception as e:
            logger.warning(f"Không thể trích xuất danh mục từ DuckDB ({e}).")
        finally:
            conn.close()

        return result
