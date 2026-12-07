"""
Kiểm thử hồi quy cho các lỗ hổng bảo mật đã vá:
auth/RBAC, HITL ownership & sql_override, budget nguyên tử, hash mật khẩu, CORS.
"""
import json
import os
import unittest

from fastapi.testclient import TestClient

from app.main import app
from app.agent.state import AgentState
from app.api.routers.chat import SESSION_STORE
from app.core import auth
from app.core.auth import create_access_token, hash_password, verify_password
from app.core.state_store import StateStore


def _token(user_id: str, role: str) -> str:
    return create_access_token({
        "sub": user_id, "user_id": user_id, "role": role,
        "app_metadata": {"role": role}, "display_name": user_id,
    })


class TestAuthHardening(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_password_hash_roundtrip(self):
        h = hash_password("s3cret-pass")
        self.assertNotIn("s3cret-pass", h)
        self.assertTrue(verify_password("s3cret-pass", h))
        self.assertFalse(verify_password("wrong", h))
        self.assertFalse(verify_password("s3cret-pass", "s3cret-pass"))  # plaintext không bao giờ khớp

    def test_plaintext_registry_is_migrated(self):
        with open(auth._USERS_FILE, "w", encoding="utf-8") as f:
            json.dump({"legacy": {"password": "legacy-pass", "role": "analyst", "user_id": "u-legacy"}}, f)
        registry = auth._load_user_registry()
        self.assertNotIn("password", registry["legacy"])
        self.assertTrue(verify_password("legacy-pass", registry["legacy"]["password_hash"]))
        with open(auth._USERS_FILE, encoding="utf-8") as f:
            self.assertNotIn("legacy-pass", f.read())
        os.remove(auth._USERS_FILE)

    def test_user_metadata_role_does_not_grant_admin(self):
        # user_metadata do người dùng tự sửa được trên Supabase -> không được cấp admin
        token = create_access_token({"sub": "u1", "role": "authenticated", "user_metadata": {"role": "admin"}})
        me = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).json()
        self.assertEqual(me["role"], "analyst")

    def test_forged_token_rejected(self):
        import jwt
        forged = jwt.encode({"sub": "x", "role": "admin"}, "super-secret-jwt-token-with-at-least-32-characters-long", algorithm="HS256")
        if auth.SUPABASE_JWT_SECRET in auth._INSECURE_SECRETS:
            self.skipTest("Môi trường test đang dùng secret mặc định")
        r = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {forged}"})
        self.assertEqual(r.status_code, 401)

    def test_admin_endpoints_require_token_and_role(self):
        payload = {"connection_url": "sqlite:///:memory:", "domain_id": "x"}
        self.assertEqual(self.client.post("/api/domains/connect", json=payload).status_code, 401)
        analyst = {"Authorization": f"Bearer {_token('a1', 'analyst')}"}
        self.assertEqual(self.client.post("/api/domains/connect", json=payload, headers=analyst).status_code, 403)
        self.assertEqual(self.client.post("/api/benchmark/run", json={}, headers=analyst).status_code, 403)
        self.assertEqual(self.client.get("/api/domains/databases/list", headers=analyst).status_code, 403)

    def test_read_endpoints_require_login(self):
        self.assertEqual(self.client.get("/api/domains").status_code, 401)
        self.assertEqual(self.client.get("/api/benchmark/results").status_code, 401)

    def test_benchmark_dataset_path_traversal_blocked(self):
        admin = {"Authorization": f"Bearer {_token('ad', 'admin')}"}
        r = self.client.post("/api/benchmark/run", json={"dataset_path": "../../backend/data/users.json"}, headers=admin)
        self.assertEqual(r.status_code, 400)

    def test_feedback_requires_login(self):
        r = self.client.post("/api/chat/feedback", json={"query": "q", "rating": "up", "sql_query": "SELECT 1"})
        self.assertEqual(r.status_code, 401)


class TestHitlAuthorization(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.owner = {"Authorization": f"Bearer {_token('owner-1', 'analyst')}"}
        self.other = {"Authorization": f"Bearer {_token('intruder-2', 'analyst')}"}

    def _pause(self, sid: str):
        SESSION_STORE[sid] = AgentState(
            session_id=sid, user_query="q", user_id="owner-1",
            sql_query="SELECT 1 AS x", requires_hitl=True, hitl_approved=None,
        )

    def test_other_user_cannot_approve(self):
        self._pause("sess-a")
        r = self.client.post("/api/chat/hitl", json={"session_id": "sess-a", "approved": True}, headers=self.other)
        self.assertEqual(r.status_code, 404)
        self.assertIn("sess-a", SESSION_STORE)

    def test_analyst_cannot_override_sql(self):
        self._pause("sess-b")
        r = self.client.post(
            "/api/chat/hitl",
            json={"session_id": "sess-b", "approved": True, "sql_override": "DROP TABLE orders"},
            headers=self.owner,
        )
        self.assertEqual(r.status_code, 403)

    def test_admin_override_is_revalidated(self):
        self._pause("sess-c")
        admin = {"Authorization": f"Bearer {_token('admin-x', 'admin')}"}
        r = self.client.post(
            "/api/chat/hitl",
            json={"session_id": "sess-c", "approved": True, "sql_override": "COPY (SELECT 1) TO 'leak.csv'"},
            headers=admin,
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("sess-c", SESSION_STORE)

    def test_owner_decision_only_once(self):
        self._pause("sess-d")
        body = {"session_id": "sess-d", "approved": False}
        self.assertEqual(self.client.post("/api/chat/hitl", json=body, headers=self.owner).status_code, 200)
        self.assertEqual(self.client.post("/api/chat/hitl", json=body, headers=self.owner).status_code, 404)


class TestStateStore(unittest.TestCase):
    def test_budget_is_enforced(self):
        store = StateStore(db_path=os.path.join(os.path.dirname(os.environ["APP_STATE_DB"]), "budget.sqlite3"))
        results = [store.try_consume_budget("u", "2026-01-01", 3) for _ in range(5)]
        self.assertEqual(results, [True, True, True, False, False])
        self.assertTrue(store.try_consume_budget("u", "2026-01-02", 3))

    def test_history_isolated_per_user(self):
        store = StateStore(db_path=os.path.join(os.path.dirname(os.environ["APP_STATE_DB"]), "hist.sqlite3"))
        store.append_turn("alice", "conv-1", "hỏi", "đáp")
        self.assertEqual(len(store.load_history("alice", "conv-1")), 2)
        self.assertEqual(store.load_history("bob", "conv-1"), [])


if __name__ == "__main__":
    unittest.main()
