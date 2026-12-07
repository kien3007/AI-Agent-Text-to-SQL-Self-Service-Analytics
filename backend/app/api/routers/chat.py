"""
Chat & SSE Streaming API Router.
Xử lý các câu hỏi ngôn ngữ tự nhiên từ người dùng,
truyền dữ liệu nhật ký suy nghĩ thời gian thực qua Server-Sent Events (SSE),
và quản lý phê duyệt Human-In-The-Loop (HITL Gate).

State (phiên HITL, lịch sử hội thoại, hạn mức) được lưu trong SQLite qua StateStore
nên an toàn khi chạy nhiều worker và không mất khi khởi động lại.
"""

import json
import uuid
import logging
from typing import Dict, Optional, List

from fastapi import APIRouter, HTTPException, Request, Depends
from sse_starlette.sse import EventSourceResponse
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool

from app.agent.state import AgentState
from app.agent.graph import AgentOrchestrator
from app.core.auth import get_current_user, UserContext, check_and_deduct_budget
from app.core.logger import log_audit_event
from app.core.state_store import get_state_store
from app.schemas.api import ChatRequest, ChatResponse, HITLDecisionRequest, FeedbackRequest

logger = logging.getLogger("chat")

router = APIRouter(prefix="/chat", tags=["Chat"])


class _SessionStoreView:
    """Giao diện kiểu dict cho các phiên HITL đang chờ duyệt (lưu bền trong SQLite)."""

    def __setitem__(self, session_id: str, state: AgentState) -> None:
        get_state_store().save_session(session_id, state.user_id, state.model_dump(mode="json"))

    def get(self, session_id: str) -> Optional[AgentState]:
        data = get_state_store().get_session(session_id)
        return AgentState(**data) if data else None

    def pop(self, session_id: str, default=None) -> Optional[AgentState]:
        data = get_state_store().pop_session(session_id)
        return AgentState(**data) if data else default

    def __contains__(self, session_id: str) -> bool:
        return get_state_store().has_session(session_id)


SESSION_STORE = _SessionStoreView()

# Khởi tạo instance AgentOrchestrator dùng chung
orchestrator = AgentOrchestrator(use_explain=True)


def _internal_error(context: str) -> HTTPException:
    """Ghi log chi tiết phía server, chỉ trả mã lỗi tra cứu cho client (không lộ nội bộ)."""
    error_id = uuid.uuid4().hex[:8]
    logger.exception(f"[{error_id}] {context}")
    return HTTPException(status_code=500, detail=f"{context}. Mã lỗi: {error_id}")


def _convert_state_to_response(state: AgentState) -> ChatResponse:
    """Chuyển đổi đối tượng AgentState nội bộ thành ChatResponse chuẩn API."""
    return ChatResponse(
        session_id=state.session_id,
        domain_id=state.domain_id,
        user_query=state.user_query,
        complexity_level=state.complexity_level,
        clarification_needed=state.clarification_needed,
        clarification_question=state.clarification_question,
        requires_hitl=state.requires_hitl,
        hitl_approved=state.hitl_approved,
        sql_query=state.sql_query,
        final_response=state.final_response,
        chart_config=state.chart_config,
        column_names=state.column_names,
        query_result=state.query_result,
        execution_time_ms=state.execution_time_ms,
        steps_executed=state.steps_executed
    )


def _load_history(user: UserContext, conversation_id: Optional[str]) -> List[Dict]:
    if not conversation_id:
        return []
    return get_state_store().load_history(user.user_id, conversation_id, max_messages=6)


def _save_history(user: UserContext, conversation_id: Optional[str], query: str, response: Optional[str]):
    if conversation_id:
        get_state_store().append_turn(user.user_id, conversation_id, query, response or "")


def _build_initial_state(req: ChatRequest, user: UserContext) -> Dict:
    initial_state = {
        "user_query": req.query,
        "domain_id": req.domain_id,
        "conversation_history": _load_history(user, req.conversation_id),
        "user_id": user.user_id,
        "user_role": user.role
    }
    if req.session_id:
        initial_state["session_id"] = req.session_id
    return initial_state


def _audit_success(user: UserContext, action: str, state: AgentState) -> None:
    log_audit_event(
        user_id=user.user_id,
        action=action,
        domain_id=state.domain_id,
        sql_query=state.sql_query,
        details={"tables_used": state.schema_context.selected_tables if state.schema_context else []}
    )


@router.post("", response_model=ChatResponse)
async def execute_query_sync(req: ChatRequest, user: UserContext = Depends(get_current_user)):
    """Thực thi câu hỏi tự nhiên theo cơ chế đồng bộ (blocking REST API)."""
    check_and_deduct_budget(user)
    try:
        initial_state = _build_initial_state(req, user)
        state = await run_in_threadpool(
            orchestrator.invoke, input_val=initial_state, domain_id=req.domain_id
        )

        if state.requires_hitl and state.hitl_approved is None:
            SESSION_STORE[state.session_id] = state
        else:
            _save_history(user, req.conversation_id, req.query, state.final_response)
            _audit_success(user, "QUERY_SUCCESS_SYNC", state)

        return _convert_state_to_response(state)
    except HTTPException:
        raise
    except Exception:
        raise _internal_error("Lỗi thực thi Agent")


@router.post("/stream")
async def execute_query_stream(req: ChatRequest, request: Request, user: UserContext = Depends(get_current_user)):
    """
    Thực thi câu hỏi tự nhiên và phát luồng sự kiện Server-Sent Events (SSE).
    Đồ thị LangGraph (đồng bộ, gọi LLM/DB) chạy trong threadpool để không chặn event loop.
    """
    check_and_deduct_budget(user)
    initial_state = _build_initial_state(req, user)

    async def event_generator():
        current_state: Optional[AgentState] = None
        try:
            stream = orchestrator.stream(input_val=initial_state, domain_id=req.domain_id)
            async for step_name, current_state in iterate_in_threadpool(stream):
                if await request.is_disconnected():
                    logger.info("Client ngắt kết nối SSE, dừng phát sự kiện.")
                    return

                yield {
                    "event": "step",
                    "data": json.dumps({
                        "step": step_name,
                        "session_id": current_state.session_id,
                        "domain_id": current_state.domain_id,
                        "complexity_level": current_state.complexity_level,
                        "sql_query": current_state.sql_query
                    }, ensure_ascii=False)
                }

                if current_state.clarification_needed:
                    yield {
                        "event": "clarification",
                        "data": json.dumps({
                            "session_id": current_state.session_id,
                            "question": current_state.clarification_question
                        }, ensure_ascii=False)
                    }
                    return

                if current_state.requires_hitl and current_state.hitl_approved is None:
                    SESSION_STORE[current_state.session_id] = current_state
                    yield {
                        "event": "hitl_required",
                        "data": json.dumps({
                            "session_id": current_state.session_id,
                            "sql_query": current_state.sql_query,
                            "warning": "Truy vấn lớn cần phê duyệt trước khi thực thi."
                        }, ensure_ascii=False)
                    }
                    return

            if current_state is None:
                yield {"event": "error", "data": json.dumps({"error": "Agent không trả về kết quả."}, ensure_ascii=False)}
                return

            _save_history(user, req.conversation_id, req.query, current_state.final_response)
            _audit_success(user, "QUERY_SUCCESS_STREAM", current_state)

            yield {
                "event": "complete",
                "data": json.dumps(_convert_state_to_response(current_state).model_dump(), ensure_ascii=False, default=str)
            }
        except Exception:
            error_id = uuid.uuid4().hex[:8]
            logger.exception(f"[{error_id}] Lỗi khi stream Agent")
            yield {
                "event": "error",
                "data": json.dumps({"error": f"Lỗi xử lý truy vấn. Mã lỗi: {error_id}"}, ensure_ascii=False)
            }

    return EventSourceResponse(event_generator())


@router.post("/hitl", response_model=ChatResponse)
async def handle_hitl_decision(req: HITLDecisionRequest, user: UserContext = Depends(get_current_user)):
    """
    Tiếp tục thực thi câu lệnh SQL bị tạm dừng sau khi người dùng bấm Duyệt/Từ chối.
    - Chỉ chủ phiên hoặc admin được ra quyết định.
    - Chỉ admin được sửa SQL (sql_override), và SQL sửa vẫn phải qua lại Plan Validator.
    """
    state = SESSION_STORE.get(req.session_id)
    is_admin = user.role == "admin"
    if not state or (state.user_id != user.user_id and not is_admin):
        # Không phân biệt "không tồn tại" và "không có quyền" để tránh dò session_id
        raise HTTPException(status_code=404, detail=f"Không tìm thấy phiên '{req.session_id}' đang chờ duyệt HITL.")

    if req.sql_override and req.approved:
        if not is_admin:
            raise HTTPException(status_code=403, detail="Chỉ Administrator được chỉnh sửa SQL trước khi duyệt.")
        validation = await run_in_threadpool(
            orchestrator.validator_node.plan_validator.validate,
            sql=req.sql_override,
            schema_context=state.schema_context,
            use_explain=True,
        )
        if not validation.is_valid:
            raise HTTPException(
                status_code=400,
                detail={"message": "SQL chỉnh sửa không vượt qua kiểm định an toàn.", "errors": validation.errors},
            )
        state.sql_query = req.sql_override
        state.validation_result = validation

    # Lấy và xóa phiên nguyên tử: một phiên chỉ được quyết định đúng một lần
    if SESSION_STORE.pop(req.session_id) is None:
        raise HTTPException(status_code=409, detail="Phiên này đã được xử lý.")

    try:
        finished_state = await run_in_threadpool(orchestrator.resume_hitl, state, req.approved)
        log_audit_event(
            user_id=user.user_id,
            action="HITL_DECISION",
            domain_id=finished_state.domain_id,
            sql_query=finished_state.sql_query,
            details={"approved": req.approved, "owner": state.user_id, "sql_overridden": bool(req.sql_override)},
        )
        return _convert_state_to_response(finished_state)
    except Exception:
        raise _internal_error("Lỗi khi tiếp tục phiên HITL")


@router.post("/feedback")
async def record_chat_feedback(req: FeedbackRequest, user: UserContext = Depends(get_current_user)):
    """
    Tiếp nhận phản hồi người dùng (Thumbs Up / Thumbs Down) và ghi vào Long-Term Memory.
    Bắt buộc đăng nhập: phản hồi ảnh hưởng tới few-shot examples của mọi người dùng.
    """
    if req.rating.lower() not in ("up", "down"):
        raise HTTPException(status_code=400, detail="Trường rating phải là 'up' hoặc 'down'.")

    if req.sql_query and req.rating.lower() == "up":
        # Chỉ lưu "good plan" nếu SQL vẫn an toàn — tránh đưa SQL độc hại vào few-shot
        validation = orchestrator.validator_node.plan_validator.validate(sql=req.sql_query, use_explain=False)
        if not validation.is_valid:
            raise HTTPException(status_code=400, detail="SQL không hợp lệ, không thể ghi nhận làm mẫu tốt.")

    try:
        return orchestrator.record_user_feedback(
            query=req.query,
            sql=req.sql_query,
            rating=req.rating,
            domain_id=req.domain_id or "default",
            session_id=req.session_id,
            notes=req.notes,
            user_id=user.user_id
        )
    except Exception:
        raise _internal_error("Lỗi khi lưu phản hồi đánh giá")
