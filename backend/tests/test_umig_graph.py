"""
Unit and integration tests for Issue #16:
Unified Multi-plane Infrastructure Graph (UMIG) Compiler & Structural Graph Diff Engine.
"""

import shutil
import uuid
from pathlib import Path

import networkx as nx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.core.config import settings
from app.core.database import Base
from app.models.deployment import DatabaseType, Deployment, DeploymentStatus
from app.models.project import Project
from app.models.user import User, UserRole
from app.services import staging_service
from app.verification import (
    EDGE_WEIGHTS,
    EdgeType,
    GraphDelta,
    NodeType,
    UMIGBuilder,
    compute_graph_delta,
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _graph_signature(g: nx.MultiDiGraph) -> tuple[list, list]:
    nodes = sorted((str(n), sorted(d.items())) for n, d in g.nodes(data=True))
    edges = sorted(
        (str(u), str(v), str(k), sorted(d.items()))
        for u, v, k, d in g.edges(keys=True, data=True)
    )
    return nodes, edges


# ── Enums & Weights ───────────────────────────────────────────────

def test_edge_weights_bounds():
    for et in EdgeType:
        w = EDGE_WEIGHTS[et]
        assert 0 < w <= 1.0
        assert et.weight == w

    assert EdgeType.PROVISIONS.weight == 0.9
    assert EdgeType.TARGETS_NS.weight == 0.85
    assert EdgeType.EXPOSES_PORT.weight == 0.75
    assert EdgeType.TRIGGERS_ON.weight == 0.65
    assert EdgeType.DEPENDS_ON.weight == 0.8
    assert EdgeType.OWNED_BY.weight == 0.5


# ── Real Repository Graph Build ───────────────────────────────────

def test_build_real_repository_graph():
    root = _repo_root()
    graph = UMIGBuilder.build(
        iac_root=root / "iac",
        workflows_root=root / ".github" / "workflows",
        k8s_root=root / "k8s",
    )

    node_types = {d.get("node_type") for _, d in graph.nodes(data=True)}
    assert NodeType.TF_MODULE in node_types
    assert NodeType.TF_RESOURCE in node_types
    assert NodeType.TF_VAR in node_types
    assert NodeType.K8S_NAMESPACE in node_types
    assert NodeType.K8S_WORKLOAD in node_types
    assert NodeType.K8S_SERVICE in node_types
    assert NodeType.K8S_TEMPLATE in node_types
    assert NodeType.CI_WORKFLOW in node_types
    assert NodeType.CI_JOB in node_types
    assert NodeType.CI_SECRET in node_types

    # Verify cross-plane linkage:
    # TF module -> K8S_NAMESPACE <- K8S_WORKLOAD <- K8S_SERVICE
    assert graph.has_edge("tf_module:environments/dev:idp_platform", "k8s_namespace:idp-platform")
    assert graph.has_edge("k8s_workload:base/deployment.yaml:idp-backend", "k8s_namespace:idp-platform")
    assert graph.has_edge("k8s_service:base/service.yaml:idp-backend-svc", "k8s_namespace:idp-platform")
    assert graph.has_edge(
        "k8s_service:base/service.yaml:idp-backend-svc",
        "k8s_workload:base/deployment.yaml:idp-backend",
    )
    assert graph.has_edge(
        "ci_workflow:terraform.yml",
        "tf_module:environments/dev:student_demo",
    )
    assert graph.has_edge(
        "ci_workflow:ci-cd.yml",
        "k8s_workload:base/deployment.yaml:idp-backend",
    )


# ── Terraform HCL Parsing ─────────────────────────────────────────

def test_terraform_hcl_parsing_and_skip_dot_terraform(tmp_path):
    iac = tmp_path / "iac"
    env = iac / "environments" / "dev"
    mod = iac / "modules" / "k8s-namespace"
    dot_tf = iac / ".terraform" / "modules"
    env.mkdir(parents=True)
    mod.mkdir(parents=True)
    dot_tf.mkdir(parents=True)

    (env / "main.tf").write_text(
        """
module "student_demo" {
  source         = "../../modules/k8s-namespace"
  namespace_name = "idp-student-demo"
  environment    = "dev"
  cpu_limit      = "2"
  memory_limit   = "4Gi"
  max_pods       = "10"

  labels = {
    "idp.academic/tier"  = "student"
    "idp.academic/owner" = "alice"
  }
}
""",
        encoding="utf-8",
    )
    (mod / "main.tf").write_text(
        """
resource "kubernetes_namespace" "this" {
  metadata {
    name = var.namespace_name
  }
}
""",
        encoding="utf-8",
    )
    (mod / "variables.tf").write_text(
        """
variable "max_pods" {
  type    = string
  default = "20"
}
""",
        encoding="utf-8",
    )
    # Must be ignored
    (dot_tf / "ignored.tf").write_text(
        'resource "null_resource" "ignored" {}\n',
        encoding="utf-8",
    )

    graph = UMIGBuilder.build(iac_root=iac)

    mod_id = "tf_module:environments/dev:student_demo"
    assert graph.has_node(mod_id)
    mod_attrs = graph.nodes[mod_id]
    assert mod_attrs["node_type"] == NodeType.TF_MODULE
    assert mod_attrs["namespace_name"] == "idp-student-demo"
    assert mod_attrs["cpu_limit"] == "2"
    assert mod_attrs["memory_limit"] == "4Gi"
    assert mod_attrs["max_pods"] == 10
    assert mod_attrs["labels"]["idp.academic/tier"] == "student"
    assert mod_attrs["labels"]["idp.academic/owner"] == "alice"

    res_id = "tf_resource:modules/k8s-namespace:kubernetes_namespace.this"
    assert graph.has_node(res_id)
    assert graph.nodes[res_id]["node_type"] == NodeType.TF_RESOURCE

    var_id = "tf_var:modules/k8s-namespace:max_pods"
    assert graph.has_node(var_id)
    assert graph.nodes[var_id]["node_type"] == NodeType.TF_VAR
    assert graph.nodes[var_id]["default"] == 20

    assert not any("ignored" in nid for nid in graph.nodes())
    assert graph.has_edge(mod_id, res_id)
    assert graph.has_edge(mod_id, "k8s_namespace:idp-student-demo")


# ── GitHub Actions Workflow Parsing ───────────────────────────────

def test_workflow_job_edges_and_secrets_extraction(tmp_path):
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "deploy.yml").write_text(
        """
name: Deploy Pipeline
on:
  push:
    branches: ["main"]
    paths:
      - "iac/**"
      - "k8s/**"
jobs:
  lint:
    runs-on: ubuntu-latest
    defaults:
      run:
        working-directory: iac/environments/dev
    steps:
      - run: terraform validate
  apply:
    runs-on: ubuntu-latest
    needs: lint
    environment: production
    env:
      KUBECONFIG_DATA: ${{ secrets.KUBECONFIG_DATA }}
    steps:
      - working-directory: k8s/overlays/dev
        run: echo "${{ secrets.DEPLOY_TOKEN }}"
""",
        encoding="utf-8",
    )

    graph = UMIGBuilder.build(workflows_root=wf_dir)

    wf_id = "ci_workflow:deploy.yml"
    lint_id = "ci_job:deploy.yml:lint"
    apply_id = "ci_job:deploy.yml:apply"

    assert graph.nodes[wf_id]["node_type"] == NodeType.CI_WORKFLOW
    assert graph.nodes[wf_id]["push_paths"] == ["iac/**", "k8s/**"]

    assert graph.nodes[lint_id]["working_directory"] == "iac/environments/dev"
    assert graph.nodes[apply_id]["environment"] == "production"
    assert graph.nodes[apply_id]["working_directory"] == "k8s/overlays/dev"
    assert graph.nodes[apply_id]["secrets"] == ["DEPLOY_TOKEN", "KUBECONFIG_DATA"]

    assert graph.has_node("ci_secret:KUBECONFIG_DATA")
    assert graph.has_node("ci_secret:DEPLOY_TOKEN")

    wf_to_apply = graph.get_edge_data(wf_id, apply_id, key=EdgeType.TRIGGERS_ON.value)
    assert wf_to_apply["weight"] == 0.65

    apply_to_lint = graph.get_edge_data(
        apply_id, lint_id, key=f"{EdgeType.DEPENDS_ON.value}:lint"
    )
    assert apply_to_lint["weight"] == 0.8

    apply_to_secret = graph.get_edge_data(
        apply_id,
        "ci_secret:KUBECONFIG_DATA",
        key=f"{EdgeType.DEPENDS_ON.value}:secret:KUBECONFIG_DATA",
    )
    assert apply_to_secret["weight"] == 0.8


# ── Kubernetes Manifests & Jinja Templates ────────────────────────

def test_kubernetes_workload_service_security_context_and_templates(tmp_path):
    k8s_dir = tmp_path / "k8s"
    k8s_dir.mkdir()
    (k8s_dir / "deployment.yaml").write_text(
        """
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web-api
  namespace: student-ns
  labels:
    app: web-api
spec:
  replicas: 3
  selector:
    matchLabels:
      app: web-api
  template:
    metadata:
      labels:
        app: web-api
    spec:
      securityContext:
        runAsNonRoot: true
        runAsUser: 1000
      containers:
        - name: web-api
          image: ghcr.io/academic-idp/web-api:v1
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
          ports:
            - containerPort: 8080
          resources:
            limits:
              cpu: "500m"
              memory: "256Mi"
""",
        encoding="utf-8",
    )
    (k8s_dir / "service.yaml").write_text(
        """
apiVersion: v1
kind: Service
metadata:
  name: web-api-svc
  namespace: student-ns
spec:
  type: ClusterIP
  selector:
    app: web-api
  ports:
    - port: 80
      targetPort: 8080
""",
        encoding="utf-8",
    )

    iac_dir = tmp_path / "iac"
    tpl_dir = iac_dir / "templates"
    tpl_dir.mkdir(parents=True)
    (tpl_dir / "deployment.yaml.tpl").write_text(
        """
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {{ service_name }}
spec:
  replicas: {{ replicas }}
  template:
    spec:
      containers:
        - name: {{ service_name }}
          ports:
            - containerPort: {{ port | default(8000) }}
          resources:
            limits:
              cpu: "500m"
              memory: "512Mi"
""",
        encoding="utf-8",
    )

    graph = UMIGBuilder.build(iac_root=iac_dir, k8s_root=k8s_dir)

    wl_id = "k8s_workload:deployment.yaml:web-api"
    svc_id = "k8s_service:service.yaml:web-api-svc"
    tpl_id = "k8s_template:templates/deployment.yaml.tpl"

    wl = graph.nodes[wl_id]
    assert wl["node_type"] == NodeType.K8S_WORKLOAD
    assert wl["namespace"] == "student-ns"
    assert wl["replicas"] == 3
    assert wl["container_ports"] == [8080]
    assert wl["resource_limits"] == {"web-api": {"cpu": "500m", "memory": "256Mi"}}
    assert wl["security_context"]["pod"]["runAsNonRoot"] is True
    assert wl["security_context"]["containers"]["web-api"]["allowPrivilegeEscalation"] is False

    svc = graph.nodes[svc_id]
    assert svc["node_type"] == NodeType.K8S_SERVICE
    assert svc["target_ports"] == [8080]
    assert graph.has_edge(svc_id, wl_id)
    assert graph.get_edge_data(
        svc_id, wl_id, key=f"{EdgeType.EXPOSES_PORT.value}:{wl_id}"
    )["weight"] == 0.75

    tpl = graph.nodes[tpl_id]
    assert tpl["node_type"] == NodeType.K8S_TEMPLATE
    assert tpl["kind"] == "Deployment"
    assert tpl["container_ports"] == [8000]
    assert set(["service_name", "replicas", "port"]).issubset(set(tpl["placeholders"]))


# ── SQLAlchemy Tenant Metadata Integration ────────────────────────

@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with factory() as session:
        yield session

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.mark.asyncio
async def test_sqlalchemy_tenant_metadata_integration(db_session, tmp_path):
    student = User(
        email="demo-student@univ.edu",
        role=UserRole.STUDENT,
        hashed_password="h",
    )
    db_session.add(student)
    await db_session.flush()

    proj1 = Project(
        service_name="svc-a",
        owner_id=student.id,
        language="python",
        framework="fastapi",
    )
    proj2 = Project(
        service_name="svc-b",
        owner_id=student.id,
        language="node",
        framework="express",
    )
    db_session.add_all([proj1, proj2])
    await db_session.flush()

    dep1 = Deployment(
        project_id=proj1.id,
        replicas=2,
        db_type=DatabaseType.POSTGRES,
        status=DeploymentStatus.RUNNING,
        namespace="idp-student-demo",
    )
    dep2 = Deployment(
        project_id=proj2.id,
        replicas=3,
        db_type=DatabaseType.NONE,
        status=DeploymentStatus.PENDING,
        namespace="idp-student-demo",
    )
    db_session.add_all([dep1, dep2])
    await db_session.commit()

    root = _repo_root()
    graph = await UMIGBuilder.build_with_db(
        db=db_session,
        iac_root=root / "iac",
        workflows_root=root / ".github" / "workflows",
        k8s_root=root / "k8s",
    )

    tenant_id = f"db_tenant:{student.id}"
    assert graph.has_node(tenant_id)
    tenant = graph.nodes[tenant_id]
    assert tenant["node_type"] == NodeType.DB_TENANT
    assert tenant["user_id"] == str(student.id)
    assert tenant["role"] == "student"
    assert tenant["existing_projects"] == 2
    assert tenant["existing_replicas"] == 5

    # Linked via OWNED_BY to matching namespace and TF module
    assert graph.has_edge("k8s_namespace:idp-student-demo", tenant_id)
    assert graph.has_edge("tf_module:environments/dev:student_demo", tenant_id)
    edge_data = graph.get_edge_data(
        "k8s_namespace:idp-student-demo",
        tenant_id,
        key=f"{EdgeType.OWNED_BY.value}:{tenant_id}",
    )
    assert edge_data["weight"] == 0.5


# ── Structural Graph Diff Engine & Staging Integration ────────────

def test_graph_delta_added_removed_modified_nodes_and_edges():
    g_base = nx.MultiDiGraph()
    g_base.add_node("n1", node_type=NodeType.K8S_WORKLOAD, replicas=1)
    g_base.add_node("n_removed", node_type=NodeType.CI_SECRET, name="OLD_SECRET")
    g_base.add_node("ns", node_type=NodeType.K8S_NAMESPACE, name="dev")
    g_base.add_edge("n1", "ns", key="targets_ns", edge_type=EdgeType.TARGETS_NS, weight=0.85)
    g_base.add_edge("n1", "n_removed", key="depends_on", edge_type=EdgeType.DEPENDS_ON, weight=0.8)

    g_staged = nx.MultiDiGraph()
    g_staged.add_node("n1", node_type=NodeType.K8S_WORKLOAD, replicas=4)
    g_staged.add_node("n_added", node_type=NodeType.CI_SECRET, name="NEW_SECRET")
    g_staged.add_node("ns", node_type=NodeType.K8S_NAMESPACE, name="dev")
    g_staged.add_edge("n1", "ns", key="targets_ns", edge_type=EdgeType.TARGETS_NS, weight=0.95)
    g_staged.add_edge("n1", "n_added", key="depends_on", edge_type=EdgeType.DEPENDS_ON, weight=0.8)

    delta: GraphDelta = compute_graph_delta(g_base, g_staged)

    assert list(delta.added_nodes.keys()) == ["n_added"]
    assert list(delta.removed_nodes.keys()) == ["n_removed"]
    assert list(delta.modified_nodes.keys()) == ["n1"]
    assert delta.modified_nodes["n1"][0].model_dump() == {
        "attribute": "replicas",
        "before": 1,
        "after": 4,
    }

    assert len(delta.added_edges) == 1
    assert delta.added_edges[0]["target"] == "n_added"
    assert len(delta.removed_edges) == 1
    assert delta.removed_edges[0]["target"] == "n_removed"
    assert len(delta.modified_edges) == 1
    assert delta.modified_edges[0]["changes"] == [
        {"attribute": "weight", "before": 0.85, "after": 0.95}
    ]


def test_staged_max_pods_and_k8s_replicas_deltas(tmp_path, monkeypatch):
    staging_dir = tmp_path / "staging"
    monkeypatch.setattr(settings, "STAGING_ROOT", str(staging_dir))

    root = _repo_root()
    real_iac = root / "iac"
    real_wf = root / ".github" / "workflows"
    real_k8s = root / "k8s"

    session_id = uuid.uuid4()
    try:
        # Stage max_pods change 10 -> 20 in student_demo
        staging_service.stage_terraform_patch(
            session_id=session_id,
            file_path="environments/dev/main.tf",
            old_string='max_pods     = "10"',
            new_string='max_pods     = "20"',
            real_iac_root=real_iac,
        )

        # Stage replicas change 1 -> 5 in k8s/base/deployment.yaml
        base_deploy = (real_k8s / "base" / "deployment.yaml").read_text(encoding="utf-8")
        staging_service.stage_k8s_manifest(
            session_id=session_id,
            manifest_path="base/deployment.yaml",
            content=base_deploy.replace("replicas: 1", "replicas: 5", 1),
            real_k8s_root=real_k8s,
        )

        roots = staging_service.resolve_effective_roots(
            session_id=session_id,
            real_iac_root=real_iac,
            real_workflows_root=real_wf,
            real_k8s_root=real_k8s,
        )

        g_base = UMIGBuilder.build(
            iac_root=roots["baseline"]["iac"],
            workflows_root=roots["baseline"]["workflows"],
            k8s_root=roots["baseline"]["k8s"],
        )
        g_staged = UMIGBuilder.build(
            iac_root=roots["staged"]["iac"],
            workflows_root=roots["staged"]["workflows"],
            k8s_root=roots["staged"]["k8s"],
        )

        delta = compute_graph_delta(g_base, g_staged)
        assert not delta.added_nodes
        assert not delta.removed_nodes

        # Only student_demo module, its namespace, and idp-backend workload should change
        assert set(delta.modified_nodes.keys()) == {
            "tf_module:environments/dev:student_demo",
            "k8s_namespace:idp-student-demo",
            "k8s_workload:base/deployment.yaml:idp-backend",
        }
        assert [d.model_dump() for d in delta.modified_nodes["tf_module:environments/dev:student_demo"]] == [
            {"attribute": "max_pods", "before": 10, "after": 20}
        ]
        assert [d.model_dump() for d in delta.modified_nodes["k8s_workload:base/deployment.yaml:idp-backend"]] == [
            {"attribute": "replicas", "before": 1, "after": 5}
        ]
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def test_deterministic_graph_and_diff_output(tmp_path):
    root = _repo_root()
    g1 = UMIGBuilder.build(
        iac_root=root / "iac",
        workflows_root=root / ".github" / "workflows",
        k8s_root=root / "k8s",
    )
    g2 = UMIGBuilder.build(
        iac_root=root / "iac",
        workflows_root=root / ".github" / "workflows",
        k8s_root=root / "k8s",
    )

    assert _graph_signature(g1) == _graph_signature(g2)
    assert compute_graph_delta(g1, g2).is_empty is True


def test_k8s_staging_read_write_and_traversal_guard(tmp_path, monkeypatch):
    staging_dir = tmp_path / "staging"
    monkeypatch.setattr(settings, "STAGING_ROOT", str(staging_dir))

    base_k8s = tmp_path / "base_k8s"
    base_k8s.mkdir()
    (base_k8s / "deploy.yaml").write_text("kind: Deployment\n", encoding="utf-8")

    sid = uuid.uuid4()
    try:
        # Before staging: reads baseline
        assert staging_service.read_staged_k8s_manifest(sid, "deploy.yaml", real_k8s_root=base_k8s) == "kind: Deployment\n"

        # Stage change
        staging_service.stage_k8s_manifest(
            sid,
            "deploy.yaml",
            "kind: Deployment\nspec:\n  replicas: 3\n",
            real_k8s_root=base_k8s,
        )
        assert staging_service.has_staged_k8s(sid) is True
        assert "replicas: 3" in staging_service.read_staged_k8s_manifest(
            sid, "deploy.yaml", real_k8s_root=base_k8s
        )

        # Path traversal rejected
        with pytest.raises(PermissionError):
            staging_service.stage_k8s_manifest(sid, "../escape.yaml", "bad", real_k8s_root=base_k8s)
        with pytest.raises(PermissionError):
            staging_service.read_staged_k8s_manifest(sid, "../escape.yaml", real_k8s_root=base_k8s)
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)
