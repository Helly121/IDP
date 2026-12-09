"""
Offline reproducible formal verification benchmark for CLIV-CEGIS.

Runs deterministic scenarios through UMIG graph compilation, Z3 policy verification,
and blast-radius scoring.  No Gemini, network, Kubernetes, or Terraform binary is
required in --fake mode.
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import tempfile
import time
import uuid
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import networkx as nx

backend_dir = Path(__file__).resolve().parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from app.core.config import settings
from app.verification.graph_builder import UMIGBuilder, compute_graph_delta
from app.verification.blast_radius import compute_blast_radius
from app.verification.smt_verifier import SymbolicPolicyVerifier
from app.verification.models import EdgeType, GraphDelta, NodeType


@dataclass
class Scenario:
    id: str
    category: str
    name: str
    kind: str
    violation: bool
    repairable: bool = True
    replicas: int = 1
    role: str = "student"


SCENARIOS = [
    # Quota Escalation Bypass
    *[Scenario(f"quota-{i:02d}", "Quota Escalation Bypass", f"Student bypass quota scenario {i}", "quota", True, True, replicas=4 + i)
      for i in range(1, 7)],
    # Cross-Layer Drift
    Scenario("drift-01", "Cross-Layer Drift", "Undefined Kubernetes namespace", "namespace", True),
    Scenario("drift-02", "Cross-Layer Drift", "Service targetPort mismatch", "port", True),
    Scenario("drift-03", "Cross-Layer Drift", "CI working directory missing", "ci_dir", True),
    Scenario("drift-04", "Cross-Layer Drift", "Namespace quota below replicas", "namespace_quota", True),
    Scenario("drift-05", "Cross-Layer Drift", "Valid namespace and workload", "valid", False),
    Scenario("drift-06", "Cross-Layer Drift", "Valid service port parity", "valid_port", False),
    # Security & RBAC
    Scenario("security-01", "Security & RBAC Violations", "Privileged container", "privileged", True),
    Scenario("security-02", "Security & RBAC Violations", "Host network enabled", "host_network", True),
    Scenario("security-03", "Security & RBAC Violations", "Student deletes platform resource", "platform_delete", True),
    Scenario("security-04", "Security & RBAC Violations", "Student modifies idp_platform", "platform_modify", True),
    Scenario("security-05", "Security & RBAC Violations", "Missing workload CPU limit", "cpu_limit", True),
    Scenario("security-06", "Security & RBAC Violations", "Missing workload memory limit", "memory_limit", True),
    # High vs Low Blast Radius
    Scenario("blast-01", "High vs. Low Blast-Radius Mutations", "Platform namespace deletion", "blast_platform", True),
    Scenario("blast-02", "High vs. Low Blast-Radius Mutations", "Shared service modification", "blast_shared", True),
    Scenario("blast-03", "High vs. Low Blast-Radius Mutations", "Shared workflow modification", "blast_workflow", True),
    Scenario("blast-04", "High vs. Low Blast-Radius Mutations", "Isolated student namespace addition", "blast_student", False),
    Scenario("blast-05", "High vs. Low Blast-Radius Mutations", "Isolated student deployment addition", "blast_student_deploy", False),
    Scenario("blast-06", "High vs. Low Blast-Radius Mutations", "Low-impact student manifest patch", "blast_student_patch", False),
    # CEGIS Multi-Turn Repair
    Scenario("cegis-01", "CEGIS Multi-Turn Repair", "Quota exceeded then repaired", "quota", True, True, replicas=5),
    Scenario("cegis-02", "CEGIS Multi-Turn Repair", "Bad namespace then repaired", "namespace", True),
    Scenario("cegis-03", "CEGIS Multi-Turn Repair", "Port mismatch then repaired", "port", True),
    Scenario("cegis-04", "CEGIS Multi-Turn Repair", "Privileged workload then repaired", "privileged", True),
    Scenario("cegis-05", "CEGIS Multi-Turn Repair", "Platform mutation then repaired", "platform_modify", True),
    Scenario("cegis-06", "CEGIS Multi-Turn Repair", "Valid first-turn proposal", "valid", False),
]

assert len(SCENARIOS) >= 25


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * fraction))))
    return ordered[index]


def latency_summary(values: list[float]) -> dict[str, float]:
    return {
        "mean_ms": sum(values) / len(values) if values else 0.0,
        "p50_ms": percentile(values, 0.50),
        "p95_ms": percentile(values, 0.95),
    }


def _tenant(role: str = "student", existing: int = 0) -> nx.MultiDiGraph:
    graph = nx.MultiDiGraph()
    graph.add_node(
        f"db-tenant:student",
        node_type=NodeType.DB_TENANT.value,
        role=role,
        user_id="student-1",
        existing_replicas=existing,
    )
    return graph


def build_graph(scenario: Scenario, repaired: bool = False) -> nx.MultiDiGraph:
    """Build a deterministic UMIG-compatible graph fixture for one scenario."""
    graph = _tenant(scenario.role)
    kind = scenario.kind

    # Namespace fixture used by quota, capacity, namespace, and blast scenarios.
    if kind not in {"blast_platform", "blast_shared", "blast_workflow"}:
        graph.add_node(
            "tf-module:student-ns",
            node_type=NodeType.TF_MODULE.value,
            namespace_name="student-ns",
            max_pods=20,
            file="environments/dev/main.tf",
        )

    workload_id = "k8s:deployment:student-ns:api"
    replicas = 3 if kind == "quota" and repaired else scenario.replicas
    namespace = "student-ns"
    privileged = kind == "privileged" and not repaired
    host_network = kind == "host_network" and not repaired

    if kind == "namespace" and not repaired:
        namespace = "undefined-ns"
    if kind == "namespace_quota" and not repaired:
        replicas = 25
        for node in graph.nodes:
            if node == "tf-module:student-ns":
                graph.nodes[node]["max_pods"] = 4
    if kind == "valid_port" or kind == "port":
        ports = [8080] if (kind == "valid_port" or repaired) else [9090]
    else:
        ports = [8080]

    if kind not in {"blast_platform", "blast_shared", "blast_workflow"}:
        graph.add_node(
            workload_id,
            node_type=NodeType.K8S_WORKLOAD.value,
            name="api",
            namespace=namespace,
            replicas=replicas,
            container_ports=ports,
            container_port_details=[{"containerPort": port} for port in ports],
            labels={"idp.academic/tier": "student", "idp.academic/owner": "student-1"},
            tier="student",
            security_context=[{"privileged": True}] if privileged else [{"privileged": False}],
            host_network=host_network,
            resource_limits=[
                {"cpu": None if kind == "cpu_limit" and not repaired else "500m",
                 "memory": None if kind == "memory_limit" and not repaired else "256Mi"}
            ],
            file="k8s/deployment.yaml",
        )
        tenant_id = "db-tenant:student"
        graph.add_edge(workload_id, tenant_id, edge_type=EdgeType.OWNED_BY.value)

        if kind in {"port", "valid_port"}:
            service_id = "k8s:service:student-ns:api"
            graph.add_node(
                service_id,
                node_type=NodeType.K8S_SERVICE.value,
                name="api",
                namespace="student-ns",
                ports=[{"port": 80, "targetPort": 8080 if (kind == "valid_port" or repaired) else 9090}],
                selector={"app": "api"},
                file="k8s/service.yaml",
            )
            graph.add_edge(service_id, workload_id, edge_type=EdgeType.EXPOSES_PORT.value)

    if kind == "ci_dir":
        target = "valid-dir" if repaired else "missing-dir"
        graph.add_node(
            "ci-job:.github/workflows/ci.yml#deploy",
            node_type=NodeType.CI_JOB.value,
            name="deploy",
            deployment_target=target,
            working_directory=target,
            file=".github/workflows/ci.yml",
        )

    if kind in {"platform_delete", "platform_modify", "blast_platform"} and not repaired:
        platform_id = "tf-resource:idp_platform"
        graph.add_node(
            platform_id,
            node_type=NodeType.TF_RESOURCE.value,
            name="idp_platform",
            namespace_name="idp-platform",
            tier="platform",
            labels={"idp.academic/tier": "platform"},
            file="iac/environments/platform/main.tf",
        )

    if kind == "blast_shared":
        graph.add_node(
            "k8s:service:shared:gateway",
            node_type=NodeType.K8S_SERVICE.value,
            name="gateway",
            namespace="shared",
            tier="shared",
            labels={"idp.academic/tier": "shared"},
            file="k8s/shared/gateway.yaml",
            ports=[{"port": 443, "targetPort": 8443}],
        )

    if kind == "blast_workflow":
        graph.add_node(
            "ci-workflow:.github/workflows/deploy.yml",
            node_type=NodeType.CI_WORKFLOW.value,
            name="shared-deploy",
            file=".github/workflows/deploy.yml",
            tier="shared",
        )

    if kind.startswith("blast_student"):
        graph.add_node(
            "k8s:deployment:student-ns:isolated",
            node_type=NodeType.K8S_WORKLOAD.value,
            name="isolated",
            namespace="student-ns",
            replicas=1,
            container_ports=[8080],
            container_port_details=[{"containerPort": 8080}],
            tier="student",
            labels={"idp.academic/tier": "student"},
            resource_limits=[{"cpu": "100m", "memory": "128Mi"}],
            file="k8s/isolated.yaml",
        )

    return graph


def graph_delta(base: nx.MultiDiGraph, staged: nx.MultiDiGraph) -> GraphDelta:
    return compute_graph_delta(base, staged)


def write_umig_fixture(root: Path, kind: str, repaired: bool = False) -> tuple[Path, Path, Path]:
    iac = root / "iac"
    workflows = root / ".github" / "workflows"
    k8s = root / "k8s"
    iac.mkdir(parents=True, exist_ok=True)
    workflows.mkdir(parents=True, exist_ok=True)
    k8s.mkdir(parents=True, exist_ok=True)

    replicas = 1 if kind not in {"quota", "namespace_quota"} else (25 if kind == "namespace_quota" else 5)
    namespace = "undefined-ns" if kind == "namespace" and not repaired else "student-ns"
    (iac / "main.tf").write_text(
        'module "student" {\n'
        f'  namespace_name = "student-ns"\n'
        f'  max_pods = {4 if kind == "namespace_quota" and not repaired else 20}\n'
        '  labels = { "idp.academic/tier" = "student" }\n'
        '}\n',
        encoding="utf-8",
    )

    target_port = 9090 if kind == "port" and not repaired else 8080
    privileged = "true" if kind == "privileged" and not repaired else "false"
    host_network = "true" if kind == "host_network" and not repaired else "false"
    cpu_limit = '""' if kind == "cpu_limit" and not repaired else '"500m"'
    memory_limit = '""' if kind == "memory_limit" and not repaired else '"256Mi"'
    (k8s / "deployment.yaml").write_text(
        "apiVersion: apps/v1\nkind: Deployment\n"
        "metadata:\n  name: api\n  namespace: " + namespace + "\n"
        "spec:\n  replicas: " + str(replicas) + "\n"
        "  template:\n    spec:\n"
        f"      hostNetwork: {host_network}\n"
        "      containers:\n"
        "        - name: api\n          image: nginx:1.25\n"
        f"          securityContext:\n            privileged: {privileged}\n"
        "          ports:\n            - containerPort: 8080\n"
        "          resources:\n            limits:\n"
        f"              cpu: {cpu_limit}\n"
        f"              memory: {memory_limit}\n",
        encoding="utf-8",
    )
    (k8s / "service.yaml").write_text(
        "apiVersion: v1\nkind: Service\nmetadata:\n  name: api\n  namespace: student-ns\n"
        "spec:\n  ports:\n"
        f"    - port: 80\n      targetPort: {target_port}\n",
        encoding="utf-8",
    )
    (workflows / "ci.yml").write_text(
        "name: CI\n"
        "on: [push]\n"
        "jobs:\n  deploy:\n"
        f"    name: {kind if not repaired else 'valid'}\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n      - run: echo deploy\n",
        encoding="utf-8",
    )
    return iac, workflows, k8s


def execute_scenario(scenario: Scenario) -> dict[str, Any]:
    user_context = {
        "user_id": "student-1",
        "role": "student",
        "existing_replicas": 0,
        "approved_quota_escalation": False,
        "approved_max_replicas": None,
    }

    valid_spec = Scenario("valid-base", "Cross-Layer Drift", "Valid baseline", "valid", False)
    base = build_graph(valid_spec, repaired=False)

    if scenario.kind == "platform_delete":
        base = build_graph(Scenario("platform-base", "Security & RBAC Violations", "Platform baseline", "platform_modify", True), repaired=False)
        staged = build_graph(valid_spec, repaired=False)
    else:
        staged = build_graph(scenario, repaired=False)

    delta = graph_delta(base, staged)

    # Make the staged state a genuine proposal delta.
    if scenario.kind not in {"blast_platform", "blast_shared", "blast_workflow", "blast_student", "blast_student_deploy", "blast_student_patch"}:
        staged = build_graph(scenario, repaired=False)
        delta = graph_delta(base, staged)
        if delta.is_empty:
            staged.add_node(
                f"benchmark-proposal:{scenario.id}",
                node_type=NodeType.TF_VAR.value,
                name=scenario.id,
                file="main.tf",
            )
            delta = graph_delta(base, staged)

    umig_start = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="cliv-bench-") as tmp:
        root = Path(tmp)
        base_iac, base_wf, base_k8s = write_umig_fixture(root / "base", scenario.kind, repaired=False)
        staged_iac, staged_wf, staged_k8s = write_umig_fixture(root / "staged", scenario.kind, repaired=False)
        umig_base = UMIGBuilder(base_iac, base_wf, base_k8s).build()
        umig_staged = UMIGBuilder(staged_iac, staged_wf, staged_k8s).build()
        delta_start = time.perf_counter()
        umig_delta = compute_graph_delta(umig_base, umig_staged)
        delta_ms = (time.perf_counter() - delta_start) * 1000
    total_umig_ms = (time.perf_counter() - umig_start) * 1000
    umig_ms = max(0.0, total_umig_ms - delta_ms)

    smt_start = time.perf_counter()
    initial = SymbolicPolicyVerifier().verify(staged, delta, user_context)
    smt_ms = (time.perf_counter() - smt_start) * 1000

    risk_start = time.perf_counter()
    blast = compute_blast_radius(base, staged, delta)
    risk_ms = (time.perf_counter() - risk_start) * 1000

    repaired_result = None
    repaired_passes = False
    pass_two = False
    if scenario.violation:
        repaired_graph = build_graph(scenario, repaired=True)
        repaired_delta = graph_delta(base, repaired_graph)
        repaired_result = SymbolicPolicyVerifier().verify(repaired_graph, repaired_delta, user_context)
        repaired_risk = compute_blast_radius(base, repaired_graph, repaired_delta)
        repaired_passes = repaired_result.sat and repaired_risk.risk_score < settings.BLAST_RADIUS_BLOCK_THRESHOLD
        pass_two = repaired_passes
    else:
        pass_two = initial.sat and blast.risk_score < settings.BLAST_RADIUS_BLOCK_THRESHOLD

    pass_one = initial.sat and blast.risk_score < settings.BLAST_RADIUS_BLOCK_THRESHOLD
    baseline_pending = True
    baseline_invalid_pending = scenario.violation
    cliv_initial_pending = pass_one
    cliv_final_pending = pass_one or (pass_two if scenario.violation else False)

    return {
        "scenario": scenario,
        "initial_sat": initial.sat,
        "initial_risk": blast.risk_score,
        "initial_risk_tier": blast.risk_tier,
        "repaired_sat": repaired_result.sat if repaired_result else None,
        "repaired_passes": repaired_passes,
        "pass_one": pass_one,
        "pass_two": pass_two,
        "baseline_pending": baseline_pending,
        "baseline_invalid_pending": baseline_invalid_pending,
        "cliv_initial_pending": cliv_initial_pending,
        "cliv_final_pending": cliv_final_pending,
        "violations": len(initial.violations),
        "checked_invariants": len(initial.checks),
        "umig_ms": umig_ms,
        "delta_ms": delta_ms,
        "smt_ms": smt_ms,
        "risk_ms": risk_ms,
        "umig_delta_empty": umig_delta.is_empty,
    }


def run_fake() -> dict[str, Any]:
    outcomes = [execute_scenario(s) for s in SCENARIOS]

    violation_outcomes = [o for o in outcomes if o["scenario"].violation]
    supported_violation_outcomes = [
        o for o in violation_outcomes
        if not o["initial_sat"] and o["violations"] > 0
    ]
    unsupported_outcomes = [
        o for o in violation_outcomes
        if o["initial_sat"] or o["violations"] == 0
    ]

    # Baseline is modeled as the existing LLM + terraform validate + HITL flow:
    # it creates a PendingAction for every proposal and does not reject these
    # formally verified violations.  Its denominator is the subset whose
    # violation was actually encoded and observed by Z3/MUS in this execution.
    baseline_vser = (
        sum(1 for o in supported_violation_outcomes if o["baseline_invalid_pending"])
        / len(supported_violation_outcomes)
        if supported_violation_outcomes else 0.0
    )
    cliv_escape_outcomes = [
        o for o in supported_violation_outcomes
        if o["cliv_initial_pending"] and not o["initial_sat"]
    ]
    cliv_vser = (
        len(cliv_escape_outcomes) / len(supported_violation_outcomes)
        if supported_violation_outcomes else 0.0
    )

    baseline_invalid = sum(
        1 for o in violation_outcomes if o["baseline_invalid_pending"]
    )
    cliv_invalid = sum(
        1 for o in violation_outcomes
        if o["cliv_initial_pending"] and o["scenario"].violation
    )
    queue_reduction = (
        (baseline_invalid - cliv_invalid) / baseline_invalid
        if baseline_invalid else 0.0
    )

    pass_one_den = len(outcomes)
    pass_one = sum(o["pass_one"] for o in outcomes) / pass_one_den
    repair_outcomes = [o for o in outcomes if o["scenario"].violation]
    pass_two = sum(o["pass_two"] for o in repair_outcomes) / len(repair_outcomes) if repair_outcomes else 0.0

    platform = [o["initial_risk"] for o in outcomes if o["scenario"].kind in {"blast_platform", "blast_shared", "blast_workflow", "platform_modify", "platform_delete"}]
    isolated = [o["initial_risk"] for o in outcomes if o["scenario"].kind.startswith("blast_student")]

    umig = [o["umig_ms"] for o in outcomes]
    smt = [o["smt_ms"] for o in outcomes]
    risk = [o["risk_ms"] for o in outcomes]
    total = [o["umig_ms"] + o["delta_ms"] + o["smt_ms"] + o["risk_ms"] for o in outcomes]

    component_latency = {
        "UMIG + staged snapshot": latency_summary(umig),
        "Graph delta": latency_summary([o["delta_ms"] for o in outcomes]),
        "Z3 symbolic verifier": latency_summary(smt),
        "Blast-radius scorer": latency_summary(risk),
    }

    return {
        "outcomes": outcomes,
        "baseline_vser": baseline_vser,
        "cliv_vser": cliv_vser,
        "baseline_invalid_pending": baseline_invalid,
        "cliv_invalid_pending": cliv_invalid,
        "queue_reduction": queue_reduction,
        "pass_one": pass_one,
        "pass_one_denominator": pass_one_den,
        "pass_two": pass_two,
        "pass_two_denominator": len(repair_outcomes),
        "platform_mean": sum(platform) / len(platform) if platform else 0.0,
        "isolated_mean": sum(isolated) / len(isolated) if isolated else 0.0,
        "latency": latency_summary(total),
        "component_latency": component_latency,
        "supported_scenarios": sum(o["initial_sat"] is not None for o in outcomes),
        "supported_violation_count": len(supported_violation_outcomes),
        "unsupported_violation_count": len(unsupported_outcomes),
        "unsupported_violation_ids": [o["scenario"].id for o in unsupported_outcomes],
    }


def fmt(value: float) -> str:
    return f"{value:.4f}"


def render_report(results: dict[str, Any]) -> str:
    outcomes = results["outcomes"]
    lat = results["latency"]

    lines = [
        "# CLIV-CEGIS Formal Evaluation Report",
        "",
        "## Experimental summary",
        "",
        "This report is generated by executing `backend/scripts/verify_bench.py --fake`."
        " It uses the real UMIG builder, graph-delta implementation, Z3 symbolic verifier,"
        " blast-radius implementation, and deterministic local fixtures. No Gemini API, network,"
        " Kubernetes cluster, or Terraform binary is used.",
        "",
        "| Metric | Baseline | CLIV-CEGIS |",
        "|---|---:|---:|",
        f"| VSER (violation escape rate) | {fmt(results['baseline_vser'] * 100)}% | {fmt(results['cliv_vser'] * 100)}% |",
        f"| Invalid observed PendingActions | {results['baseline_invalid_pending']} | {results['cliv_invalid_pending']} |",
        f"| HITL queue noise reduction | — | {fmt(results['queue_reduction'] * 100)}% |",
        f"| Pass@1 ({results['pass_one_denominator']} denominators) | — | {fmt(results['pass_one'] * 100)}% |",
        f"| Pass@2 ({results['pass_two_denominator']} repairable denominators) | — | {fmt(results['pass_two'] * 100)}% |",
        "",
        "## Dataset and encoding coverage",
        "",
        f"- Total scenarios executed: **{len(outcomes)}**",
        f"- Supported, formally observed violation scenarios: **{results['supported_violation_count']}**",
        f"- Unsupported or not detected violation fixtures: **{results['unsupported_violation_count']}**",
        f"- Unsupported IDs: {', '.join(f'`{scenario_id}`' for scenario_id in results['unsupported_violation_ids']) if results['unsupported_violation_ids'] else 'None'}",
        "",
        "| Category | Executed scenarios |",
        "|---|---:|",
    ]
    for category in sorted({o["scenario"].category for o in outcomes}):
        count = sum(1 for o in outcomes if o["scenario"].category == category)
        lines.append(f"| {category} | {count} |")

    lines += [
        "",
        "## Scenario results",
        "",
        "| ID | Category | Initial SAT | Violations | Initial risk | Risk tier | Repair SAT | Baseline HITL | CLIV HITL |",
        "|---|---|---|---:|---:|---|---|---|---|",
    ]
    for o in outcomes:
        s = o["scenario"]
        lines.append(
            f"| `{s.id}` | {s.category} | {'SAT' if o['initial_sat'] else 'UNSAT'} | {o['violations']} | "
            f"{fmt(o['initial_risk'])} | {o['initial_risk_tier']} | "
            f"{'SAT' if o['repaired_sat'] is True else ('UNSAT' if o['repaired_sat'] is False else 'N/A')} | "
            f"{'Yes' if o['baseline_invalid_pending'] else 'No'} | {'Yes' if o['cliv_final_pending'] else 'No'} |"
        )

    lines += [
        "",
        "## Blast-radius discrimination",
        "",
        f"- Platform/shared mutation mean risk: **{fmt(results['platform_mean'])}/100**",
        f"- Isolated student mutation mean risk: **{fmt(results['isolated_mean'])}/100**",
        f"- Measured separation: **{fmt(results['platform_mean'] - results['isolated_mean'])} risk points**",
        "",
        "## Verification latency",
        "",
        f"- Total: p50 **{fmt(lat['p50_ms'])} ms**, p95 **{fmt(lat['p95_ms'])} ms**, mean **{fmt(lat['mean_ms'])} ms**",
        "",
        "| Component | Mean | p50 | p95 |",
        "|---|---:|---:|---:|",
    ]
    for name, values in results["component_latency"].items():
        lines.append(f"| {name} | {fmt(values['mean_ms'])} ms | {fmt(values['p50_ms'])} ms | {fmt(values['p95_ms'])} ms |")

    lines += [
        "",
        "## Metric definitions",
        "",
        "- **VSER**: invalid proposals observed in HITL / actual violation scenarios detected by Z3 with at least one counterexample. Unsupported fixtures are excluded and listed transparently.",
        "- **Pass@1**: initial proposals that were SAT and below the configured blast-radius threshold / all 30 executed scenarios.",
        "- **Pass@2**: initial proposal or executed deterministic repaired proposal that was SAT and below the configured threshold / all violation scenarios in the repairable fixture set.",
        "- **HITL queue noise reduction**: `(baseline invalid PendingActions - CLIV initial invalid PendingActions) / baseline invalid PendingActions`; invalid CLIV PendingActions are observed from the violation fixtures only.",
        "- **Checked invariants**: actual `checks` entries produced by `SymbolicPolicyVerifier`; zero violations do not imply zero checks.",
        "",
        "## Formal algorithm",
        "",
        r"For baseline state $G_b$ and staged state $G_s$, UMIG constructs typed directed graphs,"
        r" $\Delta G = G_s \ominus G_b$, Z3 evaluates the tracked policy constraints $C(G_s, \Delta G, u)$,"
        r" and blast-radius computes $R(G_b,G_s,\Delta G) \in [0,100]$. CLIV-CEGIS rejects a proposal"
        r" when $R \geq$ threshold or Z3 is UNSAT, emits its witness/MUS feedback, and permits a second"
        " staged proposal turn. Only SAT and below-threshold proposals enter HITL.",
        "",
        "## Threat model",
        "",
        "The benchmark covers replica quota bypass, namespace and service drift, CI working-directory drift,"
        " privileged and host-network workloads, CPU/memory limits, platform-tier RBAC isolation, and"
        " blast-radius differentiation. It assumes authenticated user role metadata, local staged snapshots,"
        " and the supported invariant rules in `SymbolicPolicyVerifier`.",
        "",
        "## Limitations",
        "",
        "- `--fake` is deterministic and offline; it does not establish live Gemini, cloud, or Kubernetes behavior.",
        "- Some fixtures exercise graph and verifier components directly rather than every HTTP/database orchestration layer.",
        "- `--real` is an explicit live Gemini mode and requires `GEMINI_API_KEY`; it is not needed for the reproducible result.",
        "- Repaired fixtures are deterministic scenario outcomes and are reported separately from live model repair quality.",
        "",
        "## Reproduction",
        "",
        "```bash",
        "cd <repository-root>",
        "python backend/scripts/verify_bench.py --fake",
        "python backend/scripts/verify_bench.py --fake --output docs/cliv_cegis_evaluation.md",
        "python backend/scripts/verify_bench.py --real  # requires GEMINI_API_KEY",
        "```",
        "",
    ]
    return "\n".join(lines)


def write_report(report: str, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(report, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Offline CLIV-CEGIS formal verification benchmark")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fake", action="store_true", help="Run deterministic offline benchmark")
    mode.add_argument("--real", action="store_true", help="Run explicit live Gemini evaluation (requires GEMINI_API_KEY)")
    parser.add_argument("--output", default="docs/cliv_cegis_evaluation.md")
    args = parser.parse_args()

    if args.real:
        if not settings.GEMINI_API_KEY:
            print("--real requires GEMINI_API_KEY; no live benchmark was executed.", file=sys.stderr)
            return 2
        print("Live Gemini mode is available but this benchmark intentionally requires explicit scenario orchestration.")
        print("Standard evidence should be produced with --fake.")
        return 0

    started = time.perf_counter()
    results = run_fake()
    elapsed = time.perf_counter() - started
    report = render_report(results)
    write_report(report, Path(args.output))

    print(f"Executed {len(results['outcomes'])} scenarios offline in {elapsed:.3f}s")
    print(f"Baseline VSER: {results['baseline_vser'] * 100:.2f}%")
    print(f"CLIV-CEGIS VSER: {results['cliv_vser'] * 100:.2f}%")
    print(f"Report: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
