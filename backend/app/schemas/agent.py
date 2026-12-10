"""
Pydantic v2 schemas for the Agent system — requests, SSE events, and approvals.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field


class AgentRequest(BaseModel):
    message: str = Field(..., description="User message to the agent")
    user_id: str | None = Field(
        default=None,
        description="UUID of the requesting user (derived from JWT if authenticated)",
    )
    project_id: UUID | None = Field(
        default=None,
        description="Optional project UUID to scope the agent's workload context",
    )
    session_id: UUID | None = Field(
        default=None,
        description="Optional agent session ID for staging and continuation",
    )
    persist_user_turn: bool = Field(
        default=True,
        description="Whether to store the incoming message as a user chat turn",
    )
    system_notice: str | None = Field(
        default=None,
        description="Optional system notice to persist instead of raw continuation prompt",
    )


class AgentChatMessageResponse(BaseModel):
    """Persisted per-service AI chat message turn."""

    id: UUID
    project_id: UUID | None = None
    role: str
    content: str | None = None
    events: list[dict[str, Any]] | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class AgentEventType(str, Enum):
    """Types of SSE events the agent can emit."""
    THINKING = "thinking"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    APPROVAL_REQUIRED = "approval_required"
    VERIFICATION_FEEDBACK = "verification_feedback"
    FINAL_RESPONSE = "final_response"
    ERROR = "error"


class AgentEvent(BaseModel):
    """A single SSE event from the agent stream."""
    type: AgentEventType
    data: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime | None = None

    def to_sse(self) -> str:
        """Format as a Server-Sent Event string."""
        import json
        payload = self.model_dump(mode="json")
        return f"event: {self.type.value}\ndata: {json.dumps(payload)}\n\n"


class PendingActionStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class PendingActionResponse(BaseModel):
    """Response schema for a pending approval action."""
    id: UUID
    session_id: UUID | None = None
    user_id: UUID
    tool_name: str
    tool_params: dict[str, Any]
    status: PendingActionStatus
    reviewed_by: UUID | None = None
    reviewed_at: datetime | None = None
    rejection_reason: str | None = None
    result: dict[str, Any] | None = None
    risk_score: float | None = None
    verification_report: dict[str, Any] | None = None
    created_at: datetime
    proposal_id: UUID | None = None

    model_config = {"from_attributes": True}


class ApprovalDecision(BaseModel):
    """Input for approving or rejecting an action.

    Note: reviewer identity is derived from the request's JWT token on the server.
    Clients do not supply a reviewer_id — this prevents impersonation.
    """
    reason: str | None = Field(None, description="Optional reason for rejection or approval note")
