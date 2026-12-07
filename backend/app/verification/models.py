from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class NodeType(str, Enum):
    TF_MODULE = "TF_MODULE"
    TF_RESOURCE = "TF_RESOURCE"
    TF_VAR = "TF_VAR"

    K8S_NAMESPACE = "K8S_NAMESPACE"
    K8S_WORKLOAD = "K8S_WORKLOAD"
    K8S_SERVICE = "K8S_SERVICE"
    K8S_TEMPLATE = "K8S_TEMPLATE"

    CI_WORKFLOW = "CI_WORKFLOW"
    CI_JOB = "CI_JOB"
    CI_SECRET = "CI_SECRET"

    DB_TENANT = "DB_TENANT"


class EdgeType(str, Enum):
    PROVISIONS = "PROVISIONS"
    TARGETS_NS = "TARGETS_NS"
    EXPOSES_PORT = "EXPOSES_PORT"
    TRIGGERS_ON = "TRIGGERS_ON"
    DEPENDS_ON = "DEPENDS_ON"
    OWNED_BY = "OWNED_BY"


EDGE_CRITICALITY: dict[EdgeType, float] = {
    EdgeType.PROVISIONS: 0.9,
    EdgeType.TARGETS_NS: 0.85,
    EdgeType.EXPOSES_PORT: 0.75,
    EdgeType.TRIGGERS_ON: 0.65,
    EdgeType.DEPENDS_ON: 0.8,
    EdgeType.OWNED_BY: 0.5,
}


@dataclass
class GraphDelta:
    """Deterministic description of changes between two infrastructure graphs."""

    added_nodes: list[dict[str, Any]] = field(default_factory=list)
    removed_nodes: list[dict[str, Any]] = field(default_factory=list)
    modified_nodes: list[dict[str, Any]] = field(default_factory=list)

    added_edges: list[dict[str, Any]] = field(default_factory=list)
    removed_edges: list[dict[str, Any]] = field(default_factory=list)
    modified_edges: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "added_nodes": self.added_nodes,
            "removed_nodes": self.removed_nodes,
            "modified_nodes": self.modified_nodes,
            "added_edges": self.added_edges,
            "removed_edges": self.removed_edges,
            "modified_edges": self.modified_edges,
        }

    @property
    def is_empty(self) -> bool:
        return not any((
            self.added_nodes,
            self.removed_nodes,
            self.modified_nodes,
            self.added_edges,
            self.removed_edges,
            self.modified_edges,
        ))


@dataclass
class CounterexampleWitness:
    """A concrete path or state that violates a verification property."""

    description: str = ""
    trace: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "description": self.description,
            "trace": self.trace,
            "details": self.details,
        }


@dataclass
class VerificationResult:
    """Result of evaluating infrastructure verification properties."""

    passed: bool
    summary: str = ""
    checks: dict[str, bool] = field(default_factory=dict)
    counterexamples: list[CounterexampleWitness] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    verification_ms: float = 0.0

    @property
    def sat(self) -> bool:
        """Expose the SMT result while retaining the legacy ``passed`` field."""
        return self.passed

    @property
    def violations(self) -> list[CounterexampleWitness]:
        """Expose counterexamples using the formal-verification API name."""
        return self.counterexamples

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "sat": self.sat,
            "summary": self.summary,
            "checks": self.checks,
            "counterexamples": [
                witness.to_dict() for witness in self.counterexamples
            ],
            "violations": [witness.to_dict() for witness in self.violations],
            "verification_ms": self.verification_ms,
            "details": self.details,
        }


@dataclass
class BlastRadiusReport:
    """Downstream nodes and edges affected by a set of infrastructure changes."""

    changed_nodes: list[str] = field(default_factory=list)
    affected_nodes: list[str] = field(default_factory=list)
    affected_edges: list[dict[str, Any]] = field(default_factory=list)
    risk_score: float = 0.0
    risk_tier: str = "LOW"
    total_impact: float = 0.0
    impacted_nodes: list[dict[str, Any]] = field(default_factory=list)
    impact_paths: list[dict[str, Any]] = field(default_factory=list)
    iterations: int = 0
    converged: bool = True
    blocked: bool = False
    summary: str = "No infrastructure changes detected."
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "changed_nodes": self.changed_nodes,
            "affected_nodes": self.affected_nodes,
            "affected_edges": self.affected_edges,
            "risk_score": self.risk_score,
            "risk_tier": self.risk_tier,
            "total_impact": self.total_impact,
            "impacted_nodes": self.impacted_nodes,
            "impact_paths": self.impact_paths,
            "iterations": self.iterations,
            "converged": self.converged,
            "blocked": self.blocked,
            "summary": self.summary,
            "details": self.details,
        }
