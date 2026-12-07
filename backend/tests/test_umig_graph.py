from types import SimpleNamespace

import networkx as nx
import pytest

from app.core.config import Settings
from app.models.deployment import Deployment
from app.models.project import Project
from app.models.user import User, UserRole
from app.services import staging_service
from app.verification.graph_builder import (
    add_tenant_metadata,
    build_infrastructure_graph,
    compute_graph_delta,
    UMIGBuilder,
)
from app.verification.models import (
    BlastRadiusReport,
    CounterexampleWitness,
    EdgeType,
    NodeType,
    VerificationResult,
)


# ---------------------------------------------------------
# Graph compiler tests
# ---------------------------------------------------------
def test_graph_builder_returns_multidigraph(tmp_path):
    """The compiler should return a NetworkX MultiDiGraph."""
    graph = build_infrastructure_graph(
        iac_root=tmp_path / "iac",
        workflows_root=tmp_path / "workflows",
        k8s_root=tmp_path / "k8s",
    )
    assert isinstance(graph, nx.MultiDiGraph)
    assert graph.graph["compiler"] == "UMIG"
    assert graph.graph["version"] == 1


def test_graph_builder_is_deterministic(tmp_path):
    """Building the same infrastructure twice should give identical graphs."""
    iac = tmp_path / "iac"
    workflows = tmp_path / "workflows"
    k8s = tmp_path / "k8s"

    first = build_infrastructure_graph(
        iac_root=iac,
        workflows_root=workflows,
        k8s_root=k8s,
    )
    second = build_infrastructure_graph(
        iac_root=iac,
        workflows_root=workflows,
        k8s_root=k8s,
    )

    assert first.graph == second.graph
    assert list(first.nodes(data=True)) == list(second.nodes(data=True))
    assert list(first.edges(keys=True, data=True)) == list(
        second.edges(keys=True, data=True)
    )


# ---------------------------------------------------------
# Graph difference engine tests
# ---------------------------------------------------------
def test_graph_delta_detects_modified_node():
    """The delta should identify an exact node attribute change."""
    base = nx.MultiDiGraph()
    staged = nx.MultiDiGraph()

    base.add_node(
        "deployment:demo",
        node_type=NodeType.K8S_WORKLOAD.value,
        name="demo",
        replicas=1,
    )

    staged.add_node(
        "deployment:demo",
        node_type=NodeType.K8S_WORKLOAD.value,
        name="demo",
        replicas=2,
    )

    delta = compute_graph_delta(base, staged)

    assert len(delta.modified_nodes) == 1

    change = delta.modified_nodes[0]
    assert change["node_id"] == "deployment:demo"
    assert change["changes"]["replicas"] == {
        "before": 1,
        "after": 2,
    }

    assert delta.added_nodes == []
    assert delta.removed_nodes == []


def test_graph_delta_detects_added_and_removed_nodes():
    """The delta should identify newly added and removed nodes."""
    base = nx.MultiDiGraph()
    staged = nx.MultiDiGraph()

    base.add_node("resource:old", name="old")
    staged.add_node("resource:new", name="new")

    delta = compute_graph_delta(base, staged)

    assert any(
        item["node_id"] == "resource:new"
        for item in delta.added_nodes
    )

    assert any(
        item["node_id"] == "resource:old"
        for item in delta.removed_nodes
    )


# ---------------------------------------------------------
# Edge difference engine tests
# ---------------------------------------------------------
def test_graph_delta_detects_added_and_removed_edges():
    """The delta should identify newly added and removed edges."""
    base = nx.MultiDiGraph()
    staged = nx.MultiDiGraph()

    base.add_edge(
        "resource:a",
        "resource:b",
        key="depends",
        edge_type=EdgeType.DEPENDS_ON.value,
        weight=0.8,
    )

    staged.add_edge(
        "resource:a",
        "resource:c",
        key="provisions",
        edge_type=EdgeType.PROVISIONS.value,
        weight=0.9,
    )

    delta = compute_graph_delta(base, staged)

    assert len(delta.added_edges) == 1
    assert len(delta.removed_edges) == 1

    assert delta.added_edges[0]["source"] == "resource:a"
    assert delta.added_edges[0]["target"] == "resource:c"

    assert delta.removed_edges[0]["source"] == "resource:a"
    assert delta.removed_edges[0]["target"] == "resource:b"


def test_graph_delta_detects_modified_edge():
    """The delta should identify an exact edge attribute change."""
    base = nx.MultiDiGraph()
    staged = nx.MultiDiGraph()

    base.add_edge(
        "resource:a",
        "resource:b",
        key="ownership",
        edge_type=EdgeType.OWNED_BY.value,
        weight=0.8,
    )

    staged.add_edge(
        "resource:a",
        "resource:b",
        key="ownership",
        edge_type=EdgeType.OWNED_BY.value,
        weight=0.5,
    )

    delta = compute_graph_delta(base, staged)

    assert len(delta.modified_edges) == 1

    change = delta.modified_edges[0]
    assert change["changes"]["weight"] == {
        "before": 0.8,
        "after": 0.5,
    }


# ---------------------------------------------------------
# Tenant metadata tests
# ---------------------------------------------------------
def test_add_tenant_metadata_creates_tenant_and_relationships():
    """Tenant metadata should create tenant nodes and ownership edges."""
    graph = nx.MultiDiGraph()

    graph.add_node(
        "k8s-workload:demo",
        node_type=NodeType.K8S_WORKLOAD.value,
        name="demo",
    )

    graph.add_node(
        "k8s-namespace:demo",
        node_type=NodeType.K8S_NAMESPACE.value,
        name="demo",
    )

    user = SimpleNamespace(
        id="u1",
        role="STUDENT",
    )

    project = SimpleNamespace(
        id="p1",
        owner_id="u1",
        service_name="demo",
    )

    deployment = SimpleNamespace(
        id="d1",
        project_id="p1",
        replicas=2,
        namespace="demo",
    )

    add_tenant_metadata(
        graph,
        users=[user],
        projects=[project],
        deployments=[deployment],
    )

    tenant_id = "db-tenant:u1"

    # Check that the tenant node was created.
    assert tenant_id in graph.nodes

    tenant = graph.nodes[tenant_id]
    assert tenant["node_type"] == NodeType.DB_TENANT.value
    assert tenant["user_id"] == "u1"
    assert tenant["role"] == "STUDENT"
    assert tenant["existing_projects"] == 1
    assert tenant["existing_replicas"] == 2
    assert "demo" in tenant["namespaces"]

    # Check workload -> tenant ownership relationship.
    assert graph.has_edge("k8s-workload:demo", tenant_id)

    # Check tenant -> namespace ownership relationship.
    assert graph.has_edge(tenant_id, "k8s-namespace:demo")

    # Check ownership edge types and weights.
    for source, target, data in graph.edges(data=True):
        if data.get("edge_type") == EdgeType.OWNED_BY.value:
            assert data["weight"] == 0.5


def test_add_tenant_metadata_accepts_sqlalchemy_models():
    graph = nx.MultiDiGraph()
    graph.add_node(
        "k8s-workload:demo",
        node_type=NodeType.K8S_WORKLOAD.value,
        name="demo",
    )
    graph.add_node(
        "k8s-namespace:demo",
        node_type=NodeType.K8S_NAMESPACE.value,
        name="demo",
    )

    user = User(
        id="u-model",
        email="student@example.test",
        role=UserRole.STUDENT,
    )
    project = Project(
        id="p-model",
        owner_id=user.id,
        service_name="demo",
        language="python",
    )
    deployment = Deployment(
        id="d-model",
        project_id=project.id,
        replicas=3,
        namespace="demo",
    )

    add_tenant_metadata(
        graph,
        users=[user],
        projects=[project],
        deployments=[deployment],
    )

    tenant = graph.nodes["db-tenant:u-model"]
    assert tenant["role"] == UserRole.STUDENT.value
    assert tenant["existing_projects"] == 1
    assert tenant["existing_replicas"] == 3
    assert graph.has_edge("k8s-workload:demo", "db-tenant:u-model")


# ---------------------------------------------------------
# Source parser and snapshot tests
# ---------------------------------------------------------
def test_terraform_parser_extracts_modules_resources_variables_and_limits(
    tmp_path,
):
    iac = tmp_path / "iac"
    iac.mkdir()
    (iac / "main.tf").write_text(
        '''
module "network" {
  source = "./modules/network"
  namespace_name = "demo"
  max_pods = 12
  labels = {
    "idp.academic/tier" = "student"
  }
}

variable "region" {
  type = string
  default = "us-west-2"
}

resource "kubernetes_resource_quota" "demo" {
  metadata {
    name = "demo"
    labels = {
      "idp.academic/tier" = "student"
      "idp.academic/owner" = "u1"
    }
  }
  spec {
    hard = {
      "limits.cpu" = "2"
      "limits.memory" = "4Gi"
      pods = 20
    }
  }
}
''',
        encoding="utf-8",
    )
    ignored = iac / ".terraform" / "cache" / "ignored.tf"
    ignored.parent.mkdir(parents=True)
    ignored.write_text(
        'resource "null_resource" "ignored" {}',
        encoding="utf-8",
    )

    graph = UMIGBuilder(iac_root=iac).build()

    assert "tf-module:." in graph
    assert "tf-module:.#module:network" in graph
    assert "tf-var:region" in graph
    assert "tf-resource:kubernetes_resource_quota.demo" in graph
    assert "tf-resource:null_resource.ignored" not in graph

    quota = graph.nodes["tf-resource:kubernetes_resource_quota.demo"]
    module = graph.nodes["tf-module:.#module:network"]
    assert module["namespace_name"] == "demo"
    assert module["max_pods"] == 12
    assert module["tier"] == "student"
    assert quota["namespace_name"] == "demo"
    assert quota["cpu_limit"] == "2"
    assert quota["memory_limit"] == "4Gi"
    assert quota["max_pods"] == 20
    assert quota["tier"] == "student"
    assert quota["owner"] == "u1"
    assert quota["labels"]["idp.academic/tier"] == "student"
    assert graph.nodes["tf-var:region"]["default"] == "us-west-2"
    assert graph.graph.get("parse_errors", []) == []


def test_graph_delta_reports_only_max_pods_change(tmp_path):
    hcl_template = '''
resource "kubernetes_resource_quota" "demo" {
  metadata {
    name = "demo"
  }
  spec {
    hard = {
      pods = __PODS__
    }
  }
}
'''
    base_iac = tmp_path / "base" / "iac"
    staged_iac = tmp_path / "staged" / "iac"
    base_iac.mkdir(parents=True)
    staged_iac.mkdir(parents=True)
    (base_iac / "quota.tf").write_text(
        hcl_template.replace("__PODS__", "10"),
        encoding="utf-8",
    )
    (staged_iac / "quota.tf").write_text(
        hcl_template.replace("__PODS__", "20"),
        encoding="utf-8",
    )

    base_graph = build_infrastructure_graph(iac_root=base_iac)
    staged_graph = build_infrastructure_graph(iac_root=staged_iac)
    delta = compute_graph_delta(base_graph, staged_graph)

    assert delta.added_nodes == []
    assert delta.removed_nodes == []
    assert len(delta.modified_nodes) == 1
    change = delta.modified_nodes[0]
    assert change["node_id"] == "tf-resource:kubernetes_resource_quota.demo"
    assert change["changes"] == {
        "max_pods": {"before": 10, "after": 20},
    }


def test_terraform_resources_in_nested_modules_do_not_collide(tmp_path):
    iac = tmp_path / "iac"
    nested_module = iac / "modules" / "child"
    nested_module.mkdir(parents=True)
    resource = 'resource "null_resource" "same" {}\n'
    (iac / "main.tf").write_text(resource, encoding="utf-8")
    (nested_module / "main.tf").write_text(resource, encoding="utf-8")

    graph = build_infrastructure_graph(iac_root=iac)

    assert "tf-resource:null_resource.same" in graph
    assert "tf-resource:modules/child:null_resource.same" in graph


def test_workflow_parser_extracts_jobs_dependencies_triggers_and_secrets(
    tmp_path,
):
    workflows = tmp_path / "workflows"
    nested = workflows / "nested"
    nested.mkdir(parents=True)
    (nested / "deploy.yml").write_text(
        """
name: Deploy
on:
  push:
    paths:
      - "src/**"
jobs:
  build:
    runs-on: ubuntu-latest
    working-directory: ./src
    environment: staging
    steps:
      - run: echo "${{ secrets.DEPLOY_TOKEN }}"
  deploy:
    deployment_target: idp-platform
    needs: build
""",
        encoding="utf-8",
    )

    graph = build_infrastructure_graph(workflows_root=workflows)
    workflow_id = "ci-workflow:nested/deploy.yml"
    build_id = f"ci-job:nested/deploy.yml#build"
    deploy_id = f"ci-job:nested/deploy.yml#deploy"

    assert workflow_id in graph
    assert graph.nodes[workflow_id]["push_paths"] == ["src/**"]
    assert graph.nodes[build_id]["working_directory"] == "./src"
    assert graph.nodes[build_id]["environment"] == "staging"
    assert graph.nodes[deploy_id]["deployment_target"] == "idp-platform"
    assert f"ci-secret:DEPLOY_TOKEN" in graph
    assert graph.has_edge(workflow_id, build_id)
    assert graph[workflow_id][build_id][0]["edge_type"] == EdgeType.TRIGGERS_ON.value
    assert graph.has_edge(deploy_id, build_id)
    assert graph[deploy_id][build_id][0]["edge_type"] == EdgeType.DEPENDS_ON.value


def test_kubernetes_parser_extracts_namespaces_workloads_services_and_security(
    tmp_path,
):
    k8s = tmp_path / "k8s"
    k8s.mkdir()
    (k8s / "namespace.yaml").write_text(
        """
apiVersion: v1
kind: Namespace
metadata:
  name: demo
""",
        encoding="utf-8",
    )
    (k8s / "deployment.yaml").write_text(
        """
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
  namespace: demo
spec:
  replicas: 3
  template:
    metadata:
      labels:
        app: web
    spec:
      securityContext:
        runAsNonRoot: true
      hostNetwork: true
      containers:
        - name: web
          ports:
            - containerPort: 8080
          securityContext:
            allowPrivilegeEscalation: false
          resources:
            limits:
              cpu: "500m"
              memory: "128Mi"
""",
        encoding="utf-8",
    )
    (k8s / "service.yaml").write_text(
        """
apiVersion: v1
kind: Service
metadata:
  name: web
  namespace: demo
spec:
  selector:
    app: web
  ports:
    - port: 80
      targetPort: 8080
""",
        encoding="utf-8",
    )

    graph = build_infrastructure_graph(k8s_root=k8s)
    workload_id = "k8s:deployment:demo:web"
    service_id = "k8s:service:demo:web"
    namespace_id = "k8s-namespace:demo"

    assert graph.nodes[namespace_id]["node_type"] == NodeType.K8S_NAMESPACE.value
    workload = graph.nodes[workload_id]
    assert workload["replicas"] == 3
    assert workload["namespace"] == "demo"
    assert workload["container_ports"] == [8080]
    assert workload["resource_limits"] == [
        {"cpu": "500m", "memory": "128Mi"}
    ]
    assert workload["security_context"] == [
        {"allowPrivilegeEscalation": False}
    ]
    assert workload["pod_security_context"] == {"runAsNonRoot": True}
    assert workload["host_network"] is True
    assert graph.has_edge(workload_id, namespace_id)
    assert graph.nodes[service_id]["target_ports"] == [8080]
    assert graph.has_edge(service_id, workload_id)
    exposed_edge = graph.get_edge_data(service_id, workload_id)
    assert exposed_edge[0]["edge_type"] == EdgeType.EXPOSES_PORT.value


def test_kustomize_patch_is_not_parsed_as_a_standalone_workload(tmp_path):
    k8s = tmp_path / "k8s"
    base = k8s / "base"
    overlay = k8s / "overlays" / "dev"
    base.mkdir(parents=True)
    overlay.mkdir(parents=True)
    (base / "deployment.yaml").write_text(
        """
apiVersion: apps/v1
kind: Deployment
metadata:
  name: api
spec:
  replicas: 1
  template:
    metadata:
      labels:
        app: api
    spec:
      containers:
        - name: api
          ports:
            - containerPort: 8000
          resources:
            limits:
              cpu: "500m"
              memory: "512Mi"
""",
        encoding="utf-8",
    )
    (base / "kustomization.yaml").write_text(
        "resources:\n  - deployment.yaml\n",
        encoding="utf-8",
    )
    (overlay / "kustomization.yaml").write_text(
        """
resources:
  - ../../base
namespace: demo
patches:
  - path: replica-patch.yaml
    target:
      kind: Deployment
      name: api
""",
        encoding="utf-8",
    )
    (overlay / "replica-patch.yaml").write_text(
        """
apiVersion: apps/v1
kind: Deployment
metadata:
  name: api
spec:
  replicas: 2
""",
        encoding="utf-8",
    )

    graph = build_infrastructure_graph(k8s_root=k8s)

    assert graph.nodes["k8s:deployment:_:api"]["replicas"] == 1
    assert graph.nodes["k8s:deployment:demo:api"]["replicas"] == 2
    assert not any(
        attrs.get("file") == "overlays/dev/replica-patch.yaml"
        for _, attrs in graph.nodes(data=True)
    )


def test_kubernetes_templates_preserve_jinja_expressions(tmp_path):
    iac = tmp_path / "iac"
    templates = iac / "templates"
    templates.mkdir(parents=True)
    template_text = """
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {{ .Values.name }}
spec:
  replicas: {{ .Values.replicas }}
"""
    (templates / "deployment.yaml.tpl").write_text(
        template_text,
        encoding="utf-8",
    )

    graph = build_infrastructure_graph(iac_root=iac)

    template = graph.nodes["k8s-template:deployment.yaml.tpl"]
    assert template["node_type"] == NodeType.K8S_TEMPLATE.value
    assert template["original_content"] == template_text
    assert template["resource_kind"] == "Deployment"
    assert template["template_expressions"] == [
        "{{ .Values.name }}",
        "{{ .Values.replicas }}",
    ]


def test_invalid_kustomize_yaml_is_reported(tmp_path):
    k8s = tmp_path / "k8s"
    k8s.mkdir()
    (k8s / "kustomization.yaml").write_text(
        "resources: [\n",
        encoding="utf-8",
    )

    graph = build_infrastructure_graph(k8s_root=k8s)

    errors = graph.graph.get("parse_errors", [])
    assert len(errors) == 1
    assert errors[0]["file"].endswith("kustomization.yaml")


def test_kubernetes_replica_delta_does_not_change_other_nodes(tmp_path):
    base_k8s = tmp_path / "base-k8s"
    staged_k8s = tmp_path / "staged-k8s"
    base_k8s.mkdir()
    staged_k8s.mkdir()
    manifest = """
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
  namespace: demo
spec:
  replicas: {replicas}
  template:
    spec:
      containers:
        - name: web
          image: example/web
"""
    (base_k8s / "deployment.yaml").write_text(
        manifest.format(replicas=1),
        encoding="utf-8",
    )
    (staged_k8s / "deployment.yaml").write_text(
        manifest.format(replicas=2),
        encoding="utf-8",
    )

    base_graph = build_infrastructure_graph(k8s_root=base_k8s)
    staged_graph = build_infrastructure_graph(k8s_root=staged_k8s)
    delta = compute_graph_delta(base_graph, staged_graph)

    assert delta.added_nodes == []
    assert delta.removed_nodes == []
    assert len(delta.modified_nodes) == 1
    assert delta.modified_nodes[0]["node_id"] == "k8s:deployment:demo:web"
    assert delta.modified_nodes[0]["changes"] == {
        "replicas": {"before": 1, "after": 2},
    }


def test_graph_delta_output_is_deterministic_for_different_insertion_orders():
    base_first = nx.MultiDiGraph()
    staged_first = nx.MultiDiGraph()
    base_second = nx.MultiDiGraph()
    staged_second = nx.MultiDiGraph()

    for graph in (base_first, base_second):
        graph.add_node("z", value=0)
        graph.add_node("a", value=0)
    staged_first.add_node("b", value=1)
    staged_first.add_node("c", value=2)
    staged_second.add_node("c", value=2)
    staged_second.add_node("b", value=1)

    assert compute_graph_delta(base_first, staged_first).to_dict() == (
        compute_graph_delta(base_second, staged_second).to_dict()
    )


def test_effective_roots_resolve_baseline_and_staged_paths(
    monkeypatch,
    tmp_path,
):
    from app.mcp_servers import terraform_server, workflow_server

    baseline = {
        "iac_root": tmp_path / "base-iac",
        "workflows_root": tmp_path / "base-workflows",
        "k8s_root": tmp_path / "base-k8s",
    }
    staged_k8s = tmp_path / "staged-k8s"

    monkeypatch.setattr(
        terraform_server,
        "_get_iac_root",
        lambda: baseline["iac_root"],
    )
    monkeypatch.setattr(
        workflow_server,
        "_get_workflows_root",
        lambda: baseline["workflows_root"],
    )
    monkeypatch.setattr(
        Settings,
        "resolve_k8s_dir",
        lambda self: baseline["k8s_root"],
    )
    monkeypatch.setattr(
        staging_service,
        "get_staged_iac_root",
        lambda session_id: None,
    )
    monkeypatch.setattr(
        staging_service,
        "get_staged_workflows_root",
        lambda session_id: None,
    )
    monkeypatch.setattr(
        staging_service,
        "get_staged_k8s_root",
        lambda session_id: staged_k8s,
    )

    roots = staging_service.resolve_effective_roots("session")

    assert roots["baseline"] == baseline
    assert roots["staged"] == {
        **baseline,
        "k8s_root": staged_k8s,
    }


def test_k8s_staging_copies_base_and_rejects_path_traversal(
    monkeypatch,
    tmp_path,
):
    staging_root = tmp_path / "staging"
    real_k8s = tmp_path / "real-k8s"
    real_k8s.mkdir()
    (real_k8s / "base.yaml").write_text("kind: ConfigMap\n", encoding="utf-8")
    monkeypatch.setattr(
        staging_service,
        "get_staging_root",
        lambda: staging_root,
    )

    staged_file = staging_service.stage_k8s_file(
        "session",
        "manifests/proposal.yaml",
        "kind: Deployment\n",
        real_k8s_root=real_k8s,
    )

    assert staged_file.read_text(encoding="utf-8") == "kind: Deployment\n"
    assert (staging_root / "session" / "k8s" / "base.yaml").is_file()
    assert staging_service.has_staged_k8s("session")
    assert staging_service.get_staged_k8s_root("session") == (
        staging_root / "session" / "k8s"
    ).resolve()

    with pytest.raises(PermissionError):
        staging_service.stage_k8s_file(
            "session",
            "../escape.yaml",
            "kind: Secret\n",
        )


def test_verification_models_serialize_to_dicts():
    witness = CounterexampleWitness(
        description="A public service exposes a restricted workload",
        trace=["service:web", "workload:api"],
    )
    result = VerificationResult(
        passed=False,
        summary="Policy violation",
        checks={"network_isolation": False},
        counterexamples=[witness],
    )
    blast_radius = BlastRadiusReport(
        changed_nodes=["workload:api"],
        affected_nodes=["service:web"],
        risk_score=0.75,
    )

    assert result.to_dict()["counterexamples"] == [witness.to_dict()]
    assert blast_radius.to_dict()["affected_nodes"] == ["service:web"]
