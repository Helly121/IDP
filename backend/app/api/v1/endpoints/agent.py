
"""
Agent SSE streaming endpoint — The primary interface for the AI DevOps mentor.
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import require_auth
from app.schemas.agent import AgentChatMessageResponse, AgentRequest
from app.services import chat_history_service, project_service
from app.services.ai_service import run_agent_stream

router = APIRouter(prefix="/agent", tags=["Agent"])


async def _authorize_project_access(
    db: AsyncSession,
    project_id: uuid.UUID | None,
    current_user: dict,
) -> None:
    """Validate that the requested service exists and is accessible to the user."""
    if project_id is None:
        return
    project = await project_service.get_project_by_id(db, project_id)
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Service {project_id} not found",
        )
    if current_user.get("role") == "student" and str(project.owner_id) != current_user.get("sub"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not permitted to access chat history for another user's service",
        )


@router.get(
    "/history",
    response_model=list[AgentChatMessageResponse],
    summary="Fetch retained AI chat history for a service (or general workspace)",
)
async def get_agent_history(
    project_id: uuid.UUID | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_auth),
):
    """Return persisted chat messages scoped strictly to (user, project_id)."""
    await _authorize_project_access(db, project_id, current_user)
    uid = uuid.UUID(current_user["sub"])
    rows = await chat_history_service.list_messages(db, uid, project_id, limit=limit)
    return [AgentChatMessageResponse.model_validate(row) for row in rows]


@router.delete(
    "/history",
    summary="Clear retained AI chat history for a single service (or general workspace)",
)
async def clear_agent_history(
    project_id: uuid.UUID | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_auth),
):
    """Delete saved chat messages for this service without affecting other services."""
    await _authorize_project_access(db, project_id, current_user)
    uid = uuid.UUID(current_user["sub"])
    deleted = await chat_history_service.clear_messages(db, uid, project_id)
    return {"deleted": deleted}


@router.post(
    "/run",
    summary="Run the AI DevOps agent with SSE streaming",
    description=(
        "Accepts a natural-language message and streams the agent's multi-step "
        "reasoning as Server-Sent Events."
    ),
    response_class=StreamingResponse,
)
async def run_agent(
    payload: AgentRequest,
    current_user: dict = Depends(require_auth),
):
    """Run the agent for the authenticated user."""
    return StreamingResponse(
        run_agent_stream(
            message=payload.message,
            user_id=current_user["sub"],
            project_id=(
                str(payload.project_id) if payload.project_id else None
            ),
            session_id=payload.session_id,
            persist_user_turn=payload.persist_user_turn,
            system_notice=payload.system_notice,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
