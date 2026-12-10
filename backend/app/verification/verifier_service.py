"""Unified infrastructure verification orchestration for the DevHub agent."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path, PurePath
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.models.deployment import Deployment
from app.models.project import Project
from app.models.user import User
from app.services import approval_service, staging_service
from app.verification.blast_radius import compute_blast_radius
from app.verification.graph_builder import UMIGBuilder, compute_graph_delta
from app.verification.models import BlastRadiusReport, GraphDelta, VerificationResult
from app.verification.smt_verifier import SymbolicPolicyVerifier


@dataclass
class VerificationBundle:
    """Complete, serializable result of one staged verification pass."""

    sat: bool
    verification: VerificationResult
    risk_report: BlastRadiusReport
    graph_delta: GraphDelta
    baseline_roots: dict[str, Path]
    staged_roots: dict[str, Path]
    user_context: dict[str, Any]
    project_metadata: list[dict[str, Any]]
    deployment_metadata: list[dict[str, Any]]
    verification_ms: float
    duration_ms: float
    offending_files: list[str]
    offending_nodes: list[str]

    @property
    def risk_score(self) -> float:
        return self.risk_report.risk_score

    @property
    def risk_tier(self) -> str:
        return self.risk_report.risk_tier

    @property
    def violations(self) -> list[Any]:
        return self.verification.violations

    def to_dict(self) -> dict[str, Any]:
        result = self.verification.to_dict()
        delta = self.graph_delta.to_dict()
        risk = self.risk_report.to_dict()
        payload = {
            **result,
            **delta,
            "risk_score": risk["risk_score"],
            "risk_tier": risk["risk_tier"],
            "risk_report": risk,
            "blast_radius": risk,
            "baseline_roots": {k: str(v) for k, v in self.baseline_roots.items()},
            "staged_roots": {k: str(v) for k, v in self.staged_roots.items()},
            "project_metadata": self.project_metadata,
            "deployment_metadata": self.deployment_metadata,
            "user_context": {
                key: value for key, value in self.user_context.items()
                if key not in {"user", "users", "projects", "deployments"}
            },
            "offending_files": self.offending_files,
            "offending_nodes": self.offending_nodes,
            "verification_ms": round(self.verification_ms, 3),
            "duration_ms": round(self.duration_ms, 3),
        }
        return _json_safe(payload)


def _json_safe(value: Any) -> Any:
    """Convert Path, UUID, Enum, datetime, and set objects into JSON-serializable primitives."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (PurePath, uuid.UUID)):
        return str(value)
    if isinstance(value, Enum):
        return _json_safe(value.value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(item) for item in value]
    return str(value)


async def _load_identity_and_metadata(
    db: AsyncSession,
    user_id: uuid.UUID,
    project_id: uuid.UUID | None,
) -> tuple[User | None, list[Project], list[Deployment], dict[str, Any]]:
    user = await db.get(User, user_id)
    stmt = (
        select(Project)
        .where(Project.owner_id == user_id)
        .options(selectinload(Project.deployments))
    )
    if project_id is not None:
        stmt = stmt.where(Project.id == project_id)
    result = await db.execute(stmt)
    projects = list(result.scalars().all())

    deployments: list[Deployment] = []
    project_metadata: list[dict[str, Any]] = []
    deployment_metadata: list[dict[str, Any]] = []
    for project in projects:
        project_metadata.append({
            "id": str(project.id),
            "owner_id": str(project.owner_id),
            "service_name": project.service_name,
            "language": project.language,
            "framework": project.framework,
        })
        for deployment in project.deployments:
            deployments.append(deployment)
            deployment_metadata.append({
                "id": str(deployment.id),
                "project_id": str(deployment.project_id),
                "status": getattr(deployment.status, "value", str(deployment.status)),
                "replicas": deployment.replicas,
                "db_type": getattr(deployment.db_type, "value", str(deployment.db_type)),
                "cost_estimate": float(deployment.cost_estimate or 0),
                "namespace": deployment.namespace,
            })

    approved_bound = await approval_service.get_approved_replica_escalation(db, user_id)
    identity = {
        "user_id": str(user_id),
        "role": getattr(user.role, "value", str(user.role)) if user else "",
        "approved_quota_escalation": approved_bound is not None,
        "approved_max_replicas": approved_bound,
    }
    return user, projects, deployments, identity


async def verify_proposal(
    db: AsyncSession,
    agent_session_id: str | uuid.UUID,
    authenticated_user_id: str | uuid.UUID,
    proposed_tool_name: str,
    proposed_tool_params: dict[str, Any] | None = None,
    project_id: str | uuid.UUID | None = None,
    proposal_id: str | uuid.UUID | None = None,
) -> VerificationBundle:
    """Stage-independent verification entry point; caller must stage first."""
    started = time.perf_counter()
    session_id = uuid.UUID(str(agent_session_id))
    user_id = uuid.UUID(str(authenticated_user_id))
    target_project_id = uuid.UUID(str(project_id)) if project_id else None

    user, projects, deployments, identity = await _load_identity_and_metadata(
        db, user_id, target_project_id
    )
    roots = staging_service.resolve_effective_roots(session_id, proposal_id)

    base_graph = UMIGBuilder(**roots["baseline"]).build(
        users=[user] if user else [],
        projects=projects,
        deployments=deployments,
    )
    staged_graph = UMIGBuilder(**roots["staged"]).build(
        users=[user] if user else [],
        projects=projects,
        deployments=deployments,
    )

    parse_errors = (
        base_graph.graph.get("parse_errors", [])
        + staged_graph.graph.get("parse_errors", [])
    )
    if parse_errors:
        raise ValueError(f"Graph compilation reported parse errors: {parse_errors}")

    graph_delta = compute_graph_delta(base_graph, staged_graph)
    existing_replicas = sum(
        int(deployment.replicas or 0) for deployment in deployments
    )

    tenant_context: dict[str, Any] = {
        **identity,
        "user": user,
        "users": [user] if user else [],
        "projects": projects,
        "deployments": deployments,
        "existing_replicas": existing_replicas,
        "owner": str(user_id),
        "repository_root": settings.resolve_k8s_dir().parent,
    }

    verification = SymbolicPolicyVerifier().verify(
        staged_graph,
        graph_delta,
        tenant_context,
    )
    risk_report = compute_blast_radius(base_graph, staged_graph, graph_delta)

    offending_files: set[str] = set()
    offending_nodes: set[str] = set()
    for witness in verification.violations:
        offending_files.update(witness.details.get("file_paths", []))
        offending_nodes.update(witness.details.get("node_ids", []))

    project_metadata = []
    deployment_metadata = []
    for project in projects:
        project_metadata.append({
            "id": str(project.id),
            "owner_id": str(project.owner_id),
            "service_name": project.service_name,
            "language": project.language,
            "framework": project.framework,
        })
        for deployment in project.deployments:
            deployment_metadata.append({
                "id": str(deployment.id),
                "project_id": str(deployment.project_id),
                "status": getattr(deployment.status, "value", str(deployment.status)),
                "replicas": deployment.replicas,
                "db_type": getattr(deployment.db_type, "value", str(deployment.db_type)),
                "namespace": deployment.namespace,
            })

    duration_ms = (time.perf_counter() - started) * 1000
    return VerificationBundle(
        sat=verification.sat,
        verification=verification,
        risk_report=risk_report,
        graph_delta=graph_delta,
        baseline_roots=roots["baseline"],
        staged_roots=roots["staged"],
        user_context=tenant_context,
        project_metadata=project_metadata,
        deployment_metadata=deployment_metadata,
        verification_ms=verification.verification_ms,
        duration_ms=duration_ms,
        offending_files=sorted(offending_files),
        offending_nodes=sorted(offending_nodes),
    )


# Descriptive aliases for callers and tests.
verify_infrastructure_change = verify_proposal

__all__ = ["VerificationBundle", "verify_proposal", "verify_infrastructure_change"]
