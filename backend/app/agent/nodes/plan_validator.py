"""
Plan Validator Agent & Safety Guardrails (Bộ Kiểm Định Kế Hoạch & An Toàn Truy Vấn SQL).
Chuỗi kiểm định 5 tầng dựa trên AST (sqlglot) thay vì regex:
1. Read-Only Whitelist: đúng một câu SELECT/WITH; chặn DDL/DML, COPY/ATTACH/PRAGMA/SET, SELECT INTO,
   hàm đọc file/mạng/hệ thống (read_csv, glob, pg_read_file, xp_cmdshell...).
2. Cartesian Product Detector: chặn JOIN thiếu điều kiện liên kết trên bảng vật lý.
3. Fan-Trap Validator: cảnh báo hàm gộp trên quan hệ 1-N.
4. Column Existence: đối chiếu cột với metadata thật của warehouse, gợi ý tên gần đúng cho LLM tự sửa.
5. Dry-run EXPLAIN: ước tính số dòng / dung lượng quét để kích hoạt HITL.
"""

import time
import threading
from typing import Dict, List, Optional, Tuple

from app.core.config import settings
from app.schemas.schema_context import SchemaContext
from app.schemas.validation import ValidationResult
from app.db.base_client import BaseDatabaseClient
from app.db.warehouse_client import get_warehouse_client
from app.agent.nodes import sql_guard

__all__ = ["PlanValidator", "ValidationResult"]

_COLUMN_CACHE_TTL_SEC = 300


class PlanValidator:
    """Agent kiểm định đa tầng cho SQL trước khi thực thi trên Data Warehouse."""

    def __init__(self, warehouse_client: Optional[BaseDatabaseClient] = None):
        self._explicit_client = warehouse_client
        self.warehouse_client = warehouse_client or get_warehouse_client()
        self._column_cache: Dict[Tuple[int, str, str], Tuple[float, Optional[List[str]]]] = {}
        self._cache_lock = threading.Lock()

    def _client_for(self, schema_context: Optional[SchemaContext]) -> BaseDatabaseClient:
        if self._explicit_client:
            return self._explicit_client
        domain_id = getattr(schema_context, "domain_id", None) if schema_context else None
        return get_warehouse_client(domain_id=domain_id) if domain_id else self.warehouse_client

    def _column_lookup(self, client: BaseDatabaseClient):
        def lookup(table: str, schema: Optional[str]) -> Optional[List[str]]:
            key = (id(client), table.lower(), (schema or "").lower())
            now = time.time()
            with self._cache_lock:
                hit = self._column_cache.get(key)
                if hit and now - hit[0] < _COLUMN_CACHE_TTL_SEC:
                    return hit[1]
            cols = client.get_columns(table, schema) if hasattr(client, "get_columns") else None
            with self._cache_lock:
                self._column_cache[key] = (now, cols)
            return cols
        return lookup

    def validate(
        self,
        sql: str,
        schema_context: Optional[SchemaContext] = None,
        use_explain: bool = False
    ) -> ValidationResult:
        """Thực hiện chuỗi kiểm định an toàn 5 tầng."""
        cleaned_sql = (sql or "").strip().rstrip(";").strip()
        errors: List[str] = []
        warnings: List[str] = []
        vn_suggestions: List[str] = []
        risk_level = "SAFE"
        requires_hitl = False
        cardinality_est = 0
        bytes_mb = 0.0

        def result() -> ValidationResult:
            return ValidationResult(
                is_valid=not errors,
                risk_level=risk_level,
                errors=errors,
                warnings=warnings,
                vn_suggestions=list(dict.fromkeys(vn_suggestions)),
                cardinality_estimate=cardinality_est,
                bytes_scanned_mb=bytes_mb,
                requires_hitl=requires_hitl,
            )

        if not cleaned_sql:
            errors.append("Câu lệnh SQL rỗng.")
            vn_suggestions.append("Hãy sinh một câu SELECT hợp lệ.")
            risk_level = "BLOCKED"
            return result()

        client = self._client_for(schema_context)
        dialect = getattr(client, "sql_dialect", "duckdb") or "duckdb"

        # TẦNG 0: Parse — đúng một câu lệnh
        parsed = sql_guard.parse_single_query(cleaned_sql, dialect)
        if not parsed.ok:
            errors.extend(parsed.errors)
            vn_suggestions.extend(parsed.suggestions)
            risk_level = "BLOCKED"
            return result()
        statement = parsed.statement

        # TẦNG 1: Read-only whitelist
        ro = sql_guard.check_read_only(statement)
        if not ro.ok:
            errors.extend(ro.errors)
            vn_suggestions.extend(ro.suggestions)
            risk_level = "BLOCKED"
            return result()  # không phân tích tiếp câu lệnh nguy hiểm

        # TẦNG 2: Cartesian product
        cross_join_error = sql_guard.detect_cartesian_product(statement)
        if cross_join_error:
            errors.append(cross_join_error)
            vn_suggestions.append("Hãy bổ sung mệnh đề JOIN ... ON với khóa liên kết chính xác.")
            risk_level = "BLOCKED"

        # TẦNG 3: Fan-trap
        if schema_context and schema_context.cardinality_warnings:
            if sql_guard.has_aggregation(statement) and len(schema_context.selected_tables) > 1:
                warnings.append("Nguy cơ Fan-Trap: hàm gộp (SUM/COUNT/AVG) trên nhiều bảng có quan hệ 1-N.")
                warnings.extend(schema_context.cardinality_warnings)
                vn_suggestions.append("Để tránh số liệu bị nhân bản bởi quan hệ 1-N, hãy tính aggregation trong CTE trước khi JOIN.")
                if risk_level == "SAFE":
                    risk_level = "WARNING"

        # TẦNG 4: Cột tồn tại (metadata thật của warehouse)
        col_report = sql_guard.validate_columns(statement, self._column_lookup(client))
        if not col_report.ok:
            errors.extend(col_report.errors)
            vn_suggestions.extend(col_report.suggestions)
            risk_level = "BLOCKED"

        # TẦNG 5: Dry-run EXPLAIN
        if use_explain and client and risk_level != "BLOCKED":
            explain_res = client.explain_query(cleaned_sql)
            if not isinstance(explain_res, dict):
                explain_res = {"success": True, "raw_explain": str(explain_res)}
            if not explain_res.get("success"):
                err_msg = explain_res.get("error", "")
                errors.append(f"Lỗi Dry-run EXPLAIN trên CSDL: {err_msg}")
                vn_suggestions.append(self._translate_db_error(err_msg))
                risk_level = "BLOCKED"
            else:
                cardinality_est = int(explain_res.get("cardinality", 0) or 0)
                bytes_mb = float(explain_res.get("bytes_scanned", 0) or 0) / (1024 * 1024)

                hitl_reasons = []
                if cardinality_est > settings.HITL_ROW_COUNT_THRESHOLD:
                    hitl_reasons.append(f"~{cardinality_est:,} dòng")
                if bytes_mb > settings.HITL_ESTIMATED_BYTES_MB_THRESHOLD:
                    hitl_reasons.append(f"{bytes_mb:.0f} MB (>{settings.HITL_ESTIMATED_BYTES_MB_THRESHOLD}MB)")

                if hitl_reasons:
                    warnings.append(f"⚠️ Truy vấn quét dung lượng lớn: {', '.join(hitl_reasons)}.")
                    requires_hitl = True
                    if risk_level == "SAFE":
                        risk_level = "WARNING"

        return result()

    @staticmethod
    def _translate_db_error(error_msg: str) -> str:
        """Dịch các thông báo lỗi CSDL phổ biến (DuckDB, Postgres, MySQL) sang chỉ dẫn tiếng Việt."""
        err_lower = (error_msg or "").lower()
        if "does not have a column" in err_lower or "referenced column" in err_lower or "unknown column" in err_lower:
            return "Cột được tham chiếu không tồn tại. Hãy chỉ dùng các cột trong Schema Context (xem gợi ý 'Did you mean')."
        if "table with name" in err_lower or ("table" in err_lower and ("does not exist" in err_lower or "doesn't exist" in err_lower)):
            return "Tên bảng không tồn tại trong CSDL. Hãy chỉ sử dụng các bảng được cấp trong Schema Context."
        if "must appear in the group by" in err_lower or "group by clause" in err_lower:
            return "Cột trong SELECT phải nằm trong GROUP BY hoặc được bọc trong hàm gộp."
        if "conversion error" in err_lower or "could not convert" in err_lower:
            return "Sai kiểu dữ liệu khi so sánh/ép kiểu. Hãy CAST giá trị về đúng kiểu của cột."
        if "syntax error" in err_lower or "parser error" in err_lower:
            return "Lỗi cú pháp SQL. Hãy kiểm tra dấu phẩy, mệnh đề GROUP BY hoặc đóng mở ngoặc đơn."
        return f"Lỗi thực thi từ CSDL: {error_msg}. Hãy kiểm tra lại cấu trúc câu lệnh."
