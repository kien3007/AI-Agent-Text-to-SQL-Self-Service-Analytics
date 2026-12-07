"""
Persistent Application State Store (SQLite).

Thay thế các dict in-memory + file JSON trước đây (chat_state.json, query_budgets.json):
  - Phiên HITL đang chờ duyệt (sống sót qua restart, dùng chung giữa nhiều worker)
  - Lịch sử hội thoại multi-turn (gắn với user_id, không đọc chéo giữa người dùng)
  - Hạn mức truy vấn hằng ngày (trừ nguyên tử trong transaction, không race condition)

SQLite ở chế độ WAL cho phép nhiều tiến trình uvicorn worker đọc/ghi đồng thời an toàn.
Đường dẫn cấu hình qua APP_STATE_DB (mặc định backend/data/app_state.sqlite3).
"""

import os
import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

_DEFAULT_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "app_state.sqlite3"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS hitl_sessions (
    session_id  TEXT PRIMARY KEY,
    owner_id    TEXT,
    state_json  TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS conversation_turns (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id        TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    role            TEXT NOT NULL,
    content         TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_turns_conv ON conversation_turns(owner_id, conversation_id, id);
CREATE TABLE IF NOT EXISTS query_budgets (
    user_id TEXT NOT NULL,
    day     TEXT NOT NULL,
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day)
);
"""


class StateStore:
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = str(db_path or os.getenv("APP_STATE_DB") or _DEFAULT_PATH)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        with self._conn() as conn:
            conn.executescript(_SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=10000")
            self._local.conn = conn
        yield conn

    # ── HITL sessions ────────────────────────────────────────────────────
    def save_session(self, session_id: str, owner_id: Optional[str], state: Dict[str, Any]) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO hitl_sessions(session_id, owner_id, state_json) VALUES(?,?,?) "
                "ON CONFLICT(session_id) DO UPDATE SET owner_id=excluded.owner_id, state_json=excluded.state_json",
                (session_id, owner_id, json.dumps(state, ensure_ascii=False, default=str)),
            )

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT state_json FROM hitl_sessions WHERE session_id=?", (session_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def pop_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Lấy và xóa phiên trong cùng một transaction (chống duyệt hai lần)."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT state_json FROM hitl_sessions WHERE session_id=?", (session_id,)
                ).fetchone()
                if row:
                    conn.execute("DELETE FROM hitl_sessions WHERE session_id=?", (session_id,))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return json.loads(row[0]) if row else None

    def delete_session(self, session_id: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM hitl_sessions WHERE session_id=?", (session_id,))

    def has_session(self, session_id: str) -> bool:
        with self._conn() as conn:
            return conn.execute(
                "SELECT 1 FROM hitl_sessions WHERE session_id=?", (session_id,)
            ).fetchone() is not None

    # ── Conversation history ─────────────────────────────────────────────
    def load_history(self, owner_id: str, conversation_id: str, max_messages: int = 6) -> List[Dict[str, str]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT role, content FROM conversation_turns WHERE owner_id=? AND conversation_id=? "
                "ORDER BY id DESC LIMIT ?",
                (owner_id, conversation_id, max_messages),
            ).fetchall()
        return [{"role": r, "content": c} for r, c in reversed(rows)]

    def append_turn(self, owner_id: str, conversation_id: str, query: str, response: str) -> None:
        with self._conn() as conn:
            conn.executemany(
                "INSERT INTO conversation_turns(owner_id, conversation_id, role, content) VALUES(?,?,?,?)",
                [
                    (owner_id, conversation_id, "user", query),
                    (owner_id, conversation_id, "assistant", response or ""),
                ],
            )

    # ── Query budgets ────────────────────────────────────────────────────
    def try_consume_budget(self, user_id: str, day: str, limit: int) -> bool:
        """Tăng bộ đếm nếu chưa vượt hạn mức. Trả về False nếu đã hết hạn mức."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT count FROM query_budgets WHERE user_id=? AND day=?", (user_id, day)
                ).fetchone()
                current = row[0] if row else 0
                if current >= limit:
                    conn.execute("ROLLBACK")
                    return False
                conn.execute(
                    "INSERT INTO query_budgets(user_id, day, count) VALUES(?,?,1) "
                    "ON CONFLICT(user_id, day) DO UPDATE SET count=count+1",
                    (user_id, day),
                )
                conn.execute("COMMIT")
                return True
            except Exception:
                conn.execute("ROLLBACK")
                raise


_STORE: Optional[StateStore] = None
_STORE_LOCK = threading.Lock()


def get_state_store() -> StateStore:
    global _STORE
    if _STORE is None:
        with _STORE_LOCK:
            if _STORE is None:
                _STORE = StateStore()
    return _STORE
