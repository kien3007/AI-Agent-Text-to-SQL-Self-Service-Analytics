"""
AST-based SQL Safety Guard (sqlglot).

Thay cho blocklist regex: phân tích cú pháp câu SQL thành AST rồi áp dụng WHITELIST.
  - Đúng MỘT câu lệnh, và gốc phải là truy vấn đọc (SELECT / WITH ... SELECT / UNION ...).
  - Không chứa bất kỳ node ghi/quản trị nào lồng bên trong (INSERT, COPY, ATTACH, PRAGMA, SET, SELECT INTO, FOR UPDATE...).
  - Không gọi hàm đọc/ghi file, mạng hay thao tác hệ thống (read_csv, glob, pg_read_file, xp_cmdshell, dblink...).
  - Không đọc trực tiếp đường dẫn file như một bảng (FROM 'data.csv').
  - Phát hiện Cartesian product (JOIN không có điều kiện).
  - Kiểm tra cột tồn tại dựa trên metadata thật của warehouse.

Vì dựa trên AST, các từ khóa nằm trong chuỗi literal (vd. WHERE note = 'DROP TABLE') không còn bị chặn nhầm.
"""

import difflib
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

# Node không bao giờ được xuất hiện trong truy vấn chỉ-đọc (tra theo tên để tương thích nhiều phiên bản sqlglot)
_FORBIDDEN_NODE_NAMES = [
    "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "AlterColumn", "TruncateTable",
    "Command", "Copy", "Attach", "Detach", "Pragma", "Set", "Install", "Use", "Grant", "Revoke",
    "LoadData", "Transaction", "Commit", "Rollback", "Into", "Lock", "Export", "Describe", "Show",
]
_FORBIDDEN_NODES = tuple(t for t in (getattr(exp, n, None) for n in _FORBIDDEN_NODE_NAMES) if isinstance(t, type))

# Hàm truy cập file / mạng / hệ thống / cấu hình (so khớp tên viết thường)
FORBIDDEN_FUNCTIONS: Set[str] = {
    # DuckDB file & external scanners
    "read_csv", "read_csv_auto", "read_parquet", "parquet_scan", "read_json", "read_json_auto",
    "read_json_objects", "read_json_objects_auto", "read_ndjson", "read_ndjson_auto", "read_ndjson_objects",
    "read_text", "read_blob", "read_xlsx", "glob", "sniff_csv", "parquet_metadata", "parquet_schema",
    "parquet_file_metadata", "parquet_kv_metadata", "iceberg_scan", "iceberg_metadata", "delta_scan",
    "sqlite_scan", "sqlite_attach", "postgres_scan", "postgres_attach", "postgres_query", "mysql_scan",
    "mysql_query", "query", "query_table", "duckdb_secrets", "which_secret", "load_extension",
    # PostgreSQL
    "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_stat_file", "lo_import", "lo_export",
    "dblink", "dblink_exec", "set_config", "pg_sleep", "pg_terminate_backend", "pg_cancel_backend",
    "pg_reload_conf",
    # MySQL
    "load_file", "sleep", "benchmark",
    # SQL Server
    "openrowset", "opendatasource", "openquery", "xp_cmdshell", "xp_dirtree", "xp_fileexist",
}

# Hàm bảng hợp lệ khi đứng trong FROM/JOIN (không truy cập tài nguyên ngoài)
_SAFE_TABLE_FUNCTIONS = (exp.Unnest,)


@dataclass
class GuardReport:
    statement: Optional[exp.Expression] = None
    errors: List[str] = field(default_factory=list)
    suggestions: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _function_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name).lower()
    try:
        return node.sql_name().lower()
    except Exception:
        return node.key.lower()


def _cte_names(statement: exp.Expression) -> Set[str]:
    return {cte.alias_or_name.lower() for cte in statement.find_all(exp.CTE) if cte.alias_or_name}


def _real_tables(statement: exp.Expression) -> List[exp.Table]:
    """Các bảng vật lý được tham chiếu (bỏ CTE và table function)."""
    ctes = _cte_names(statement)
    return [
        t for t in statement.find_all(exp.Table)
        if isinstance(t.this, exp.Identifier) and t.name and t.name.lower() not in ctes
    ]


def parse_single_query(sql: str, dialect: str) -> GuardReport:
    report = GuardReport()
    try:
        statements = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    except ParseError as e:
        msg = str(e).splitlines()[0][:300]
        report.errors.append(f"Không phân tích được cú pháp SQL: {msg}")
        report.suggestions.append("Lỗi cú pháp SQL. Hãy kiểm tra dấu phẩy, ngoặc đơn và mệnh đề GROUP BY.")
        return report

    if len(statements) != 1:
        report.errors.append(f"Chỉ cho phép đúng một câu lệnh SQL (nhận được {len(statements)}).")
        report.suggestions.append("Hãy gộp yêu cầu thành MỘT câu SELECT duy nhất (có thể dùng CTE WITH).")
        return report

    report.statement = statements[0]
    return report


def check_read_only(statement: exp.Expression) -> GuardReport:
    """Tầng 1: whitelist câu lệnh đọc + chặn node/hàm nguy hiểm."""
    report = GuardReport(statement=statement)

    if not isinstance(statement, exp.Query):
        report.errors.append(
            f"Câu lệnh loại '{statement.key.upper()}' bị cấm: hệ thống chỉ cho phép truy vấn đọc (SELECT / WITH)."
        )
        report.suggestions.append("Hệ thống chỉ hỗ trợ truy vấn đọc dữ liệu (SELECT / WITH).")
        return report

    for node in statement.walk():
        if _FORBIDDEN_NODES and isinstance(node, _FORBIDDEN_NODES):
            report.errors.append(f"Câu lệnh chứa thành phần bị cấm: '{node.key.upper()}'.")
            report.suggestions.append("Không dùng SELECT INTO, FOR UPDATE hay lệnh ghi/quản trị trong truy vấn.")
            break

    for func in statement.find_all(exp.Func):
        name = _function_name(func)
        if name in FORBIDDEN_FUNCTIONS:
            report.errors.append(f"Hàm '{name}' bị cấm vì truy cập file/hệ thống bên ngoài.")
            report.suggestions.append("Chỉ truy vấn các bảng có sẵn trong Schema Context, không đọc file trực tiếp.")

    for table in statement.find_all(exp.Table):
        name = table.name or ""
        if any(ch in name for ch in ("/", "\\", "*")) or name.lower().endswith(
            (".csv", ".parquet", ".json", ".ndjson", ".txt", ".xlsx", ".db", ".duckdb", ".sqlite")
        ):
            report.errors.append(f"Không được đọc trực tiếp đường dẫn file '{name}' như một bảng.")
            report.suggestions.append("Chỉ truy vấn các bảng có sẵn trong Schema Context.")

    return report


def detect_cartesian_product(statement: exp.Expression) -> Optional[str]:
    """Tầng 2: phát hiện JOIN thiếu điều kiện liên kết trên bảng vật lý."""
    ctes = _cte_names(statement)

    for select in statement.find_all(exp.Select):
        joins = select.args.get("joins") or []
        where = select.args.get("where")
        for join in joins:
            target = join.this
            if join.args.get("on") or join.args.get("using"):
                continue
            if (join.args.get("method") or "").upper() == "NATURAL":
                continue
            # UNNEST / LATERAL / subquery / CTE (thường là bảng 1 dòng tổng hợp) được phép
            if isinstance(target, (*_SAFE_TABLE_FUNCTIONS, exp.Lateral, exp.Subquery)):
                continue
            if isinstance(target, exp.Table):
                if not isinstance(target.this, exp.Identifier):
                    continue  # table function an toàn (unnest, generate_series...)
                if target.name.lower() in ctes:
                    continue
            kind = (join.args.get("kind") or "").upper()
            if kind == "CROSS":
                return f"Cartesian Product: 'CROSS JOIN {target.sql()}' trên bảng vật lý không an toàn cho CSDL lớn."
            # Join kiểu dấu phẩy / JOIN không ON: chấp nhận nếu WHERE có điều kiện bằng giữa hai cột
            alias = (target.alias_or_name or "").lower()
            if where is not None and alias and any(
                isinstance(eq.left, exp.Column) and isinstance(eq.right, exp.Column)
                and alias in (eq.left.table.lower(), eq.right.table.lower())
                for eq in where.find_all(exp.EQ)
            ):
                continue
            return f"Lỗi JOIN: Bảng '{target.sql()}' thiếu mệnh đề liên kết 'ON' / 'USING' (nguy cơ Cartesian Product)."
    return None


def validate_columns(
    statement: exp.Expression,
    get_columns: Callable[[str, Optional[str]], Optional[List[str]]],
) -> GuardReport:
    """
    Tầng 4: kiểm tra cột tồn tại dựa trên metadata thật của warehouse.
    Bỏ qua (không báo lỗi) khi không lấy được metadata của bất kỳ bảng nào — EXPLAIN sẽ bắt sau.
    """
    report = GuardReport(statement=statement)
    tables = _real_tables(statement)
    if not tables:
        return report

    table_columns: Dict[str, Set[str]] = {}
    alias_to_table: Dict[str, str] = {}
    for t in tables:
        key = t.name.lower()
        if key not in table_columns:
            cols = get_columns(t.name, t.db or None)
            if not cols:
                return report  # metadata không đầy đủ → không kết luận
            table_columns[key] = {c.lower() for c in cols}
        alias_to_table[(t.alias_or_name or t.name).lower()] = key
        alias_to_table[key] = key

    # Tên được định nghĩa trong chính câu truy vấn: alias cột, output của CTE/subquery, tham số lambda...
    # (Chỉ lấy output của CTE/subquery — output của chính câu SELECT ngoài cùng là thứ đang được kiểm tra.)
    defined: Set[str] = set()
    for node in list(statement.find_all(exp.CTE)) + list(statement.find_all(exp.Subquery)):
        inner = node.this
        if isinstance(inner, exp.Query):
            defined.update(n.lower() for n in inner.named_selects if n)
    for alias in statement.find_all(exp.Alias):
        if alias.alias:
            defined.add(alias.alias.lower())
    for ta in statement.find_all(exp.TableAlias):
        defined.update(c.name.lower() for c in ta.args.get("columns") or [])
        if ta.name:
            defined.add(ta.name.lower())
    for lam in statement.find_all(exp.Lambda):
        defined.update(p.name.lower() for p in lam.expressions if hasattr(p, "name"))

    all_real_cols: Set[str] = set().union(*table_columns.values())
    seen: Set[str] = set()

    for col in statement.find_all(exp.Column):
        if isinstance(col.this, exp.Star) or not col.name:
            continue
        name = col.name.lower()
        qualifier = (col.table or "").lower()

        if qualifier:
            table_key = alias_to_table.get(qualifier)
            if table_key is None:
                continue  # qualifier là CTE/subquery alias → không kiểm tra
            valid = table_columns[table_key]
            if name in valid:
                continue
            label = f"{qualifier}.{name}"
            candidates = valid
            msg = f"Cột '{name}' không tồn tại trong bảng '{table_key}'."
        else:
            if name in all_real_cols or name in defined:
                continue
            label = name
            candidates = all_real_cols
            msg = f"Cột '{name}' không tồn tại trong các bảng {sorted(table_columns)}."

        if label in seen:
            continue
        seen.add(label)
        close = difflib.get_close_matches(name, sorted(candidates), n=3, cutoff=0.6)
        report.errors.append(msg + (f" Có phải ý bạn là: {', '.join(close)}?" if close else ""))
        report.suggestions.append(
            f"Thay '{name}' bằng cột có thật" + (f" (gợi ý: {', '.join(close)})" if close else "")
            + " — chỉ dùng cột liệt kê trong Schema Context."
        )

    return report


def has_aggregation(statement: exp.Expression) -> bool:
    return any(True for _ in statement.find_all(exp.AggFunc))
