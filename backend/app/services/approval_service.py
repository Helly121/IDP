"""
Approval workflow service — CRUD operations for PendingAction records
and execution of approved mutating tool calls.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pending_action import PendingAction, ActionStatus
from app.models.user import User, UserRole
from app.mcp_servers.registry import registry

logger = logging.getLogger(__name__)


async def create_pending_action(
    db: AsyncSession,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
    tool_name: str,
    tool_params: dict,
    risk_score: float | None = None,
    verification_report: dict | None = None,
    proposal_id: uuid.UUID | None = None,
) -> PendingAction:
    """Create a new pending action record for a mutating tool call."""
    safe_params = json.loads(
        json.dumps(tool_params, default=lambda o: o.isoformat() if hasattr(o, "isoformat") else str(o))
    )
    safe_report = (
        json.loads(
            json.dumps(verification_report, default=lambda o: o.isoformat() if hasattr(o, "isoformat") else str(o))
        )
        if verification_report is not None
        else None
    )
    action = PendingAction(
        session_id=session_id,
        user_id=user_id,
        tool_name=tool_name,
        tool_params=safe_params,
        status=ActionStatus.PENDING,
        risk_score=risk_score,
        verification_report=safe_report,
        proposal_id=proposal_id,
    )
    db.add(action)
    await db.flush()
    logger.info("Created pending action %s for tool '%s'", action.id, tool_name)
    return action


async def list_pending_actions(db: AsyncSession) -> list[PendingAction]:
    """List all pending approval requests, newest first."""
    stmt = (
        select(PendingAction)
        .where(PendingAction.status == ActionStatus.PENDING)
        .order_by(PendingAction.created_at.desc())
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def list_all_actions(db: AsyncSession, limit: int = 50) -> list[PendingAction]:
    """List all actions (including approved/rejected), newest first."""
    stmt = (
        select(PendingAction)
        .order_by(PendingAction.created_at.desc())
        .limit(limit)
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def get_action(db: AsyncSession, action_id: uuid.UUID) -> PendingAction | None:
    """Fetch a single PendingAction by ID."""
    return await db.get(PendingAction, action_id)


async def get_approved_replica_escalation(
    db: AsyncSession,
    user_id: uuid.UUID,
) -> int | None:
    """Return the largest successfully approved replica bound for a user."""
    stmt = select(PendingAction).where(
        PendingAction.user_id == user_id,
        PendingAction.tool_name == "policy_approve_escalation",
        PendingAction.status == ActionStatus.APPROVED,
    )
    result = await db.execute(stmt)
    approved_limits: list[int] = []
    for action in result.scalars().all():
        outcome = action.result
        if not isinstance(outcome, dict) or outcome.get("success") is not True:
            continue
        data = outcome.get("data")
        if (
            not isinstance(data, dict)
            or data.get("approved") is not True
            or str(data.get("user_id")) != str(user_id)
        ):
            continue
        replicas = data.get("approved_replicas")
        if isinstance(replicas, int) and not isinstance(replicas, bool):
            approved_limits.append(replicas)
    return max(approved_limits, default=None)


async def approve_action(
    db: AsyncSession,
    action_id: uuid.UUID,
    reviewer_id: uuid.UUID,
) -> PendingAction | None:
    """
    Approve a pending action:
    1. Validate the reviewer has guide/admin role
    2. Mark the action as approved
    3. Execute the tool call
    4. Store the result
    """
    action = await db.get(PendingAction, action_id)
    if action is None:
        return None
    if action.status != ActionStatus.PENDING:
        raise ValueError(f"Action is already {action.status.value}")

    # Validate reviewer role
    reviewer = await db.get(User, reviewer_id)
    if reviewer is None:
        raise ValueError("Reviewer not found")
    if reviewer.role not in (UserRole.GUIDE, UserRole.ADMIN):
        raise ValueError("Only guides and admins can approve actions")

    report = action.verification_report
    if isinstance(report, dict) and (
        report.get("sat") is False or report.get("passed") is False
    ):
        raise ValueError(
            "Formal policy verification failed; this action cannot be approved"
        )

    # Mark approved
    action.status = ActionStatus.APPROVED
    action.reviewed_by = reviewer_id
    action.reviewed_at = datetime.now(timezone.utc)
    await db.flush()

    # Inject server-side approver_id for policy escalation approval
    if action.tool_name == "policy_approve_escalation":
        action.tool_params["approver_id"] = str(reviewer_id)
        if "user_id" not in action.tool_params and action.user_id:
            action.tool_params["user_id"] = str(action.user_id)

    # Build execution context
    ctx = {
        "user_id": str(action.user_id) if action.user_id else None,
        "session_id": str(action.session_id) if action.session_id else None,
        "reviewer_id": str(reviewer_id),
        "proposal_id": str(action.proposal_id) if action.proposal_id else None,
    }

    # Execute the tool
    try:
        tool_result = await registry.dispatch(action.tool_name, action.tool_params, ctx=ctx)
        action.result = tool_result.to_dict()
        await db.flush()
        logger.info("Approved action %s executed: success=%s", action_id, tool_result.success)
    except Exception as e:
        action.result = {"success": False, "error": str(e)}
        await db.flush()
        logger.error("Approved action %s execution failed: %s", action_id, e)

    # Clean up staging workspace for this session upon approval
    from app.services.staging_service import cleanup_proposal_staging
    if action.session_id:
        cleanup_proposal_staging(action.session_id, action.proposal_id)

    return action


async def reject_action(
    db: AsyncSession,
    action_id: uuid.UUID,
    reviewer_id: uuid.UUID,
    reason: str | None = None,
) -> PendingAction | None:
    """Reject a pending action with an optional reason and clean up staging workspace."""
    action = await db.get(PendingAction, action_id)
    if action is None:
        return None
    if action.status != ActionStatus.PENDING:
        raise ValueError(f"Action is already {action.status.value}")

    reviewer = await db.get(User, reviewer_id)
    if reviewer is None:
        raise ValueError("Reviewer not found")
    if reviewer.role not in (UserRole.GUIDE, UserRole.ADMIN):
        raise ValueError("Only guides and admins can reject actions")

    action.status = ActionStatus.REJECTED
    action.reviewed_by = reviewer_id
    action.reviewed_at = datetime.now(timezone.utc)
    action.rejection_reason = reason
    await db.flush()

    logger.info("Rejected action %s: %s", action_id, reason or "no reason given")

    # Clean up staging workspace for this session upon rejection
    from app.services.staging_service import cleanup_proposal_staging
    if action.session_id:
        cleanup_proposal_staging(action.session_id, action.proposal_id)

    return action

