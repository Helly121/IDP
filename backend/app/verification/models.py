"""
Shared data models and enums for the Keystone IDP formal verification,
Unified Multi-plane Infrastructure Graph (UMIG), and blast-radius engine.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class NodeType(str, Enum):
    """Typed vertices in the Unified Multi-plane Infrastructure Graph (UMIG)."""

    TF_MODULE = "tf_module"
    TF_RESOURCE = "tf_resource"
    TF_VAR = "tf_var"
    K8S_NAMESPACE = "k8s_namespace"
    K8S_WORKLOAD = "k8s_workload"
    K8S_SERVICE = "k8s_service"
    K8S_TEMPLATE = "k8s_template"
    CI_WORKFLOW = "ci_workflow"
    CI_JOB = "ci_job"
    CI_SECRET = "ci_secret"
    DB_TENANT = "db_tenant"


class EdgeType(str, Enum):
    """Typed, weighted directed edges in the UMIG."""

    PROVISIONS = "provisions"
    TARGETS_NS = "targets_ns"
    EXPOSES_PORT = "exposes_port"
    TRIGGERS_ON = "triggers_on"
    DEPENDS_ON = "depends_on"
    OWNED_BY = "owned_by"

    @property
    def weight(self) -> float:
        """Return the criticality weight ω ∈ (0, 1] for this edge type."""
        return EDGE_WEIGHTS[self]


EDGE_WEIGHTS: dict[EdgeType, float] = {
    EdgeType.PROVISIONS: 0.9,
    EdgeType.TARGETS_NS: 0.85,
    EdgeType.EXPOSES_PORT: 0.75,
    EdgeType.TRIGGERS_ON: 0.65,
    EdgeType.DEPENDS_ON: 0.8,
    EdgeType.OWNED_BY: 0.5,
}


class AttributeDiff(BaseModel):
    """Exact attribute-level before/after difference for a modified node or edge."""

    attribute: str
    before: Any = None
    after: Any = None


class GraphDelta(BaseModel):
    """Structural diff ΔG = G_staged ⊖ G_base across nodes and edges."""

    added_nodes: dict[str, dict[str, Any]] = Field(default_factory=dict)
    removed_nodes: dict[str, dict[str, Any]] = Field(default_factory=dict)
    modified_nodes: dict[str, list[AttributeDiff]] = Field(default_factory=dict)
    added_edges: list[dict[str, Any]] = Field(default_factory=list)
    removed_edges: list[dict[str, Any]] = Field(default_factory=list)
    modified_edges: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def added(self) -> dict[str, Any]:
        return {"nodes": self.added_nodes, "edges": self.added_edges}

    @property
    def removed(self) -> dict[str, Any]:
        return {"nodes": self.removed_nodes, "edges": self.removed_edges}

    @property
    def modified(self) -> dict[str, Any]:
        return {"nodes": self.modified_nodes, "edges": self.modified_edges}

    @property
    def is_empty(self) -> bool:
        return not (
            self.added_nodes
            or self.removed_nodes
            or self.modified_nodes
            or self.added_edges
            or self.removed_edges
            or self.modified_edges
        )


class CounterexampleWitness(BaseModel):
    """Concrete counterexample witness emitted when a formal invariant fails."""

    property_name: str
    rule_id: str | None = None
    message: str
    node_id: str | None = None
    file: str | None = None
    expected_bound: Any = None
    actual_value: Any = None
    violating_values: dict[str, Any] = Field(default_factory=dict)
    remediation_hint: str | None = None


class BlastRadiusReport(BaseModel):
    """Blast-radius impact analysis summary for a proposed infrastructure change."""

    risk_score: float = 0.0
    risk_tier: str = "LOW"
    total_impact: float = 0.0
    impacted_nodes: list[dict[str, Any]] = Field(default_factory=list)
    affected_nodes: list[str] = Field(default_factory=list)
    impact_paths: list[Any] = Field(default_factory=list)
    iterations: int = 0
    converged: bool = True
    blocked: bool = False
    summary: str = "No infrastructure changes detected."
    breakdown: list[dict[str, Any]] = Field(default_factory=list)


class VerificationResult(BaseModel):
    """Unified formal verification & blast-radius report persisted on PendingAction."""

    sat: bool = True
    risk_tier: str = "LOW"
    summary: str = "Verification successful"
    impact_paths: list[Any] = Field(default_factory=list)
    violations: list[CounterexampleWitness] = Field(default_factory=list)
    verification_ms: int = 0
    blast_radius: BlastRadiusReport | None = None
    delta: GraphDelta | None = None
