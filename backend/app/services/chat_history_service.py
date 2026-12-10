"""
Persistence and compact context-builder for per-service AI chat threads.

Chats are strictly partitioned by (user_id, project_id):
- project_id = <uuid>: unique retained thread for that specific service
- project_id = None: general platform workspace thread
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_chat_message import AgentChatMessage


async def list_messages(
    db: AsyncSession,
    user_id: uuid.UUID,
    project_id: uuid.UUID | None = None,
    limit: int = 100,
) -> list[AgentChatMessage]:
    """Return chronological chat messages scoped strictly to (user_id, project_id)."""
    stmt = select(AgentChatMessage).where(AgentChatMessage.user_id == user_id)
    if project_id is not None:
        stmt = stmt.where(AgentChatMessage.project_id == project_id)
    else:
        stmt = stmt.where(AgentChatMessage.project_id.is_(None))

    stmt = stmt.order_by(AgentChatMessage.created_at.desc(), AgentChatMessage.id.desc()).limit(limit)
    result = await db.execute(stmt)
    rows = list(result.scalars().all())
    rows.reverse()
    return rows


async def append_message(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    project_id: uuid.UUID | None,
    role: str,
    content: str | None = None,
    events: list[dict[str, Any]] | None = None,
) -> AgentChatMessage:
    """Persist a single chat turn (`user`, `system_notice`, or `agent`) for a service."""
    msg = AgentChatMessage(
        user_id=user_id,
        project_id=project_id,
        role=role,
        content=content,
        events=events,
    )
    db.add(msg)
    await db.flush()
    return msg


async def clear_messages(
    db: AsyncSession,
    user_id: uuid.UUID,
    project_id: uuid.UUID | None = None,
) -> int:
    """Delete all saved chat messages for (user_id, project_id)."""
    stmt = delete(AgentChatMessage).where(AgentChatMessage.user_id == user_id)
    if project_id is not None:
        stmt = stmt.where(AgentChatMessage.project_id == project_id)
    else:
        stmt = stmt.where(AgentChatMessage.project_id.is_(None))
    result = await db.execute(stmt)
    return int(result.rowcount or 0)


def _summarize_agent_events(events: list[dict[str, Any]] | None) -> str:
    """Extract a concise one-line summary of an agent turn for LLM continuity."""
    if not events:
        return ""
    parts: list[str] = []
    tools_run: list[str] = []
    for ev in events:
        ev_type = ev.get("type")
        data = ev.get("data") or {}
        if ev_type == "tool_call" and data.get("tool_name"):
            tools_run.append(str(data["tool_name"]))
        elif ev_type == "approval_required" and data.get("tool_name"):
            parts.append(
                f"Queued {data['tool_name']} for approval (action_id={data.get('action_id')})"
            )
        elif ev_type == "final_response" and data.get("message"):
            parts.append(str(data["message"])[:280].replace("\n", " "))
        elif ev_type == "error" and data.get("message"):
            parts.append(f"Error: {str(data['message'])[:180]}")
    if tools_run and not parts:
        parts.append(f"Executed tools: {', '.join(tools_run[:5])}")
    return " | ".join(parts)[:320]


def build_compact_conversation_history(
    messages: list[AgentChatMessage],
    *,
    max_turns: int = 6,
) -> str:
    """
    Format recent saved messages into a token-lean conversation block so the agent
    retains per-service continuity across requests without breaching Groq 8K TPM.
    """
    if not messages:
        return ""

    recent = messages[-max_turns:]
    lines: list[str] = []
    for msg in recent:
        if msg.role == "user" and msg.content:
            snippet = msg.content.strip()[:220].replace("\n", " ")
            lines.append(f"User: {snippet}")
        elif msg.role == "system_notice" and msg.content:
            snippet = msg.content.strip()[:160].replace("\n", " ")
            lines.append(f"System: {snippet}")
        elif msg.role == "agent":
            summary = _summarize_agent_events(msg.events) or (msg.content or "")[:280]
            if summary:
                lines.append(f"Assistant: {summary}")

    if not lines:
        return ""
    return "[Previous Conversation For This Service]\n" + "\n".join(lines)
