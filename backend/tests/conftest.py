"""
Cách ly môi trường test khỏi dữ liệu thật.

Trước đây các test ghi thẳng vào data/warehouse.duckdb (CREATE/DELETE bảng `orders`),
backend/data/long_term_memory.json và users.json của môi trường dev. Các biến môi trường
dưới đây phải được đặt TRƯỚC khi import bất kỳ module `app.*` nào (settings được đọc lúc import).
"""
import os
import sys
import shutil
import tempfile

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

_TMP_DIR = tempfile.mkdtemp(prefix="t2sql-tests-")

os.environ["APP_ENV"] = "test"
os.environ["DUCKDB_PATH"] = os.path.join(_TMP_DIR, "warehouse.duckdb")
os.environ["APP_STATE_DB"] = os.path.join(_TMP_DIR, "app_state.sqlite3")
os.environ["LONG_TERM_MEMORY_FILE"] = os.path.join(_TMP_DIR, "long_term_memory.json")
os.environ["AUTH_USERS_FILE"] = os.path.join(_TMP_DIR, "users.json")
# Secret mạnh riêng cho test (đặt trước khi load .env nên không bị .env ghi đè)
os.environ["SUPABASE_JWT_SECRET"] = "test-only-secret-" + "x" * 32
os.environ["JWT_SECRET_KEY"] = os.environ["SUPABASE_JWT_SECRET"]
# Không gọi LLM thật trong unit test
os.environ["LLM_BASE_URL"] = ""


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_TMP_DIR, ignore_errors=True)
