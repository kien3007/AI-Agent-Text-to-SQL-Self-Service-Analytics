"""
Enterprise Supabase-Integrated RBAC Authentication Module.
Xác thực danh tính bằng Supabase Auth JWT (HS256), hỗ trợ:
  - Supabase Self-Hosted (http://localhost:54321) & Supabase Cloud
  - Tự động verify chữ ký JWT từ Supabase Bearer token (Stateless, < 1ms)
  - Trích xuất metadata người dùng: user_id (UUID), email, role ("admin" | "analyst"), display_name
  - Proxy endpoints: POST /api/auth/token và POST /api/auth/register kết nối trực tiếp với GoTrue
  - Fallback registry cục bộ (backend/data/users.json, mật khẩu băm PBKDF2) cho dev/offline

Nguyên tắc bảo mật:
  - Role CHỈ được đọc từ claim do server kiểm soát (`app_metadata.role` hoặc claim `role` cấp cao nhất).
    `user_metadata` do chính người dùng tự sửa được trên Supabase nên KHÔNG BAO GIỜ dùng để cấp quyền.
  - Ở APP_ENV=production, ứng dụng từ chối khởi động nếu JWT secret là giá trị mặc định / quá ngắn.
  - Danh sách admin cấu hình qua biến môi trường ADMIN_EMAILS (phân tách bằng dấu phẩy), không hardcode.
"""
import os
import json
import hmac
import base64
import hashlib
import secrets
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, List

import httpx
from fastapi import Depends, HTTPException, APIRouter
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel

logger = logging.getLogger("auth")

APP_ENV = os.getenv("APP_ENV", "development").strip().lower()
IS_PRODUCTION = APP_ENV == "production"

# --------------------------------------------------------------------------
# Supabase & JWT Configuration
# --------------------------------------------------------------------------
SUPABASE_URL = os.getenv("SUPABASE_URL", "http://localhost:54321").rstrip("/")

_INSECURE_SECRETS = {
    "",
    "super-secret-jwt-token-with-at-least-32-characters-long",
    "change-me-to-a-random-64-char-secret-in-production",
}


def _resolve_jwt_secret() -> str:
    secret = os.getenv("SUPABASE_JWT_SECRET") or os.getenv("JWT_SECRET_KEY") or ""
    if secret in _INSECURE_SECRETS or len(secret) < 32:
        if IS_PRODUCTION:
            raise RuntimeError(
                "JWT secret không an toàn (để trống, quá ngắn hoặc là giá trị mặc định công khai). "
                "Đặt SUPABASE_JWT_SECRET hoặc JWT_SECRET_KEY ngẫu nhiên >= 32 ký tự trước khi chạy production."
            )
        if not secret:
            # Dev không cấu hình gì: sinh secret ngẫu nhiên thay vì dùng chuỗi công khai.
            logger.warning(
                "JWT secret chưa được cấu hình — dùng secret ngẫu nhiên tạm thời "
                "(token mất hiệu lực khi khởi động lại server)."
            )
            return secrets.token_hex(32)
        # Dev dùng secret mặc định (vd. Supabase self-hosted local): cho phép nhưng cảnh báo.
        logger.warning("JWT secret đang là giá trị mặc định/công khai — chỉ chấp nhận ở môi trường dev.")
    return secret


SUPABASE_JWT_SECRET = _resolve_jwt_secret()
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY", "")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")

JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = int(os.getenv("JWT_EXPIRE_HOURS", "24"))

# Email được cấp quyền admin khi đăng nhập qua Supabase (cấu hình qua env, không hardcode).
ADMIN_EMAILS: List[str] = [
    e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()
]

# --------------------------------------------------------------------------
# Password hashing (PBKDF2-SHA256, stdlib — không thêm dependency)
# --------------------------------------------------------------------------
_PBKDF2_ITERATIONS = 310_000
_HASH_PREFIX = "pbkdf2_sha256"


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS)
    return "$".join([
        _HASH_PREFIX,
        str(_PBKDF2_ITERATIONS),
        base64.b64encode(salt).decode(),
        base64.b64encode(digest).decode(),
    ])


def verify_password(password: str, stored: str) -> bool:
    if not stored or not stored.startswith(_HASH_PREFIX + "$"):
        return False
    try:
        _, iters, salt_b64, hash_b64 = stored.split("$", 3)
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), base64.b64decode(salt_b64), int(iters)
        )
        return hmac.compare_digest(digest, base64.b64decode(hash_b64))
    except Exception:
        return False


# --------------------------------------------------------------------------
# Fallback local user registry (dev/offline khi Supabase không chạy)
# --------------------------------------------------------------------------
_USERS_FILE = os.getenv("AUTH_USERS_FILE") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", "users.json"
)
_registry_lock = threading.Lock()


def _seed_users() -> Dict[str, Dict[str, Any]]:
    """
    Tài khoản khởi tạo khi chưa có users.json.
    Mật khẩu lấy từ ADMIN_PASSWORD / ANALYST_PASSWORD. Ở production, nếu không cấu hình thì
    KHÔNG tạo tài khoản mặc định (tránh mật khẩu đoán được).
    """
    seeds: Dict[str, Dict[str, Any]] = {}
    specs = [
        ("ADMIN_USERNAME", "admin", "ADMIN_PASSWORD", "admin123", "admin", "Administrator", "admin-01"),
        ("ANALYST_USERNAME", "analyst", "ANALYST_PASSWORD", "analyst123", "analyst", "Analyst", "analyst-01"),
    ]
    for user_env, user_def, pw_env, pw_dev, role, display, uid in specs:
        password = os.getenv(pw_env)
        if not password:
            if IS_PRODUCTION:
                continue
            password = pw_dev
            logger.warning(f"{pw_env} chưa đặt — dùng mật khẩu dev mặc định cho '{os.getenv(user_env, user_def)}'.")
        username = os.getenv(user_env, user_def)
        seeds[username] = {
            "password_hash": hash_password(password),
            "role": role,
            "display_name": display,
            "user_id": uid,
            "email": f"{username}@local.host",
        }
    return seeds


def _load_user_registry() -> Dict[str, Dict[str, Any]]:
    """Đọc registry; tự động băm lại các mật khẩu plaintext của phiên bản cũ."""
    with _registry_lock:
        if not os.path.exists(_USERS_FILE):
            registry = _seed_users()
            _write_registry(registry)
            return registry
        try:
            with open(_USERS_FILE, "r", encoding="utf-8") as f:
                registry = json.load(f)
        except Exception as e:
            logger.warning(f"Không thể đọc users.json: {e}")
            return {}

        migrated = False
        for record in registry.values():
            plain = record.pop("password", None)
            if plain is not None and not record.get("password_hash"):
                record["password_hash"] = hash_password(plain)
                migrated = True
            elif plain is not None:
                migrated = True
        if migrated:
            logger.info("Đã migrate mật khẩu plaintext trong users.json sang PBKDF2.")
            _write_registry(registry)
        return registry


def _write_registry(registry: Dict[str, Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(_USERS_FILE), exist_ok=True)
    tmp = _USERS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(registry, f, ensure_ascii=False, indent=2)
    os.replace(tmp, _USERS_FILE)


def _save_user_registry(registry: Dict[str, Dict[str, Any]]):
    with _registry_lock:
        try:
            _write_registry(registry)
        except Exception as e:
            logger.error(f"Không thể lưu users.json: {e}")


# --------------------------------------------------------------------------
# Pydantic Schemas
# --------------------------------------------------------------------------
class UserContext(BaseModel):
    user_id:      str
    role:         str       # "analyst" | "admin"
    display_name: str
    username:     Optional[str] = None
    email:        Optional[str] = None


class TokenRequest(BaseModel):
    username: str  # Có thể là email hoặc username
    password: str


class RegisterRequest(BaseModel):
    username:     str  # Email hoặc username
    password:     str
    display_name: Optional[str] = None


class TokenResponse(BaseModel):
    access_token: str
    token_type:   str = "bearer"
    expires_in:   int          # seconds
    user_id:      str
    role:         str
    username:     Optional[str] = None
    display_name: Optional[str] = None
    email:        Optional[str] = None


# --------------------------------------------------------------------------
# JWT
# --------------------------------------------------------------------------
def _create_access_token(payload: Dict[str, Any]) -> str:
    """Sinh JWT token ký bằng SUPABASE_JWT_SECRET (tương thích Supabase GoTrue)."""
    import jwt as _jwt

    now = datetime.now(timezone.utc)
    data = {
        "aud": "authenticated",
        "role": payload.get("role", "authenticated"),
        **payload,
        "exp": now + timedelta(hours=JWT_EXPIRE_HOURS),
        "iat": now,
    }
    return _jwt.encode(data, SUPABASE_JWT_SECRET, algorithm=JWT_ALGORITHM)


def _decode_access_token(token: str) -> Dict[str, Any]:
    """Giải mã và xác thực chữ ký JWT (Supabase GoTrue hoặc JWT nội bộ)."""
    import jwt as _jwt
    from jwt.exceptions import ExpiredSignatureError, InvalidTokenError

    try:
        return _jwt.decode(
            token,
            SUPABASE_JWT_SECRET,
            algorithms=[JWT_ALGORITHM],
            options={"verify_aud": False},
        )
    except ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token đã hết hạn. Vui lòng đăng nhập lại.")
    except InvalidTokenError:
        raise HTTPException(status_code=401, detail="Token không hợp lệ.")


create_access_token = _create_access_token
decode_access_token = _decode_access_token


def _resolve_role(payload: Dict[str, Any]) -> str:
    """Xác định role chỉ từ các claim do server kiểm soát."""
    app_metadata = payload.get("app_metadata") or {}
    top_role = payload.get("role")
    app_role = app_metadata.get("role")

    if top_role == "service_role" or "admin" in (top_role, app_role):
        return "admin"
    email = (payload.get("email") or "").lower()
    if email and email in ADMIN_EMAILS:
        return "admin"
    return "analyst"


# --------------------------------------------------------------------------
# FastAPI Dependencies
# --------------------------------------------------------------------------
security = HTTPBearer(auto_error=False)


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> UserContext:
    """Trích xuất UserContext từ Authorization Bearer Token (bắt buộc)."""
    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="Yêu cầu xác thực. Cung cấp 'Authorization: Bearer <token>'."
        )

    payload = _decode_access_token(credentials.credentials)

    user_id = payload.get("sub") or payload.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Token không chứa định danh người dùng (sub/user_id).")

    email = payload.get("email")
    user_metadata = payload.get("user_metadata") or {}
    display_name = (
        user_metadata.get("display_name")
        or payload.get("display_name")
        or (email.split("@")[0] if email else user_id)
    )

    return UserContext(
        user_id=str(user_id),
        role=_resolve_role(payload),
        display_name=display_name,
        username=payload.get("username") or email or user_id,
        email=email,
    )


def get_current_user_optional(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> Optional[UserContext]:
    """Trả về UserContext nếu có token hợp lệ, ngược lại trả về None (không tự cấp quyền khách)."""
    if credentials is None:
        return None
    try:
        return get_current_user(credentials)
    except HTTPException:
        return None


def require_admin(user: UserContext = Depends(get_current_user)) -> UserContext:
    """Yêu cầu quyền Admin cho các endpoint nhạy cảm (connect DB, ingest, dbt, benchmark...)."""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Thao tác này yêu cầu quyền Administrator.")
    return user


# --------------------------------------------------------------------------
# Auth Router — Tích hợp Supabase GoTrue Auth API
# --------------------------------------------------------------------------
auth_router = APIRouter(prefix="/auth", tags=["Authentication"])


@auth_router.get("/config")
def get_auth_config():
    """Trả về cấu hình Supabase công khai cho Frontend client kết nối."""
    return {
        "supabase_url": SUPABASE_URL,
        "anon_key": SUPABASE_ANON_KEY,
        "auth_provider": "supabase_self_hosted" if "localhost" in SUPABASE_URL else "supabase_cloud"
    }


def _gotrue_headers() -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if SUPABASE_ANON_KEY:
        headers["apikey"] = SUPABASE_ANON_KEY
    return headers


@auth_router.post("/token", response_model=TokenResponse)
async def login(req: TokenRequest):
    """
    Đăng nhập bằng username/email + password:
    1. Thử xác thực với Supabase GoTrue API
    2. Nếu Supabase không khả dụng, fallback sang registry cục bộ (mật khẩu băm)
    """
    email_candidate = req.username if "@" in req.username else f"{req.username}@local.host"

    # ── 1. Supabase GoTrue ────────────────────────────────────────────────
    try:
        async with httpx.AsyncClient(timeout=1.0) as client:
            resp = await client.post(
                f"{SUPABASE_URL}/auth/v1/token?grant_type=password",
                json={"email": email_candidate, "password": req.password},
                headers=_gotrue_headers(),
            )
        if resp.status_code == 200:
            data = resp.json()
            sb_user = data.get("user", {}) or {}
            email = sb_user.get("email")
            role = _resolve_role({
                "email": email,
                "app_metadata": sb_user.get("app_metadata") or {},
                "role": sb_user.get("role"),
            })
            display_name = (sb_user.get("user_metadata") or {}).get("display_name") or req.username
            logger.info(f"[SUPABASE AUTH] Login thành công: user={req.username} role={role}")
            return TokenResponse(
                access_token=data.get("access_token"),
                expires_in=data.get("expires_in", 3600),
                user_id=sb_user.get("id"),
                role=role,
                username=req.username,
                display_name=display_name,
                email=email,
            )
        if resp.status_code in (400, 401):
            # Supabase đang chạy và từ chối thông tin đăng nhập: vẫn thử registry cục bộ
            logger.debug("[SUPABASE AUTH] GoTrue từ chối thông tin đăng nhập, thử registry cục bộ.")
    except Exception as err:
        logger.debug(f"[SUPABASE AUTH] Không thể kết nối tới GoTrue ({err}), chuyển sang local fallback.")

    # ── 2. Local registry ─────────────────────────────────────────────────
    registry = _load_user_registry()
    cleaned_input = req.username.strip().lower()
    user_data = None
    matched_username = req.username.strip()

    for u_key, u_val in registry.items():
        u_email = str(u_val.get("email", "")).strip().lower()
        if u_key.lower() == cleaned_input or (u_email and u_email == cleaned_input):
            user_data, matched_username = u_val, u_key
            break

    # So sánh mật khẩu kể cả khi không tìm thấy user để tránh timing side-channel
    stored_hash = (user_data or {}).get("password_hash") or hash_password(secrets.token_hex(8))
    if not verify_password(req.password, stored_hash) or not user_data:
        raise HTTPException(status_code=401, detail="Tên đăng nhập hoặc mật khẩu không chính xác.")

    display_name = user_data.get("display_name", matched_username)
    email = user_data.get("email", f"{matched_username}@local.host")
    user_id = user_data.get("user_id", matched_username)
    role = user_data.get("role", "analyst")

    token = _create_access_token({
        "sub": user_id,
        "user_id": user_id,
        "email": email,
        "role": role,
        "display_name": display_name,
        "username": matched_username,
        "app_metadata": {"role": role},
        "user_metadata": {"display_name": display_name},
    })

    logger.info(f"[AUTH] Login thành công (local): user={matched_username} role={role}")
    return TokenResponse(
        access_token=token,
        expires_in=JWT_EXPIRE_HOURS * 3600,
        user_id=user_id,
        role=role,
        username=matched_username,
        display_name=display_name,
        email=email,
    )


@auth_router.post("/register", response_model=TokenResponse)
async def register(req: RegisterRequest):
    """
    Đăng ký tài khoản (luôn với role analyst):
    1. Đăng ký qua Supabase GoTrue API
    2. Fallback sang registry cục bộ nếu Supabase offline
    """
    username = req.username.strip()
    if len(username) < 3:
        raise HTTPException(status_code=400, detail="Tên đăng nhập phải có ít nhất 3 ký tự.")
    if len(req.password) < 8:
        raise HTTPException(status_code=400, detail="Mật khẩu phải có ít nhất 8 ký tự.")

    email_candidate = username if "@" in username else f"{username}@local.host"
    display_name = (req.display_name or "").strip() or username
    role = "analyst"

    # ── 1. Supabase GoTrue ────────────────────────────────────────────────
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.post(
                f"{SUPABASE_URL}/auth/v1/signup",
                json={
                    "email": email_candidate,
                    "password": req.password,
                    # Chỉ dữ liệu hiển thị; role KHÔNG đặt ở user_metadata
                    "data": {"display_name": display_name, "username": username},
                },
                headers=_gotrue_headers(),
            )
        if resp.status_code in (200, 201):
            data = resp.json()
            access_token = data.get("access_token")
            user_obj = data.get("user") or data
            if access_token:
                logger.info(f"[SUPABASE AUTH] Đăng ký thành công qua GoTrue: user={username}")
                return TokenResponse(
                    access_token=access_token,
                    expires_in=data.get("expires_in", 3600),
                    user_id=user_obj.get("id"),
                    role=role,
                    username=username,
                    display_name=display_name,
                    email=email_candidate,
                )
    except Exception as err:
        logger.debug(f"[SUPABASE AUTH] GoTrue signup không khả dụng ({err}), chuyển sang local fallback.")

    # ── 2. Local registry ─────────────────────────────────────────────────
    registry = _load_user_registry()
    lowered = username.lower()
    for existing_user, existing in registry.items():
        if existing_user.lower() == lowered or str(existing.get("email", "")).lower() == email_candidate.lower():
            raise HTTPException(status_code=400, detail="Tên đăng nhập đã tồn tại trên hệ thống.")

    user_id = f"user-{secrets.token_hex(8)}"
    registry[username] = {
        "password_hash": hash_password(req.password),
        "role": role,
        "display_name": display_name,
        "user_id": user_id,
        "email": email_candidate,
    }
    _save_user_registry(registry)

    token = _create_access_token({
        "sub": user_id,
        "user_id": user_id,
        "email": email_candidate,
        "role": role,
        "display_name": display_name,
        "username": username,
        "app_metadata": {"role": role},
        "user_metadata": {"display_name": display_name},
    })

    logger.info(f"[AUTH] Đăng ký thành công (local): user={username} id={user_id}")
    return TokenResponse(
        access_token=token,
        expires_in=JWT_EXPIRE_HOURS * 3600,
        user_id=user_id,
        role=role,
        username=username,
        display_name=display_name,
        email=email_candidate,
    )


@auth_router.get("/me", response_model=UserContext)
def get_me(user: UserContext = Depends(get_current_user)):
    """Lấy thông tin người dùng hiện tại từ token."""
    return user


# --------------------------------------------------------------------------
# Query Budget — hạn mức truy vấn theo ngày, trừ nguyên tử trong SQLite
# --------------------------------------------------------------------------
_DAILY_BUDGET_LIMIT = int(os.getenv("DAILY_QUERY_BUDGET", "100"))


def check_and_deduct_budget(user: UserContext):
    """Giới hạn số lượng truy vấn mỗi ngày trên từng user (admin không bị giới hạn)."""
    if user.role == "admin":
        return
    from app.core.state_store import get_state_store

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    allowed = get_state_store().try_consume_budget(user.user_id, today_str, _DAILY_BUDGET_LIMIT)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Quá hạn mức truy vấn ({_DAILY_BUDGET_LIMIT}/ngày). Vui lòng thử lại vào ngày mai."
        )
