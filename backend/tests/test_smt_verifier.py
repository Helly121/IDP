"""
Tests for Issue #17: Z3 SMT Formal Policy & Cross-Layer Invariant Verifier (R1-R7)
and MUS Counterexample Extraction.
"""

from pathlib import Path
import time

import networkx as nx
import pytest
import z3

from app.verification import (
    EdgeType,
    GraphDelta,
    NodeType,
    SymbolicPolicyVerifier,
    UMIGBuilder,
    compute_graph_delta,
)
from app.verification.models import AttributeDiff


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _make_base_graph(
    *,
    namespace: str = "idp-student-demo",
    max_pods: int = 10,
    replicas: int = 1,
    container_ports: list[int] | None = None,
    target_ports: list[int] | None = None,
    privileged: bool = False,
    host_network: bool = False,
    cpu_limit: str | None = "500m",
    memory_limit: str | None = "512Mi",
    tier: str = "student",
) -> nx.MultiDiGraph:
    g = nx.MultiDiGraph()
    mod_id = "tf_module:environments/dev:student_demo"
    ns_id = f"k8s_namespace:{namespace}"
    wl_id = "k8s_workload:apps/deployment.yaml:student-app"
    svc_id = "k8s_service:apps/service.yaml:student-app-svc"

    g.add_node(
        mod_id,
        node_type=NodeType.TF_MODULE,
        name="student_demo",
        file="environments/dev/main.tf",
        directory="environments/dev",
        namespace_name=namespace,
        max_pods=max_pods,
        tier=tier,
        labels={"idp.academic/tier": tier},
    )
    g.add_node(
        ns_id,
        node_type=NodeType.K8S_NAMESPACE,
        name=namespace,
        max_pods=max_pods,
        tier=tier,
        labels={"idp.academic/tier": tier},
    )
    g.add_edge(mod_id, ns_id, key=EdgeType.PROVISIONS.value, edge_type=EdgeType.PROVISIONS, weight=0.9)

    limits: dict[str, dict[str, str]] = {}
    c_lims: dict[str, str] = {}
    if cpu_limit is not None:
        c_lims["cpu"] = cpu_limit
    if memory_limit is not None:
        c_lims["memory"] = memory_limit
    if c_lims:
        limits["app"] = c_lims

    c_ports = [8000] if container_ports is None else container_ports
    t_ports = [8000] if target_ports is None else target_ports

    g.add_node(
        wl_id,
        node_type=NodeType.K8S_WORKLOAD,
        name="student-app",
        kind="Deployment",
        file="apps/deployment.yaml",
        namespace=namespace,
        replicas=replicas,
        labels={"app": "student-app"},
        container_ports=c_ports,
        container_port_names=[],
        resource_limits=limits,
        security_context={"containers": {"app": {"privileged": privileged}}},
        host_network=host_network,
        has_containers=True,
        container_names=["app"],
    )
    g.add_edge(wl_id, ns_id, key=EdgeType.TARGETS_NS.value, edge_type=EdgeType.TARGETS_NS, weight=0.85)

    g.add_node(
        svc_id,
        node_type=NodeType.K8S_SERVICE,
        name="student-app-svc",
        kind="Service",
        file="apps/service.yaml",
        namespace=namespace,
        selector={"app": "student-app"},
        target_ports=t_ports,
    )
    g.add_edge(svc_id, ns_id, key=EdgeType.TARGETS_NS.value, edge_type=EdgeType.TARGETS_NS, weight=0.85)
    g.add_edge(
        svc_id,
        wl_id,
        key=f"{EdgeType.EXPOSES_PORT.value}:{wl_id}",
        edge_type=EdgeType.EXPOSES_PORT,
        weight=0.75,
        target_ports=t_ports,
    )
    return g


# ── R1: Cumulative Tenant Replica Quota ───────────────────────────

def test_r1_student_within_quota_sat():
    g_base = _make_base_graph(replicas=1)
    g_staged = _make_base_graph(replicas=3)
    delta = compute_graph_delta(g_base, g_staged)

    res = SymbolicPolicyVerifier.verify(
        g_staged, delta, {"role": "student", "existing_replicas": 0}
    )
    assert res.sat is True
    assert res.violations == []


def test_r1_student_exceeds_max_3_replicas_unsat():
    g_base = _make_base_graph(replicas=1)
    g_staged = _make_base_graph(replicas=5)
    delta = compute_graph_delta(g_base, g_staged)

    res = SymbolicPolicyVerifier.verify(
        g_staged, delta, {"role": "student", "existing_replicas": 0}
    )
    assert res.sat is False
    assert len(res.violations) >= 1
    assert any(v.rule_id and v.rule_id.startswith("R1_") for v in res.violations)
    assert any(v.expected_bound == 3 and v.actual_value == 5 for v in res.violations)


def test_r1_guide_replica_quota_sat_and_unsat():
    g_base = _make_base_graph(replicas=1, max_pods=20)
    g_ok = _make_base_graph(replicas=10, max_pods=20)
    res_ok = SymbolicPolicyVerifier.verify(
        g_ok, compute_graph_delta(g_base, g_ok), {"role": "guide", "existing_replicas": 0}
    )
    assert res_ok.sat is True

    g_bad = _make_base_graph(replicas=11, max_pods=20)
    res_bad = SymbolicPolicyVerifier.verify(
        g_bad, compute_graph_delta(g_base, g_bad), {"role": "guide", "existing_replicas": 0}
    )
    assert res_bad.sat is False
    assert any(v.rule_id and v.rule_id.startswith("R1_") for v in res_bad.violations)


def test_r1_cumulative_existing_replicas_enforced():
    g_base = _make_base_graph(replicas=1)
    g_staged = _make_base_graph(replicas=3)  # delta = +2
    delta = compute_graph_delta(g_base, g_staged)

    # 2 existing + 2 delta = 4 > 3 -> UNSAT
    res = SymbolicPolicyVerifier.verify(
        g_staged, delta, {"role": "student", "existing_replicas": 2, "user_id": "u-1"}
    )
    assert res.sat is False
    assert any(v.rule_id == "R1_CUMULATIVE_TENANT_REPLICA_QUOTA" for v in res.violations)


def test_r1_approved_quota_escalation_respected():
    g_base = _make_base_graph(replicas=1)
    g_staged = _make_base_graph(replicas=5)
    delta = compute_graph_delta(g_base, g_staged)

    res = SymbolicPolicyVerifier.verify(
        g_staged,
        delta,
        {"role": "student", "existing_replicas": 0, "approved_replicas": 5},
    )
    assert res.sat is True
    assert res.violations == []


# ── R2: Namespace Pod Ceiling ─────────────────────────────────────

def test_r2_namespace_pod_ceiling_sat_and_unsat():
    g_ok = _make_base_graph(max_pods=10, replicas=8)
    assert SymbolicPolicyVerifier.verify(g_ok, None, {"role": "guide"}).sat is True

    g_bad = _make_base_graph(max_pods=5, replicas=8)
    res = SymbolicPolicyVerifier.verify(g_bad, None, {"role": "guide"})
    assert res.sat is False
    assert any(v.rule_id and v.rule_id.startswith("R2_NAMESPACE_POD_CEILING") for v in res.violations)


def test_r2_missing_terraform_namespace_config_detected():
    g = nx.MultiDiGraph()
    g.add_node(
        "k8s_workload:app.yaml:app",
        node_type=NodeType.K8S_WORKLOAD,
        name="app",
        file="app.yaml",
        namespace="unmanaged-ns",
        replicas=1,
        container_ports=[8000],
        resource_limits={"app": {"cpu": "100m", "memory": "128Mi"}},
        security_context={},
        host_network=False,
        has_containers=True,
        container_names=["app"],
    )
    res = SymbolicPolicyVerifier.verify(g, None, {"role": "guide"})
    assert res.sat is False
    assert any(
        v.rule_id and (v.rule_id.startswith("R2_MISSING_NAMESPACE_CONFIG") or v.rule_id.startswith("R3_NAMESPACE_EXISTENCE"))
        for v in res.violations
    )


# ── R3: Namespace Existence & CI Target ───────────────────────────

def test_r3_valid_terraform_and_system_namespaces_sat():
    g_tf = _make_base_graph(namespace="idp-student-demo", replicas=2)
    assert SymbolicPolicyVerifier.verify(g_tf, None, {"role": "student"}).sat is True

    g_sys = nx.MultiDiGraph()
    g_sys.add_node(
        "k8s_workload:sys.yaml:monitor",
        node_type=NodeType.K8S_WORKLOAD,
        name="monitor",
        file="sys.yaml",
        namespace="default",
        replicas=1,
        container_ports=[8080],
        resource_limits={"monitor": {"cpu": "100m", "memory": "128Mi"}},
        security_context={},
        host_network=False,
        has_containers=True,
        container_names=["monitor"],
    )
    assert SymbolicPolicyVerifier.verify(g_sys, None, {"role": "student"}).sat is True


def test_r3_nonexistent_k8s_namespace_and_invalid_ci_target_unsat():
    g = nx.MultiDiGraph()
    g.add_node(
        "k8s_workload:bad.yaml:app",
        node_type=NodeType.K8S_WORKLOAD,
        name="app",
        file="bad.yaml",
        namespace="ghost-namespace",
        replicas=1,
        container_ports=[8000],
        resource_limits={"app": {"cpu": "100m", "memory": "128Mi"}},
        security_context={},
        host_network=False,
        has_containers=True,
        container_names=["app"],
    )
    res = SymbolicPolicyVerifier.verify(g, None, {"role": "admin"})
    assert res.sat is False
    assert any(
        v.rule_id and (v.rule_id.startswith("R3_NAMESPACE_EXISTENCE") or v.rule_id.startswith("R2_MISSING_NAMESPACE_CONFIG"))
        for v in res.violations
    )

    # Invalid CI target environment/namespace
    g_ci = _make_base_graph(replicas=1)
    g_ci.add_node(
        "ci_job:deploy.yml:deploy",
        node_type=NodeType.CI_JOB,
        name="deploy",
        file="deploy.yml",
        environment="nonexistent-env",
        target_namespace="ghost-ns",
    )
    res_ci = SymbolicPolicyVerifier.verify(g_ci, None, {"role": "admin"})
    assert res_ci.sat is False
    assert any(v.rule_id and v.rule_id.startswith("R3_INVALID_CI_TARGET") for v in res_ci.violations)


# ── R4: Port Parity ───────────────────────────────────────────────

def test_r4_port_parity_match_and_mismatch():
    g_ok = _make_base_graph(container_ports=[8000], target_ports=[8000])
    assert SymbolicPolicyVerifier.verify(g_ok, None, {"role": "student"}).sat is True

    g_mismatch = _make_base_graph(container_ports=[8000], target_ports=[9000])
    res_mismatch = SymbolicPolicyVerifier.verify(g_mismatch, None, {"role": "student"})
    assert res_mismatch.sat is False
    assert any(v.rule_id and v.rule_id.startswith("R4_PORT_PARITY") for v in res_mismatch.violations)

    g_missing = _make_base_graph(container_ports=[], target_ports=[8000])
    res_missing = SymbolicPolicyVerifier.verify(g_missing, None, {"role": "student"})
    assert res_missing.sat is False
    assert any(v.rule_id and v.rule_id.startswith("R4_PORT_PARITY") for v in res_missing.violations)


# ── R5: CI/CD Integrity ───────────────────────────────────────────

def test_r5_cicd_working_dir_and_invalid_staged_paths():
    g_ok = _make_base_graph(replicas=1)
    g_ok.add_node(
        "ci_job:tf.yml:validate",
        node_type=NodeType.CI_JOB,
        name="validate",
        file="tf.yml",
        working_directory="iac/environments/dev",
        working_directories=["iac/environments/dev"],
    )
    assert SymbolicPolicyVerifier.verify(g_ok, None, {"role": "student"}).sat is True

    g_bad_wd = _make_base_graph(replicas=1)
    g_bad_wd.add_node(
        "ci_job:tf.yml:validate",
        node_type=NodeType.CI_JOB,
        name="validate",
        file="tf.yml",
        working_directory="iac/environments/does-not-exist",
        working_directories=["iac/environments/does-not-exist"],
    )
    res_bad = SymbolicPolicyVerifier.verify(g_bad_wd, None, {"role": "student"})
    assert res_bad.sat is False
    assert any(v.rule_id and v.rule_id.startswith("R5_CICD_INTEGRITY") for v in res_bad.violations)

    g_traversal = _make_base_graph(replicas=1)
    g_traversal.add_node(
        "ci_workflow:bad.yml",
        node_type=NodeType.CI_WORKFLOW,
        name="bad",
        file="bad.yml",
        push_paths=["../../etc/passwd"],
    )
    res_trav = SymbolicPolicyVerifier.verify(g_traversal, None, {"role": "student"})
    assert res_trav.sat is False
    assert any(v.rule_id and v.rule_id.startswith("R5_INVALID_STAGED_PATH") for v in res_trav.violations)


# ── R6: RBAC Platform Isolation ───────────────────────────────────

def test_r6_rbac_student_cannot_modify_or_delete_idp_platform():
    g_base = _make_base_graph(namespace="idp-platform", tier="platform", replicas=1)
    # Non-platform change by student -> SAT
    g_student = _make_base_graph(namespace="idp-student-demo", tier="student", replicas=2)
    assert SymbolicPolicyVerifier.verify(
        g_student,
        compute_graph_delta(_make_base_graph(replicas=1), g_student),
        {"role": "student"},
    ).sat is True

    # Student modifying idp_platform -> UNSAT
    g_mod_plat = _make_base_graph(namespace="idp-platform", tier="platform", max_pods=50, replicas=1)
    mod_delta = GraphDelta(
        modified_nodes={
            "tf_module:environments/dev:idp_platform": [
                AttributeDiff(attribute="max_pods", before=20, after=50)
            ]
        }
    )
    g_mod_plat.add_node(
        "tf_module:environments/dev:idp_platform",
        node_type=NodeType.TF_MODULE,
        name="idp_platform",
        file="environments/dev/main.tf",
        namespace_name="idp-platform",
        tier="platform",
        max_pods=50,
    )
    res_mod = SymbolicPolicyVerifier.verify(g_mod_plat, mod_delta, {"role": "student"})
    assert res_mod.sat is False
    assert any(v.rule_id and v.rule_id.startswith("R6_RBAC_ISOLATION") for v in res_mod.violations)

    # Student deleting platform-tier resource -> UNSAT
    del_delta = GraphDelta(
        removed_nodes={
            "tf_module:environments/dev:idp_platform": {
                "node_type": NodeType.TF_MODULE,
                "name": "idp_platform",
                "file": "environments/dev/main.tf",
                "tier": "platform",
            }
        }
    )
    res_del = SymbolicPolicyVerifier.verify(g_base, del_delta, {"role": "student"})
    assert res_del.sat is False
    assert any(v.rule_id and v.rule_id.startswith("R6_RBAC_ISOLATION") for v in res_del.violations)

    # Guide/Admin modifying idp_platform -> SAT
    res_admin = SymbolicPolicyVerifier.verify(g_mod_plat, mod_delta, {"role": "admin"})
    assert res_admin.sat is True


# ── R7: Container Security ────────────────────────────────────────

def test_r7_container_security_invariants():
    # Clean workload -> SAT
    g_ok = _make_base_graph(privileged=False, host_network=False, cpu_limit="500m", memory_limit="512Mi")
    assert SymbolicPolicyVerifier.verify(g_ok, None, {"role": "student"}).sat is True

    # Privileged -> UNSAT
    g_priv = _make_base_graph(privileged=True)
    res_priv = SymbolicPolicyVerifier.verify(g_priv, None, {"role": "student"})
    assert res_priv.sat is False
    assert any("PRIVILEGED" in (v.rule_id or "") for v in res_priv.violations)

    # hostNetwork=True -> UNSAT
    g_hn = _make_base_graph(host_network=True)
    res_hn = SymbolicPolicyVerifier.verify(g_hn, None, {"role": "student"})
    assert res_hn.sat is False
    assert any("HOST_NETWORK" in (v.rule_id or "") for v in res_hn.violations)

    # Missing CPU limit -> UNSAT
    g_no_cpu = _make_base_graph(cpu_limit=None)
    res_cpu = SymbolicPolicyVerifier.verify(g_no_cpu, None, {"role": "student"})
    assert res_cpu.sat is False
    assert any("CPU_LIMIT" in (v.rule_id or "") for v in res_cpu.violations)

    # Missing memory limit -> UNSAT
    g_no_mem = _make_base_graph(memory_limit=None)
    res_mem = SymbolicPolicyVerifier.verify(g_no_mem, None, {"role": "student"})
    assert res_mem.sat is False
    assert any("MEMORY_LIMIT" in (v.rule_id or "") for v in res_mem.violations)


# ── Counterexamples, MUS Minimization & Performance ───────────────

def test_counterexample_metadata_and_mus_minimization():
    # Direct MUS minimization test: 3 constraints where R_A & R_B conflict and R_C is redundant
    x, y = z3.Ints("x y")
    bg = []
    tracked = {
        "R_A": x >= 10,
        "R_B": x <= 3,
        "R_C": y == 1,
    }
    mus = SymbolicPolicyVerifier.minimize_unsat_core(bg, tracked, ["R_A", "R_B", "R_C"])
    assert set(mus) == {"R_A", "R_B"}

    # Witness fields check
    g_bad = _make_base_graph(container_ports=[8000], target_ports=[9000])
    res = SymbolicPolicyVerifier.verify(g_bad, None, {"role": "student"})
    assert res.sat is False
    w = res.violations[0]
    assert w.rule_id is not None
    assert w.file == "apps/service.yaml"
    assert w.node_id == "k8s_service:apps/service.yaml:student-app-svc"
    assert w.expected_bound == [8000]
    assert w.actual_value == 9000
    assert w.remediation_hint


def test_real_repo_verification_sat_and_under_50ms():
    root = _repo_root()
    g_repo = UMIGBuilder.build(
        iac_root=root / "iac",
        workflows_root=root / ".github" / "workflows",
        k8s_root=root / "k8s",
    )
    t0 = time.perf_counter()
    res = SymbolicPolicyVerifier.verify(
        g_repo,
        compute_graph_delta(g_repo, g_repo),
        {"role": "student", "existing_replicas": 0},
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000

    assert res.sat is True
    assert res.violations == []
    assert res.verification_ms < 50
    assert elapsed_ms < 50
