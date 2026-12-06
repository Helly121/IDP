"""
Tests for Issue #18: Differential Causal Blast-Radius & Impact Diffusion Scorer.
"""

from pathlib import Path
import time
import uuid

import networkx as nx
import pytest
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.core.database import Base
from app.models.pending_action import PendingAction
from app.models.user import User, UserRole
from app.services import approval_service
from app.verification import (
    EdgeType,
    GraphDelta,
    NodeType,
    UMIGBuilder,
    build_union_graph,
    classify_risk_tier,
    compute_blast_radius,
    compute_graph_delta,
)
from app.verification.models import AttributeDiff


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


# ── A. Seed Impact Tests ──────────────────────────────────────────

def test_seed_operation_ordering_delete_gt_modify_gt_add():
    g_base = nx.MultiDiGraph()
    g_base.add_node("n1", node_type=NodeType.K8S_WORKLOAD, tier="student", replicas=1)

    g_del = nx.MultiDiGraph()
    g_mod = nx.MultiDiGraph()
    g_mod.add_node("n1", node_type=NodeType.K8S_WORKLOAD, tier="student", replicas=2)
    g_add = nx.MultiDiGraph()
    g_add.add_node("n1", node_type=NodeType.K8S_WORKLOAD, tier="student", replicas=1)
    g_add.add_node("n2", node_type=NodeType.K8S_WORKLOAD, tier="student", replicas=1)

    r_del = compute_blast_radius(g_base, g_del, compute_graph_delta(g_base, g_del))
    r_mod = compute_blast_radius(g_base, g_mod, compute_graph_delta(g_base, g_mod))
    r_add = compute_blast_radius(g_base, g_add, compute_graph_delta(g_base, g_add))

    assert r_del.breakdown[0]["seed_impact"] > r_mod.breakdown[0]["seed_impact"]
    assert r_mod.breakdown[0]["seed_impact"] > r_add.breakdown[0]["seed_impact"]
    assert r_del.risk_score > r_mod.risk_score > r_add.risk_score


def test_seed_tier_ordering_platform_gt_shared_gt_student():
    def _single_modify_score(nid: str, tier: str) -> float:
        g1 = nx.MultiDiGraph()
        g1.add_node(nid, node_type=NodeType.TF_MODULE, tier=tier, max_pods=10)
        g2 = nx.MultiDiGraph()
        g2.add_node(nid, node_type=NodeType.TF_MODULE, tier=tier, max_pods=20)
        rep = compute_blast_radius(g1, g2, compute_graph_delta(g1, g2))
        return rep.breakdown[0]["seed_impact"]

    plat = _single_modify_score("tf_module:idp_platform", "platform")
    shared = _single_modify_score("tf_module:shared_net", "shared")
    student = _single_modify_score("tf_module:student_demo", "student")
    assert plat > shared > student


def test_attribute_sensitivity_security_and_capacity():
    g1 = nx.MultiDiGraph()
    g1.add_node(
        "wl",
        node_type=NodeType.K8S_WORKLOAD,
        tier="student",
        description="a",
        replicas=1,
        privileged=False,
    )

    g_plain = g1.copy()
    g_plain.nodes["wl"]["description"] = "b"
    g_cap = g1.copy()
    g_cap.nodes["wl"]["replicas"] = 3
    g_sec = g1.copy()
    g_sec.nodes["wl"]["privileged"] = True
    g_multi = g1.copy()
    g_multi.nodes["wl"]["replicas"] = 3
    g_multi.nodes["wl"]["privileged"] = True

    r_plain = compute_blast_radius(g1, g_plain, compute_graph_delta(g1, g_plain))
    r_cap = compute_blast_radius(g1, g_cap, compute_graph_delta(g1, g_cap))
    r_sec = compute_blast_radius(g1, g_sec, compute_graph_delta(g1, g_sec))
    r_multi = compute_blast_radius(g1, g_multi, compute_graph_delta(g1, g_multi))

    assert r_cap.risk_score > r_plain.risk_score
    assert r_sec.risk_score > r_cap.risk_score
    assert r_multi.risk_score > r_sec.risk_score


# ── B. Union Graph Tests ──────────────────────────────────────────

def test_union_graph_preserves_added_modified_deleted_and_deduplicates_edges():
    g_base = nx.MultiDiGraph()
    g_base.add_node("shared", node_type=NodeType.TF_MODULE, max_pods=10)
    g_base.add_node("deleted_mod", node_type=NodeType.TF_MODULE)
    g_base.add_node("ns", node_type=NodeType.K8S_NAMESPACE)
    g_base.add_edge("shared", "ns", key="provisions", edge_type=EdgeType.PROVISIONS, weight=0.9)
    g_base.add_edge("deleted_mod", "ns", key="provisions", edge_type=EdgeType.PROVISIONS, weight=0.9)

    g_staged = nx.MultiDiGraph()
    g_staged.add_node("shared", node_type=NodeType.TF_MODULE, max_pods=20)
    g_staged.add_node("added_wl", node_type=NodeType.K8S_WORKLOAD)
    g_staged.add_node("ns", node_type=NodeType.K8S_NAMESPACE)
    g_staged.add_edge("shared", "ns", key="provisions", edge_type=EdgeType.PROVISIONS, weight=0.9)
    g_staged.add_edge("added_wl", "ns", key="targets_ns", edge_type=EdgeType.TARGETS_NS, weight=0.85)

    union = build_union_graph(g_base, g_staged)

    assert union.has_node("added_wl")
    assert union.has_node("deleted_mod")
    assert union.nodes["shared"]["max_pods"] == 20
    assert union.nodes["deleted_mod"]["graph_origin"] == "base"
    assert union.has_edge("deleted_mod", "ns", key="provisions")
    # Duplicate (shared, ns, provisions) collapsed into 1 edge
    assert union.number_of_edges("shared", "ns") == 1
    assert union.get_edge_data("shared", "ns", key="provisions")["weight"] == 0.9


# ── C. Diffusion & Convergence Tests ──────────────────────────────

def test_forward_propagation_edge_criticality_and_out_degree_normalization():
    # Higher edge criticality increases propagated impact
    def _prop_impact(weight: float) -> float:
        g1 = nx.MultiDiGraph()
        g1.add_node("a", node_type=NodeType.TF_MODULE, tier="student", max_pods=10)
        g1.add_node("b", node_type=NodeType.K8S_NAMESPACE)
        g1.add_edge("a", "b", key="e", edge_type=EdgeType.PROVISIONS, weight=weight)
        g2 = g1.copy()
        g2.nodes["a"]["max_pods"] = 20
        rep = compute_blast_radius(g1, g2, compute_graph_delta(g1, g2))
        return next(n["impact"] for n in rep.impacted_nodes if n["node_id"] == "b")

    assert _prop_impact(0.9) > _prop_impact(0.4)

    # Out-degree normalization: splitting across 2 children halves b's share vs 1 child
    g1_single = nx.MultiDiGraph()
    g1_single.add_node("a", node_type=NodeType.TF_MODULE, max_pods=10)
    g1_single.add_node("b", node_type=NodeType.K8S_NAMESPACE)
    g1_single.add_edge("a", "b", key="e1", edge_type=EdgeType.PROVISIONS, weight=0.9)
    g2_single = g1_single.copy()
    g2_single.nodes["a"]["max_pods"] = 20
    rep_single = compute_blast_radius(g1_single, g2_single, compute_graph_delta(g1_single, g2_single))
    b_single = next(n["impact"] for n in rep_single.impacted_nodes if n["node_id"] == "b")

    g1_split = g1_single.copy()
    g1_split.add_node("c", node_type=NodeType.K8S_NAMESPACE)
    g1_split.add_edge("a", "c", key="e2", edge_type=EdgeType.PROVISIONS, weight=0.9)
    g2_split = g1_split.copy()
    g2_split.nodes["a"]["max_pods"] = 20
    rep_split = compute_blast_radius(g1_split, g2_split, compute_graph_delta(g1_split, g2_split))
    b_split = next(n["impact"] for n in rep_split.impacted_nodes if n["node_id"] == "b")

    assert b_split == pytest.approx(b_single / 2.0, rel=1e-3)


def test_cyclic_graph_convergence_tolerance_and_max_iterations():
    g1 = nx.MultiDiGraph()
    for n in ("a", "b", "c"):
        g1.add_node(n, node_type=NodeType.CI_JOB, tier="shared", val=1)
    g1.add_edge("a", "b", key="d1", edge_type=EdgeType.DEPENDS_ON, weight=0.8)
    g1.add_edge("b", "c", key="d2", edge_type=EdgeType.DEPENDS_ON, weight=0.8)
    g1.add_edge("c", "a", key="d3", edge_type=EdgeType.DEPENDS_ON, weight=0.8)

    g2 = g1.copy()
    g2.nodes["a"]["val"] = 2
    delta = compute_graph_delta(g1, g2)

    rep = compute_blast_radius(g1, g2, delta, gamma=0.65, max_iterations=50, tolerance=1e-6)
    assert rep.converged is True
    assert 1 <= rep.iterations <= 50

    # Respect max_iterations when capped very low
    rep_capped = compute_blast_radius(g1, g2, delta, gamma=0.65, max_iterations=2, tolerance=1e-12)
    assert rep_capped.iterations == 2
    assert rep_capped.converged is False


def test_reverse_propagation_attenuation_shared_module_and_namespace():
    # Deleting shared TF module / resource triggers reverse propagation via PROVISIONS & DEPENDS_ON
    g_base = nx.MultiDiGraph()
    g_base.add_node("mod_a", node_type=NodeType.TF_MODULE, tier="shared")
    g_base.add_node("mod_b", node_type=NodeType.TF_MODULE, tier="shared")
    g_base.add_node("shared_res", node_type=NodeType.TF_RESOURCE, tier="shared")
    g_base.add_node("shared_ns", node_type=NodeType.K8S_NAMESPACE, tier="shared")
    g_base.add_node("wl_1", node_type=NodeType.K8S_WORKLOAD, tier="student")
    g_base.add_node("wl_2", node_type=NodeType.K8S_WORKLOAD, tier="student")
    g_base.add_edge("mod_a", "shared_res", key="p1", edge_type=EdgeType.PROVISIONS, weight=0.9)
    g_base.add_edge("mod_b", "shared_res", key="d1", edge_type=EdgeType.DEPENDS_ON, weight=0.8)
    g_base.add_edge("wl_1", "shared_ns", key="t1", edge_type=EdgeType.TARGETS_NS, weight=0.85)
    g_base.add_edge("wl_2", "shared_ns", key="t2", edge_type=EdgeType.TARGETS_NS, weight=0.85)

    # Delete shared_res -> mod_a and mod_b impacted via reverse propagation
    g_staged_res = g_base.copy()
    g_staged_res.remove_node("shared_res")
    rep_res = compute_blast_radius(g_base, g_staged_res, compute_graph_delta(g_base, g_staged_res), gamma=0.65)
    assert "mod_a" in rep_res.affected_nodes
    assert "mod_b" in rep_res.affected_nodes
    assert any(t["direction"] == "reverse" for t in rep_res.impact_paths)

    # Verify 0.5 * gamma attenuation on single reverse edge vs forward edge
    g_fwd = nx.MultiDiGraph()
    g_fwd.add_node("src", node_type=NodeType.TF_MODULE, val=1)
    g_fwd.add_node("dst", node_type=NodeType.TF_RESOURCE)
    g_fwd.add_edge("src", "dst", key="p", edge_type=EdgeType.PROVISIONS, weight=0.9)
    g_fwd2 = g_fwd.copy()
    g_fwd2.nodes["src"]["val"] = 2
    rep_fwd = compute_blast_radius(g_fwd, g_fwd2, compute_graph_delta(g_fwd, g_fwd2), gamma=0.65)
    dst_imp = next(n["impact"] for n in rep_fwd.impacted_nodes if n["node_id"] == "dst")
    src_imp = next(n["impact"] for n in rep_fwd.impacted_nodes if n["node_id"] == "src")

    g_rev = nx.MultiDiGraph()
    g_rev.add_node("caller", node_type=NodeType.TF_MODULE)
    g_rev.add_node("target", node_type=NodeType.TF_RESOURCE, val=1)
    g_rev.add_edge("caller", "target", key="p", edge_type=EdgeType.PROVISIONS, weight=0.9)
    g_rev2 = g_rev.copy()
    g_rev2.nodes["target"]["val"] = 2
    rep_rev = compute_blast_radius(g_rev, g_rev2, compute_graph_delta(g_rev, g_rev2), gamma=0.65)
    caller_imp = next(n["impact"] for n in rep_rev.impacted_nodes if n["node_id"] == "caller")
    target_imp = next(n["impact"] for n in rep_rev.impacted_nodes if n["node_id"] == "target")

    # Reverse attenuation is 0.5x forward attenuation (= 0.5 * gamma * weight = 0.2925)
    assert (caller_imp / target_imp) == pytest.approx(0.5 * (dst_imp / src_imp), rel=1e-3)
    assert (caller_imp / target_imp) == pytest.approx(0.5 * 0.65 * 0.9, rel=1e-3)

    # Reverse propagation on shared namespace
    g_staged_ns = g_base.copy()
    g_staged_ns.remove_node("shared_ns")
    rep_ns = compute_blast_radius(g_base, g_staged_ns, compute_graph_delta(g_base, g_staged_ns))
    assert "wl_1" in rep_ns.affected_nodes
    assert "wl_2" in rep_ns.affected_nodes


# ── D. Risk Scoring & Monotonicity Tests ──────────────────────────

def test_empty_delta_and_score_bounds_and_monotonicity():
    g = nx.MultiDiGraph()
    g.add_node("a", node_type=NodeType.K8S_WORKLOAD, tier="student", replicas=1)

    rep_empty = compute_blast_radius(g, g, GraphDelta())
    assert rep_empty.risk_score == 0.0
    assert rep_empty.risk_tier == "LOW"
    assert rep_empty.total_impact == 0.0

    with pytest.raises(ValueError):
        compute_blast_radius(g, g, GraphDelta(), gamma=1.0)
    with pytest.raises(ValueError):
        compute_blast_radius(g, g, GraphDelta(), gamma=0.0)

    # Monotonicity: adding a dependency does not decrease cumulative risk
    g1 = nx.MultiDiGraph()
    g1.add_node("a", node_type=NodeType.TF_MODULE, max_pods=10)
    g1.add_node("b", node_type=NodeType.K8S_NAMESPACE)
    g1.add_edge("a", "b", key="p1", edge_type=EdgeType.PROVISIONS, weight=0.9)
    g1_mod = g1.copy()
    g1_mod.nodes["a"]["max_pods"] = 20
    r1 = compute_blast_radius(g1, g1_mod, compute_graph_delta(g1, g1_mod))

    g2 = g1.copy()
    g2.add_node("c", node_type=NodeType.K8S_NAMESPACE)
    g2.add_edge("a", "c", key="p2", edge_type=EdgeType.PROVISIONS, weight=0.5)
    g2_mod = g2.copy()
    g2_mod.nodes["a"]["max_pods"] = 20
    r2 = compute_blast_radius(g2, g2_mod, compute_graph_delta(g2, g2_mod))

    assert 0.0 <= r1.risk_score <= 100.0
    assert 0.0 <= r2.risk_score <= 100.0
    assert r2.total_impact >= r1.total_impact
    assert r2.risk_score >= r1.risk_score


def test_modify_idp_platform_vs_add_isolated_student_resource():
    root = _repo_root()
    g_base = UMIGBuilder.build(
        iac_root=root / "iac",
        workflows_root=root / ".github" / "workflows",
        k8s_root=root / "k8s",
    )

    # 1. Add an isolated student workload
    g_student = g_base.copy()
    g_student.add_node(
        "k8s_workload:student/app.yaml:demo-api",
        node_type=NodeType.K8S_WORKLOAD,
        name="demo-api",
        tier="student",
        replicas=1,
    )
    rep_student = compute_blast_radius(g_base, g_student, compute_graph_delta(g_base, g_student))

    # 2. Modify idp_platform in real repo graph
    g_platform = g_base.copy()
    plat_id = "tf_module:environments/dev:idp_platform"
    g_platform.nodes[plat_id]["max_pods"] = 50
    g_platform.nodes[plat_id]["cpu_limit"] = "16"
    rep_platform = compute_blast_radius(g_base, g_platform, compute_graph_delta(g_base, g_platform))

    assert rep_student.risk_tier in ("LOW", "MEDIUM")
    assert rep_platform.risk_tier in ("HIGH", "CRITICAL")
    assert rep_platform.risk_score > rep_student.risk_score


# ── E. Risk Tier Boundary Tests ───────────────────────────────────

@pytest.mark.parametrize(
    "score,expected_tier",
    [
        (24.99, "LOW"),
        (25.00, "MEDIUM"),
        (54.99, "MEDIUM"),
        (55.00, "HIGH"),
        (79.99, "HIGH"),
        (80.00, "CRITICAL"),
    ],
)
def test_risk_tier_boundaries(score: float, expected_tier: str):
    assert classify_risk_tier(score) == expected_tier


# ── F. Impact Trace Tests ─────────────────────────────────────────

def test_top_5_traces_deterministic_and_cycle_safe():
    g1 = nx.MultiDiGraph()
    g1.add_node("seed", node_type=NodeType.TF_MODULE, tier="platform", max_pods=10)
    for i in range(7):
        nid = f"dep_{i}"
        g1.add_node(nid, node_type=NodeType.TF_RESOURCE)
        g1.add_edge("seed", nid, key=f"e{i}", edge_type=EdgeType.PROVISIONS, weight=0.9)
    # Add cycle back to seed
    g1.add_edge("dep_0", "seed", key="cyc", edge_type=EdgeType.DEPENDS_ON, weight=0.8)

    g2 = g1.copy()
    g2.nodes["seed"]["max_pods"] = 30
    delta = compute_graph_delta(g1, g2)

    rep1 = compute_blast_radius(g1, g2, delta)
    rep2 = compute_blast_radius(g1, g2, delta)

    assert len(rep1.impact_paths) == 5
    assert rep1.impact_paths == rep2.impact_paths

    t0 = rep1.impact_paths[0]
    assert "source_node" in t0
    assert "impacted_node" in t0
    assert "edge_type" in t0
    assert "weight" in t0
    assert t0["direction"] in ("forward", "reverse")
    assert "->" in t0["trace"]


# ── G. Performance & Approval Persistence Integration ─────────────

def test_real_repo_blast_radius_under_20ms():
    root = _repo_root()
    g_base = UMIGBuilder.build(
        iac_root=root / "iac",
        workflows_root=root / ".github" / "workflows",
        k8s_root=root / "k8s",
    )
    g_staged = g_base.copy()
    g_staged.nodes["tf_module:environments/dev:student_demo"]["max_pods"] = 20
    delta = compute_graph_delta(g_base, g_staged)

    t0 = time.perf_counter()
    rep = compute_blast_radius(g_base, g_staged, delta)
    elapsed_ms = (time.perf_counter() - t0) * 1000

    assert elapsed_ms < 20.0
    assert rep.converged is True


@pytest.mark.asyncio
async def test_blast_radius_persists_with_pending_action():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with factory() as db:
        user = User(email="br@univ.edu", role=UserRole.STUDENT, hashed_password="h")
        db.add(user)
        await db.flush()

        g1 = nx.MultiDiGraph()
        g1.add_node("wl", node_type=NodeType.K8S_WORKLOAD, tier="student", replicas=1)
        g2 = g1.copy()
        g2.nodes["wl"]["replicas"] = 3
        report = compute_blast_radius(g1, g2, compute_graph_delta(g1, g2))

        action = await approval_service.create_pending_action(
            db=db,
            session_id=uuid.uuid4(),
            user_id=user.id,
            tool_name="k8s_apply_manifest",
            tool_params={"replicas": 3},
            risk_score=report.risk_score,
            verification_report={
                "sat": True,
                "risk_tier": report.risk_tier,
                "summary": report.summary,
                "impact_paths": report.impact_paths,
                "violations": [],
                "verification_ms": 1,
            },
        )
        await db.commit()

        fetched = await db.get(PendingAction, action.id)
        assert fetched is not None
        assert fetched.risk_score == report.risk_score
        assert fetched.verification_report["risk_tier"] == report.risk_tier

    await engine.dispose()
