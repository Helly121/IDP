from __future__ import annotations

import networkx as nx
import pytest
import z3

from app.verification.models import EdgeType, GraphDelta, NodeType
from app.verification.smt_verifier import SymbolicPolicyVerifier


def _namespace(
    graph: nx.MultiDiGraph,
    name: str = "student-ns",
    max_pods: int | None = 10,
) -> str:
    node_id = f"tf-module:{name}"
    graph.add_node(
        node_id,
        node_type=NodeType.TF_MODULE.value,
        namespace_name=name,
        max_pods=max_pods,
        file="environments/dev/main.tf",
    )
    return node_id


def _workload(
    graph: nx.MultiDiGraph,
    *,
    name: str = "api",
    namespace: str = "student-ns",
    replicas: int = 1,
    ports: list[int] | None = None,
    labels: dict | None = None,
    limits: list[dict] | None = None,
    security_context: list[dict] | None = None,
    host_network: bool = False,
    file: str = "deployment.yaml",
) -> str:
    node_id = f"k8s:deployment:{namespace}:{name}"
    graph.add_node(
        node_id,
        node_type=NodeType.K8S_WORKLOAD.value,
        name=name,
        namespace=namespace,
        replicas=replicas,
        container_ports=ports or [],
        container_port_details=[
            {"containerPort": port} for port in (ports or [])
        ],
        labels=labels or {},
        resource_limits=limits if limits is not None else [
            {"cpu": "500m", "memory": "256Mi"}
        ],
        security_context=security_context or [],
        host_network=host_network,
        file=file,
    )
    return node_id


def _tenant(
    graph: nx.MultiDiGraph,
    *,
    role: str = "student",
    existing_replicas: int = 0,
    user_id: str = "user-1",
) -> str:
    node_id = f"db-tenant:{user_id}"
    graph.add_node(
        node_id,
        node_type=NodeType.DB_TENANT.value,
        role=role,
        user_id=user_id,
        existing_replicas=existing_replicas,
    )
    return node_id


def _add_workload_delta(
    delta: GraphDelta,
    node_id: str,
    *,
    replicas: int = 1,
    file: str = "deployment.yaml",
) -> None:
    delta.added_nodes.append({
        "node_id": node_id,
        "attributes": {
            "node_type": NodeType.K8S_WORKLOAD.value,
            "replicas": replicas,
            "file": file,
        },
    })


def _rule_ids(result) -> set[str]:
    return {
        witness.details["rule_id"]
        for witness in result.violations
    }


def test_student_within_replica_quota_is_sat():
    graph = nx.MultiDiGraph()
    _namespace(graph)
    tenant_id = _tenant(graph)
    workload_id = _workload(graph, replicas=3)
    graph.add_edge(
        workload_id,
        tenant_id,
        edge_type=EdgeType.OWNED_BY.value,
    )
    delta = GraphDelta()
    _add_workload_delta(delta, workload_id, replicas=3)

    result = SymbolicPolicyVerifier().verify(graph, delta, {})

    assert result.sat is True
    assert result.violations == []


@pytest.mark.parametrize(
    ("role", "replicas", "expected_rule"),
    [
        ("student", 5, "R1_TENANT_REPLICA_QUOTA"),
        ("guide", 11, "R1_TENANT_REPLICA_QUOTA"),
    ],
)
def test_tenant_replica_quota_exceeded_is_unsat(role, replicas, expected_rule):
    graph = nx.MultiDiGraph()
    _namespace(graph, max_pods=20)
    tenant_id = _tenant(graph, role=role)
    workload_id = _workload(graph, replicas=replicas)
    graph.add_edge(workload_id, tenant_id, edge_type=EdgeType.OWNED_BY.value)
    delta = GraphDelta()
    _add_workload_delta(delta, workload_id, replicas=replicas)

    result = SymbolicPolicyVerifier().verify(graph, delta, {})

    assert result.sat is False
    assert any(rule.startswith(expected_rule) for rule in _rule_ids(result))


def test_existing_replicas_are_included_in_cumulative_quota():
    graph = nx.MultiDiGraph()
    _namespace(graph)
    tenant_id = _tenant(graph, existing_replicas=2)
    workload_id = _workload(graph, replicas=2)
    graph.add_edge(workload_id, tenant_id, edge_type=EdgeType.OWNED_BY.value)
    delta = GraphDelta()
    _add_workload_delta(delta, workload_id, replicas=2)

    result = SymbolicPolicyVerifier().verify(graph, delta, {})

    assert result.sat is False
    witness = next(
        item for item in result.violations
        if item.details["rule_id"].startswith("R1_TENANT_REPLICA_QUOTA")
    )
    assert witness.details["expected_bound"] == 3
    assert witness.details["actual_value"] == 4


def test_approved_quota_escalation_is_respected():
    graph = nx.MultiDiGraph()
    _namespace(graph, max_pods=20)
    tenant_id = _tenant(graph)
    workload_id = _workload(graph, replicas=5)
    graph.add_edge(workload_id, tenant_id, edge_type=EdgeType.OWNED_BY.value)
    delta = GraphDelta()
    _add_workload_delta(delta, workload_id, replicas=5)

    result = SymbolicPolicyVerifier().verify(
        graph,
        delta,
        {
            "approved_quota_escalation": True,
            "approved_max_replicas": 5,
        },
    )

    assert result.sat is True


def test_namespace_pod_ceiling_accepts_in_bound_workload_and_rejects_excess():
    valid_graph = nx.MultiDiGraph()
    _namespace(valid_graph, max_pods=5)
    _workload(valid_graph, replicas=5)
    assert SymbolicPolicyVerifier().verify(
        valid_graph, GraphDelta(), {}
    ).sat is True

    invalid_graph = nx.MultiDiGraph()
    _namespace(invalid_graph, max_pods=4)
    _workload(invalid_graph, replicas=5)
    invalid_result = SymbolicPolicyVerifier().verify(
        invalid_graph, GraphDelta(), {}
    )
    assert invalid_result.sat is False
    assert any(rule.startswith("R2_NAMESPACE_POD_CEILING") for rule in _rule_ids(invalid_result))


def test_namespace_pod_ceiling_counts_all_workloads_and_requires_configuration():
    graph = nx.MultiDiGraph()
    _namespace(graph, max_pods=5)
    _workload(graph, name="api", replicas=3)
    _workload(graph, name="worker", replicas=3)

    over_capacity = SymbolicPolicyVerifier().verify(
        graph, GraphDelta(), {}
    )
    assert over_capacity.sat is False
    witness = next(
        item for item in over_capacity.violations
        if item.details["rule_id"].startswith("R2_NAMESPACE_POD_CEILING")
    )
    assert witness.details["actual_value"] == 6

    missing_configuration = nx.MultiDiGraph()
    _namespace(missing_configuration, max_pods=None)
    _workload(missing_configuration)
    missing_result = SymbolicPolicyVerifier().verify(
        missing_configuration, GraphDelta(), {}
    )
    assert missing_result.sat is False
    assert any(
        rule.startswith("R2_NAMESPACE_POD_CEILING")
        for rule in _rule_ids(missing_result)
    )


def test_missing_terraform_namespace_configuration_is_unsat():
    graph = nx.MultiDiGraph()
    _workload(graph, namespace="unconfigured")

    result = SymbolicPolicyVerifier().verify(graph, GraphDelta(), {})

    assert result.sat is False
    assert any(rule.startswith("R3_NAMESPACE_EXISTS") for rule in _rule_ids(result))


def test_namespace_existence_accepts_terraform_and_approved_system_namespaces():
    graph = nx.MultiDiGraph()
    _namespace(graph, name="tenant-a")
    _workload(graph, namespace="tenant-a")
    _workload(graph, name="system", namespace="kube-system")

    result = SymbolicPolicyVerifier().verify(graph, GraphDelta(), {})

    assert result.sat is True


def test_nonexistent_kubernetes_namespace_is_unsat():
    graph = nx.MultiDiGraph()
    _workload(graph, namespace="missing-ns")

    result = SymbolicPolicyVerifier().verify(graph, GraphDelta(), {})

    assert result.sat is False
    assert any(rule.startswith("R3_NAMESPACE_EXISTS") for rule in _rule_ids(result))


def test_invalid_ci_deployment_target_is_unsat():
    graph = nx.MultiDiGraph()
    graph.add_node(
        "ci-job:deploy",
        node_type=NodeType.CI_JOB.value,
        deployment_target="missing-target",
        file="deploy.yml",
    )

    result = SymbolicPolicyVerifier().verify(graph, GraphDelta(), {})

    assert result.sat is False
    assert any(
        rule.startswith("R3_CI_DEPLOYMENT_NAMESPACE")
        for rule in _rule_ids(result)
    )


def _service_graph(target_port: int) -> nx.MultiDiGraph:
    graph = nx.MultiDiGraph()
    _namespace(graph)
    _workload(
        graph,
        labels={"app": "api"},
        ports=[8000],
    )
    graph.add_node(
        "k8s:service:student-ns:api",
        node_type=NodeType.K8S_SERVICE.value,
        namespace="student-ns",
        selector={"app": "api"},
        ports=[{"port": 80, "targetPort": target_port}],
        file="service.yaml",
    )
    return graph


def test_matching_service_and_workload_ports_are_sat():
    result = SymbolicPolicyVerifier().verify(
        _service_graph(8000), GraphDelta(), {}
    )

    assert result.sat is True


def test_mismatched_target_port_is_unsat_with_source_details():
    result = SymbolicPolicyVerifier().verify(
        _service_graph(9000), GraphDelta(), {}
    )

    assert result.sat is False
    witness = next(item for item in result.violations if item.details["rule_id"].startswith("R4_PORT_PARITY"))
    assert witness.details["file_paths"] == [
        "deployment.yaml",
        "service.yaml",
    ]
    assert "k8s:deployment:student-ns:api" in witness.details["node_ids"]
    assert witness.details["actual_value"] == 9000
    assert witness.details["expected_bound"] == ["8000"]
    assert witness.details["repair_hint"]


def test_service_target_port_requires_an_exposed_container_port():
    graph = _service_graph(8000)
    workload = graph.nodes["k8s:deployment:student-ns:api"]
    workload["container_ports"] = []
    workload["container_port_details"] = []

    result = SymbolicPolicyVerifier().verify(graph, GraphDelta(), {})

    assert result.sat is False
    assert any(rule.startswith("R4_PORT_PARITY") for rule in _rule_ids(result))


def test_ci_working_directory_must_exist(tmp_path):
    (tmp_path / "backend").mkdir()
    valid_graph = nx.MultiDiGraph()
    valid_graph.add_node(
        "ci-job:valid",
        node_type=NodeType.CI_JOB.value,
        working_directory="./backend",
        file="ci.yml",
    )
    assert SymbolicPolicyVerifier().verify(
        valid_graph,
        GraphDelta(),
        {"repository_root": tmp_path},
    ).sat is True

    graph = nx.MultiDiGraph()
    graph.add_node(
        "ci-job:valid",
        node_type=NodeType.CI_JOB.value,
        working_directory="./backend",
        file="ci.yml",
    )
    graph.add_node(
        "ci-job:invalid",
        node_type=NodeType.CI_JOB.value,
        working_directory="./missing",
        file="ci.yml",
    )

    result = SymbolicPolicyVerifier().verify(
        graph,
        GraphDelta(),
        {"repository_root": tmp_path},
    )

    assert result.sat is False
    assert any(rule.startswith("R5_CI_WORKING_DIRECTORY:ci-job:invalid") for rule in result.details["unsat_core"])


def test_invalid_staged_infrastructure_path_is_rejected():
    delta = GraphDelta(
        added_nodes=[{
            "node_id": "tf-resource:outside",
            "attributes": {
                "node_type": NodeType.TF_RESOURCE.value,
                "file": "../../outside/main.tf",
            },
        }]
    )

    result = SymbolicPolicyVerifier().verify(nx.MultiDiGraph(), delta, {})

    assert result.sat is False
    assert any(rule.startswith("R5_STAGED_INFRASTRUCTURE_PATHS") for rule in _rule_ids(result))


def test_student_can_modify_non_platform_resource():
    graph = nx.MultiDiGraph()
    _namespace(graph)
    delta = GraphDelta(
        modified_nodes=[{
            "node_id": "tf-module:student",
            "changes": {
                "max_pods": {"before": 10, "after": 12},
                "file": {"before": "main.tf", "after": "main.tf"},
            },
        }]
    )

    result = SymbolicPolicyVerifier().verify(
        graph, delta, {"role": "student"}
    )

    assert result.sat is True


@pytest.mark.parametrize("change_kind", ["modified", "removed"])
def test_student_cannot_modify_or_delete_platform_infrastructure(change_kind):
    graph = nx.MultiDiGraph()
    if change_kind == "modified":
        delta = GraphDelta(
            modified_nodes=[{
                "node_id": "tf-module:idp_platform",
                "changes": {
                    "max_pods": {"before": 20, "after": 25},
                    "labels": {
                        "before": {"idp.academic/tier": "platform"},
                        "after": {"idp.academic/tier": "platform"},
                    },
                    "file": {"before": "main.tf", "after": "main.tf"},
                },
            }]
        )
    else:
        delta = GraphDelta(
            removed_nodes=[{
                "node_id": "tf-module:idp_platform",
                "attributes": {
                    "node_type": NodeType.TF_MODULE.value,
                    "name": "idp_platform",
                    "tier": "platform",
                    "file": "main.tf",
                },
            }]
        )

    result = SymbolicPolicyVerifier().verify(
        graph, delta, {"role": "student"}
    )

    assert result.sat is False
    assert any(rule.startswith("R6_RBAC_PLATFORM_ISOLATION") for rule in _rule_ids(result))


def test_non_student_platform_modification_is_not_rejected_by_student_rbac():
    delta = GraphDelta(
        modified_nodes=[{
            "node_id": "tf-module:idp_platform",
            "changes": {"max_pods": {"before": 20, "after": 25}},
        }]
    )

    result = SymbolicPolicyVerifier().verify(
        nx.MultiDiGraph(), delta, {"role": "guide"}
    )

    assert result.sat is True


@pytest.mark.parametrize(
    ("security_context", "host_network", "limits", "expected_rule"),
    [
        ([{"privileged": True}], False, [{"cpu": "1", "memory": "1Gi"}], "PRIVILEGED_CONTAINER"),
        ([], True, [{"cpu": "1", "memory": "1Gi"}], "HOST_NETWORK"),
        ([], False, [{"memory": "1Gi"}], "CPU_LIMIT"),
        ([], False, [{"cpu": "1"}], "MEMORY_LIMIT"),
    ],
)
def test_container_security_invariants(
    security_context,
    host_network,
    limits,
    expected_rule,
):
    graph = nx.MultiDiGraph()
    _namespace(graph)
    workload_id = _workload(
        graph,
        security_context=security_context,
        host_network=host_network,
        limits=limits,
    )

    result = SymbolicPolicyVerifier().verify(graph, GraphDelta(), {})

    assert result.sat is False
    assert any(expected_rule in rule for rule in _rule_ids(result))
    witness = next(
        item for item in result.violations
        if expected_rule in item.details["rule_id"]
    )
    assert witness.details["file_paths"] == ["deployment.yaml"]
    assert workload_id in witness.details["node_ids"]


def test_valid_workload_passes_security_policies():
    graph = nx.MultiDiGraph()
    _namespace(graph)
    _workload(graph)

    result = SymbolicPolicyVerifier().verify(graph, GraphDelta(), {})

    assert result.sat is True
    assert result.violations == []


def test_container_security_policies_also_check_kubernetes_templates():
    graph = nx.MultiDiGraph()
    graph.add_node(
        "k8s-template:deployment.yaml.tpl",
        node_type=NodeType.K8S_TEMPLATE.value,
        resource_kind="Deployment",
        file="deployment.yaml.tpl",
        parsed_document={
            "spec": {
                "template": {
                    "spec": {
                        "containers": [{
                            "securityContext": {"privileged": True},
                            "resources": {
                                "limits": {
                                    "cpu": "500m",
                                    "memory": "512Mi",
                                }
                            },
                        }]
                    }
                }
            }
        },
    )

    result = SymbolicPolicyVerifier().verify(graph, GraphDelta(), {})

    assert result.sat is False
    witness = next(
        item for item in result.violations
        if "PRIVILEGED_CONTAINER" in item.details["rule_id"]
    )
    assert witness.details["file_paths"] == ["deployment.yaml.tpl"]


def test_unsat_result_exposes_minimal_z3_core_and_machine_readable_witness():
    graph = nx.MultiDiGraph()
    _namespace(graph)
    _tenant(graph)
    workload_id = _workload(graph, replicas=5)
    delta = GraphDelta()
    _add_workload_delta(delta, workload_id, replicas=5)
    verifier = SymbolicPolicyVerifier()

    result = verifier.verify(graph, delta, {})

    assert result.sat is False
    assert result.details["mus_minimal"] is True
    assert result.details["mus"]
    assert result.details["mus"] == [
        witness.details["rule_id"] for witness in result.violations
    ]
    assert set(result.details["mus"]).issubset(result.details["unsat_core"])
    witness = result.violations[0]
    assert witness.details["rule_id"] in verifier.witness_catalog
    assert witness.details["file_paths"] == ["deployment.yaml"]
    assert workload_id in witness.details["node_ids"]
    assert witness.details["expected_bound"] == 3
    assert witness.details["actual_value"] == 5
    assert witness.details["repair_hint"]
    assert result.to_dict()["sat"] is False
    assert result.to_dict()["violations"]
    assert result.verification_ms >= 0


def test_unsat_core_minimization_returns_a_deletion_minimal_subset():
    constraints = {
        "R1": z3.BoolVal(False),
        "R2": z3.BoolVal(False),
    }

    minimized = SymbolicPolicyVerifier._minimize_core(
        ["R1", "R2"],
        constraints,
    )

    assert len(minimized) == 1
    assert minimized[0] in constraints


def test_representative_graph_verifies_under_50ms():
    graph = nx.MultiDiGraph()
    _namespace(graph, name="tenant-a", max_pods=100)
    workload_ids = []
    for index in range(46):
        workload_ids.append(_workload(
            graph,
            name=f"api-{index}",
            namespace="tenant-a",
            replicas=1,
        ))
    for index in range(42):
        graph.add_edge(
            workload_ids[index],
            workload_ids[index + 1],
            edge_type=EdgeType.DEPENDS_ON.value,
        )

    result = SymbolicPolicyVerifier().verify(graph, GraphDelta(), {})

    assert result.sat is True
    assert result.verification_ms < 50
