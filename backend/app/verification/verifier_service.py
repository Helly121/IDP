"""
Unified Verification Service — Orchestrates UMIG compilation, structural
graph diffing, Z3 SMT formal policy verification, and blast-radius scoring
into a single VerificationBundle for staged mutating proposals.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.models.pending_action import ActionStatus, PendingAction
from app.models.project import Project
from app.models.user import User
from app.services import staging_service
from app.verification.blast_radius import compute_blast_radius
from app.verification.graph_builder import UMIGBuilder, compute_graph_delta
from app.verification.models import (
    BlastRadiusReport,
    CounterexampleWitness,
    GraphDelta,
    VerificationResult,
)
from app.verification.smt_verifier import SymbolicPolicyVerifier


class VerificationBundle(BaseModel):
    """Combined formal verification & blast-radius result for a staged proposal."""

    sat: bool
    risk_score: float
    risk_tier: str
    verification_ms: float
    blocked: bool = False
    verification_report: dict[str, Any] = Field(default_factory=dict)
    delta: GraphDelta
    verification_result: VerificationResult
    blast_radius: BlastRadiusReport
    violations: list[CounterexampleWitness] = Field(default_factory=list)
    repair_targets: list[dict[str, Any]] = Field(default_factory=list)


async def _load_tenant_context(
    db: AsyncSession,
    user_id: uuid.UUID | str | None,
) -> tuple[list[User], dict[str, Any]]:
    """Load User, Project, Deployment, and approved escalation context from SQLAlchemy."""
    uid: uuid.UUID | None = None
    if isinstance(user_id, uuid.UUID):
        uid = user_id
    elif isinstance(user_id, str) and user_id.strip():
        try:
            uid = uuid.UUID(user_id.strip())
        except ValueError:
            uid = None

    user_stmt = (
        select(User)
        .options(selectinload(User.projects).selectinload(Project.deployments))
        .order_by(User.id)
    )
    users = list((await db.execute(user_stmt)).scalars().all())

    role = "student"
    existing_replicas = 0
    existing_projects = 0
    approved_replicas: int | None = None

    target_user = next((u for u in users if uid is not None and u.id == uid), None)
    if target_user is not None:
        role = target_user.role.value if hasattr(target_user.role, "value") else str(target_user.role)
        projects = list(target_user.projects or [])
        existing_projects = len(projects)
        for proj in projects:
            for dep in getattr(proj, "deployments", []) or []:
                existing_replicas += int(getattr(dep, "replicas", 0) or 0)

        # Check for an approved replica escalation action for this user
        esc_stmt = (
            select(PendingAction)
            .where(
                PendingAction.user_id == uid,
                PendingAction.tool_name == "policy_approve_escalation",
                PendingAction.status == ActionStatus.APPROVED,
            )
            .order_by(PendingAction.reviewed_at.desc())
        )
        esc_actions = list((await db.execute(esc_stmt)).scalars().all())
        for esc in esc_actions:
            req_rep = (esc.tool_params or {}).get("requested_replicas")
            if isinstance(req_rep, int):
                approved_replicas = max(approved_replicas or 0, req_rep)

    user_context: dict[str, Any] = {
        "user_id": str(uid) if uid else "",
        "role": role,
        "existing_replicas": existing_replicas,
        "existing_projects": existing_projects,
    }
    if approved_replicas is not None:
        user_context["approved_replicas"] = approved_replicas

    return users, user_context


def _build_repair_targets(
    verification_result: VerificationResult,
    blast_radius: BlastRadiusReport,
    tool_name: str,
) -> list[dict[str, Any]]:
    """Build actionable repair targets from Z3 violations and blast-radius blocks."""
    targets: list[dict[str, Any]] = [
        {
            "rule_id": v.rule_id or v.property_name,
            "file": v.file,
            "node_id": v.node_id,
            "expected_bound": v.expected_bound,
            "actual_value": v.actual_value,
            "hint": v.remediation_hint,
        }
        for v in verification_result.violations
    ]

    if verification_result.sat and blast_radius.risk_score >= settings.BLAST_RADIUS_BLOCK_THRESHOLD:
        targets.append(
            {
                "rule_id": "BLAST_RADIUS_THRESHOLD_EXCEEDED",
                "file": None,
                "node_id": blast_radius.affected_nodes[0] if blast_radius.affected_nodes else None,
                "expected_bound": f"< {settings.BLAST_RADIUS_BLOCK_THRESHOLD}",
                "actual_value": blast_radius.risk_score,
                "hint": (
                    f"Reduce the scope or tier impact of the '{tool_name}' proposal so "
                    f"blast-radius risk_score falls below {settings.BLAST_RADIUS_BLOCK_THRESHOLD}."
                ),
            }
        )
    return targets


async def verify_staged_proposal(
    db: AsyncSession,
    session_id: uuid.UUID | str,
    user_id: uuid.UUID | str | None,
    tool_name: str,
    tool_params: dict[str, Any] | None = None,
    *,
    real_iac_root: Path | None = None,
    real_workflows_root: Path | None = None,
    real_k8s_root: Path | None = None,
) -> VerificationBundle:
    """
    Execute the end-to-end formal verification and blast-radius pipeline on a
    staged workspace snapshot:
      UMIGBuilder (base + staged) -> compute_graph_delta -> SymbolicPolicyVerifier
      -> compute_blast_radius -> VerificationBundle.
    """
    start = time.perf_counter()

    roots = staging_service.resolve_effective_roots(
        session_id=session_id,
        real_iac_root=real_iac_root,
        real_workflows_root=real_workflows_root,
        real_k8s_root=real_k8s_root,
    )
    users, user_context = await _load_tenant_context(db, user_id)

    G_base = UMIGBuilder.build(
        iac_root=roots["baseline"]["iac"],
        workflows_root=roots["baseline"]["workflows"],
        k8s_root=roots["baseline"]["k8s"],
        tenants=users,
    )
    G_staged = UMIGBuilder.build(
        iac_root=roots["staged"]["iac"],
        workflows_root=roots["staged"]["workflows"],
        k8s_root=roots["staged"]["k8s"],
        tenants=users,
    )

    delta = compute_graph_delta(G_base, G_staged)

    verifier = SymbolicPolicyVerifier(
        iac_root=roots["staged"]["iac"],
        k8s_root=roots["staged"]["k8s"],
    )
    verification_result = verifier.verify(G_staged, delta, user_context)

    blast_radius = compute_blast_radius(G_base, G_staged, delta)

    verification_ms = round((time.perf_counter() - start) * 1000, 3)

    if verification_result.sat:
        effective_tier = blast_radius.risk_tier
        summary = blast_radius.summary
    else:
        effective_tier = (
            "CRITICAL"
            if blast_radius.risk_tier == "CRITICAL"
            else "HIGH"
        )
        summary = verification_result.summary

    blocked = (not verification_result.sat) or (
        blast_radius.risk_score >= settings.BLAST_RADIUS_BLOCK_THRESHOLD
    )

    verification_report = {
        "sat": verification_result.sat,
        "risk_tier": effective_tier,
        "summary": summary,
        "impact_paths": blast_radius.impact_paths,
        "violations": [v.model_dump() for v in verification_result.violations],
        "verification_ms": verification_ms,
        "risk_score": blast_radius.risk_score,
        "blocked": blocked,
        "tool_name": tool_name,
    }

    repair_targets = _build_repair_targets(
        verification_result, blast_radius, tool_name
    )

    return VerificationBundle(
        sat=verification_result.sat,
        risk_score=blast_radius.risk_score,
        risk_tier=effective_tier,
        verification_ms=verification_ms,
        blocked=blocked,
        verification_report=verification_report,
        delta=delta,
        verification_result=verification_result,
        blast_radius=blast_radius,
        violations=list(verification_result.violations),
        repair_targets=repair_targets,
    )
