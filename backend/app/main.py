"""
FastAPI Main Application Entrypoint.
Cung cấp toàn bộ hệ thống REST API và SSE Streaming cho AI-Agent Text-to-SQL.

Chạy từ thư mục backend/:  uvicorn app.main:app  (hoặc python run_server.py)
"""

import uuid
import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.core.config import settings
from app.core.auth import auth_router
from app.api.routers.health import router as health_router
from app.api.routers.domains import router as domains_router
from app.api.routers.chat import router as chat_router
from app.api.routers.benchmark import router as benchmark_router

logger = logging.getLogger("app")

BACKEND_DIR = Path(__file__).resolve().parent.parent

app = FastAPI(
    title="AI-Agent Text-to-SQL Self-Service Analytics API",
    description="Hệ thống trợ lý phân tích dữ liệu tự phục vụ, điều phối mô hình kép Qwen2.5 (Reasoner) & Qwen2.5-Coder qua LangGraph.",
    version="2.0.0"
)

# ── CORS ─────────────────────────────────────────────────────────────────
# Wildcard origin KHÔNG được đi cùng allow_credentials=True (trình duyệt sẽ gửi kèm cookie/credential
# tới bất kỳ site nào). Ở production bắt buộc liệt kê origin cụ thể qua CORS_ORIGINS.
_cors_origins = settings.cors_origins_list
_wildcard = "*" in _cors_origins
if _wildcard and settings.APP_ENV.lower() == "production":
    raise RuntimeError("CORS_ORIGINS='*' không được phép ở production. Hãy liệt kê domain frontend cụ thể.")

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=not _wildcard,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Không trả stacktrace / thông điệp nội bộ cho client; log đầy đủ kèm mã tra cứu."""
    error_id = uuid.uuid4().hex[:8]
    logger.exception(f"[{error_id}] Lỗi không mong đợi tại {request.method} {request.url.path}")
    return JSONResponse(status_code=500, content={"detail": f"Lỗi hệ thống nội bộ. Mã lỗi: {error_id}"})


# Tích hợp các Routers API
app.include_router(auth_router, prefix="/api")        # POST /api/auth/token
app.include_router(health_router, prefix="/api")
app.include_router(domains_router, prefix="/api")
app.include_router(chat_router, prefix="/api")
app.include_router(benchmark_router, prefix="/api")

# Gắn thư mục Frontend tĩnh nếu đã được build (static export)
frontend_out_dir = BACKEND_DIR.parent / "frontend" / "out"
if frontend_out_dir.exists():
    app.mount("/app", StaticFiles(directory=str(frontend_out_dir), html=True), name="frontend")


@app.get("/")
def root(request: Request):
    """Điểm chạm gốc cung cấp thông tin hệ thống và tài liệu OpenAPI hoặc chuyển hướng đến UI."""
    accept = request.headers.get("accept", "")
    if "text/html" in accept and frontend_out_dir.exists():
        return RedirectResponse(url="/app/")
    return {
        "message": "Chào mừng đến với AI-Agent Text-to-SQL Self-Service Analytics API!",
        "version": "2.0.0",
        "docs_url": "/docs",
        "openapi_url": "/openapi.json",
        "status": "ready"
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=True)
