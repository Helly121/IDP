from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Iterable

import hcl2
import networkx as nx
import yaml

from app.verification.models import (
    EDGE_CRITICALITY,
    EdgeType,
    GraphDelta,
    NodeType,
)


# PyYAML's default YAML 1.1 resolver interprets the GitHub Actions
# key "on" as a boolean. This loader keeps it as a string.
class _WorkflowLoader(yaml.SafeLoader):
    pass


_WorkflowLoader.yaml_implicit_resolvers = copy.deepcopy(
    yaml.SafeLoader.yaml_implicit_resolvers
)

for first_char, resolvers in list(
    _WorkflowLoader.yaml_implicit_resolvers.items()
):
    _WorkflowLoader.yaml_implicit_resolvers[first_char] = [
        (tag, regexp)
        for tag, regexp in resolvers
        if tag != "tag:yaml.org,2002:bool"
    ]


def _relative(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _add_node(
    graph: nx.MultiDiGraph,
    node_id: str,
    node_type: NodeType,
    **attributes: Any,
) -> None:
    graph.add_node(
        node_id,
        node_type=node_type.value,
        **attributes,
    )


def _add_edge(
    graph: nx.MultiDiGraph,
    source: str,
    target: str,
    edge_type: EdgeType,
    **attributes: Any,
) -> None:
    graph.add_edge(
        source,
        target,
        edge_type=edge_type.value,
        weight=EDGE_CRITICALITY[edge_type],
        **attributes,
    )


def _walk_files(root: Path | None, patterns: tuple[str, ...]) -> list[Path]:
    if root is None or not root.is_dir():
        return []

    files: set[Path] = set()

    for pattern in patterns:
        files.update(root.rglob(pattern))

    return sorted(
        (
            path for path in files
            if path.is_file()
            and ".terraform" not in path.parts
        ),
        key=lambda path: (
            path.as_posix().casefold(),
            path.as_posix(),
        ),
    )


# ---------------------------------------------------------------------
# Terraform
# ---------------------------------------------------------------------

def _terraform_value(value: Any) -> Any:
    """Convert HCL parser values into stable, comparable Python values."""
    if isinstance(value, dict):
        return {
            str(_terraform_value(key)): _terraform_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, list):
        return [_terraform_value(item) for item in value]
    if (
        isinstance(value, str)
        and len(value) >= 2
        and value.startswith('"')
        and value.endswith('"')
    ):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value[1:-1]
    return value


def _parse_terraform(root: Path | None, graph: nx.MultiDiGraph) -> None:
    if root is None or not root.exists():
        return

    for file_path in _walk_files(root, ("*.tf",)):
        try:
            with file_path.open("r", encoding="utf-8") as file:
                document = hcl2.load(file)
        except Exception as exc:
            graph.graph.setdefault("parse_errors", []).append(
                {"file": str(file_path), "error": str(exc)}
            )
            continue

        directory = file_path.parent
        relative = directory.relative_to(root).as_posix()
        module_id = f"tf-module:{directory.relative_to(root).as_posix()}"

        if module_id not in graph:
            _add_node(
                graph,
                module_id,
                NodeType.TF_MODULE,
                name=directory.name or "root",
                path=directory.relative_to(root).as_posix(),
            )

        for module_block in document.get("module", []):
            for name, config in _terraform_value(module_block).items():
                child_id = f"tf-module:{relative}#module:{name}"

                _add_node(
                    graph,
                    child_id,
                    NodeType.TF_MODULE,
                    name=name,
                    source=config.get("source"),
                    attributes=config,
                    namespace_name=config.get("namespace_name"),
                    cpu_limit=config.get("cpu_limit"),
                    memory_limit=config.get("memory_limit"),
                    max_pods=config.get("max_pods"),
                    labels=config.get("labels", {}),
                    tier=(config.get("labels", {}) or {}).get(
                        "idp.academic/tier"
                    ),
                    file=relative,
                )
                _add_edge(
                    graph, module_id, child_id, EdgeType.DEPENDS_ON
                )

        for resource_block in document.get("resource", []):
            resource_block = _terraform_value(resource_block)
            for resource_type, resources in resource_block.items():
                for name, config in resources.items():
                    module_prefix = "" if relative == "." else f"{relative}:"
                    node_id = (
                        f"tf-resource:{module_prefix}{resource_type}.{name}"
                    )

                    metadata = config.get("metadata", {})
                    if isinstance(metadata, list) and metadata:
                        metadata = metadata[0]
                    if not isinstance(metadata, dict):
                        metadata = {}

                    labels = metadata.get("labels", {})
                    if not isinstance(labels, dict):
                        labels = {}

                    spec = config.get("spec", {})
                    if isinstance(spec, list) and spec:
                        spec = spec[0]
                    if not isinstance(spec, dict):
                        spec = {}

                    hard = spec.get("hard", {})
                    if isinstance(hard, list) and hard:
                        hard = hard[0]
                    if not isinstance(hard, dict):
                        hard = {}

                    attributes = {
                        **{
                            key: value
                            for key, value in config.items()
                            if key not in {"metadata", "spec"}
                        },
                        "namespace_name": config.get(
                            "namespace_name", metadata.get("name")
                        ),
                        "cpu_limit": config.get(
                            "cpu_limit", hard.get("limits.cpu")
                        ),
                        "memory_limit": config.get(
                            "memory_limit", hard.get("limits.memory")
                        ),
                        "max_pods": config.get("max_pods", hard.get("pods")),
                        "labels": labels,
                        "tier": labels.get("idp.academic/tier"),
                        "owner": labels.get("idp.academic/owner"),
                        "file": relative,
                        "resource_type": resource_type,
                        "name": name,
                    }

                    _add_node(
                        graph, node_id, NodeType.TF_RESOURCE,
                        **attributes,
                    )
                    _add_edge(
                        graph, module_id, node_id, EdgeType.PROVISIONS
                    )

        for variable_block in document.get("variable", []):
            for name, config in _terraform_value(variable_block).items():
                module_prefix = "" if relative == "." else f"{relative}:"
                node_id = f"tf-var:{module_prefix}{name}"

                _add_node(
                    graph,
                    node_id,
                    NodeType.TF_VAR,
                    name=name,
                    **config,
                    file=relative,
                )

                _add_edge(
                    graph, module_id, node_id, EdgeType.DEPENDS_ON
                )


# ---------------------------------------------------------------------
# GitHub Actions
# ---------------------------------------------------------------------

_SECRET_PATTERN = re.compile(
    r"\bsecrets\.([A-Za-z_][A-Za-z0-9_]*)"
)


def _parse_workflows(root: Path | None, graph: nx.MultiDiGraph) -> None:
    if root is None or not root.exists():
        return

    for file_path in _walk_files(root, ("*.yml", "*.yaml")):
        try:
            content = file_path.read_text(encoding="utf-8")
            document = yaml.load(content, Loader=_WorkflowLoader) or {}
        except Exception as exc:
            graph.graph.setdefault("parse_errors", []).append(
                {"file": str(file_path), "error": str(exc)}
            )
            continue

        if not isinstance(document, dict):
            continue

        relative = _relative(file_path, root)
        workflow_name = str(document.get("name") or file_path.stem)
        workflow_id = f"ci-workflow:{relative}"

        triggers = document.get("on", {})
        jobs = document.get("jobs", {})

        _add_node(
            graph,
            workflow_id,
            NodeType.CI_WORKFLOW,
            name=workflow_name,
            triggers=triggers,
            push_paths=(
                triggers.get("push", {}).get("paths", [])
                if isinstance(triggers, dict)
                and isinstance(triggers.get("push", {}), dict)
                else []
            ),
            file=relative,
        )

        for job_name, job in sorted(
            (jobs or {}).items(), key=lambda item: str(item[0])
        ):
            if not isinstance(job, dict):
                continue

            job_id = f"ci-job:{relative}#{job_name}"
            defaults = job.get("defaults") if isinstance(job.get("defaults"), dict) else {}
            defaults_run = defaults.get("run") if isinstance(defaults.get("run"), dict) else {}
            step_wds = [
                step.get("working-directory")
                for step in (job.get("steps") or [])
                if isinstance(step, dict) and step.get("working-directory")
            ]
            all_wds = [
                str(wd)
                for wd in [job.get("working-directory"), defaults_run.get("working-directory"), *step_wds]
                if wd
            ]
            job_env = job.get("env") if isinstance(job.get("env"), dict) else {}
            env_namespace = (
                job_env.get("NAMESPACE")
                or job_env.get("KUBE_NAMESPACE")
                or job_env.get("TARGET_NAMESPACE")
                or job_env.get("DEPLOYMENT_TARGET")
            )

            _add_node(
                graph,
                job_id,
                NodeType.CI_JOB,
                name=job_name,
                working_directory=all_wds[0] if all_wds else None,
                working_directories=all_wds,
                environment=job.get("environment"),
                deployment_target=(
                    job.get("deployment_target")
                    or job.get("deployment-target")
                    or job.get("target_namespace")
                    or job.get("namespace")
                    or env_namespace
                ),
                runs_on=job.get("runs-on"),
                needs=job.get("needs", []),
                file=relative,
            )

            _add_edge(
                graph, workflow_id, job_id, EdgeType.TRIGGERS_ON
            )

            needs = job.get("needs", [])
            if isinstance(needs, str):
                needs = [needs]

            for dependency in sorted(str(item) for item in needs):
                dependency_id = f"ci-job:{relative}#{dependency}"
                _add_edge(
                    graph,
                    job_id,
                    dependency_id,
                    EdgeType.DEPENDS_ON,
                )

        # Search the entire workflow source, including run/with/env fields.
        for secret_name in sorted(set(_SECRET_PATTERN.findall(content))):
            secret_id = f"ci-secret:{secret_name}"

            _add_node(
                graph,
                secret_id,
                NodeType.CI_SECRET,
                name=secret_name,
            )
            _add_edge(
                graph, workflow_id, secret_id, EdgeType.DEPENDS_ON
            )


# ---------------------------------------------------------------------
# Kubernetes manifests and templates
# ---------------------------------------------------------------------

_TEMPLATE_PATTERN = re.compile(r"{{.*?}}", re.DOTALL)


def _load_yaml_documents(
    content: str,
    *,
    template: bool = False,
) -> tuple[list[Any], list[str]]:
    expressions: list[str] = []

    if template:
        def replace(match: re.Match) -> str:
            expressions.append(match.group(0))
            return "template_value"

        content = _TEMPLATE_PATTERN.sub(replace, content)

    documents = list(yaml.safe_load_all(content))
    return documents, expressions


def _resource_identity(document: dict[str, Any]) -> tuple[str, str]:
    metadata = document.get("metadata") or {}
    return (
        str(document.get("kind", "")),
        str(metadata.get("name", "")),
    )


def _merge_patch(
    original: dict[str, Any],
    patch: dict[str, Any],
) -> dict[str, Any]:
    """Apply a minimal recursive Kubernetes strategic-style merge."""
    result = copy.deepcopy(original)

    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge_patch(result[key], value)
        else:
            result[key] = copy.deepcopy(value)

    return result


def _collect_kustomize_resources(
    directory: Path,
    visited: set[Path] | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Resolve the repository's Kustomize resources, namespace and patches."""
    visited = visited or set()
    directory = directory.resolve()

    if directory in visited:
        return [], None
    visited.add(directory)

    kustomization_file = next(
        (
            directory / name
            for name in ("kustomization.yaml", "kustomization.yml")
            if (directory / name).is_file()
        ),
        None,
    )

    if kustomization_file is None:
        return [], None

    try:
        config = yaml.safe_load(
            kustomization_file.read_text(encoding="utf-8")
        ) or {}
    except Exception as exc:
        raise ValueError(
            f"Unable to parse Kustomize config {kustomization_file}: {exc}"
        ) from exc

    resources: list[dict[str, Any]] = []

    for resource in config.get("resources", []):
        target = (directory / str(resource)).resolve()

        if target.is_dir():
            nested, _ = _collect_kustomize_resources(target, visited)
            resources.extend(nested)
        elif target.is_file():
            try:
                docs = yaml.safe_load_all(
                    target.read_text(encoding="utf-8")
                )
                resources.extend(
                    doc for doc in docs if isinstance(doc, dict)
                )
            except Exception as exc:
                raise ValueError(
                    f"Unable to parse Kustomize resource {target}: {exc}"
                ) from exc

    namespace = config.get("namespace")

    for patch_config in config.get("patches", []):
        if not isinstance(patch_config, dict):
            continue

        patch_path = patch_config.get("path")
        if not patch_path:
            continue

        path = (directory / str(patch_path)).resolve()
        if not path.is_file():
            continue

        try:
            patch = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError(
                f"Unable to parse Kustomize patch {path}: {exc}"
            ) from exc

        if not isinstance(patch, dict):
            continue

        target = patch_config.get("target", {})
        patch_kind, patch_name = _resource_identity(patch)

        for index, resource in enumerate(resources):
            kind, name = _resource_identity(resource)

            if target:
                if target.get("kind") and target["kind"] != kind:
                    continue
                if target.get("name") and target["name"] != name:
                    continue
            elif (kind, name) != (patch_kind, patch_name):
                continue

            resources[index] = _merge_patch(resource, patch)

    for resource in resources:
        metadata = resource.setdefault("metadata", {})
        if namespace and not metadata.get("namespace"):
            metadata["namespace"] = namespace

        labels = config.get("commonLabels", {})
        if labels:
            metadata.setdefault("labels", {}).update(labels)

    return resources, namespace


def _parse_kubernetes_resource(
    document: dict[str, Any],
    graph: nx.MultiDiGraph,
    *,
    source: str,
) -> None:
    kind, name = _resource_identity(document)
    if not kind or not name:
        return

    metadata = document.get("metadata") or {}
    namespace = metadata.get("namespace")
    spec = document.get("spec") or {}

    if kind == "Namespace":
        _add_node(
            graph,
            f"k8s-namespace:{name}",
            NodeType.K8S_NAMESPACE,
            name=name,
            labels=metadata.get("labels", {}),
            file=source,
        )
        return

    if kind in {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"}:
        node_type = NodeType.K8S_WORKLOAD
    elif kind == "Service":
        node_type = NodeType.K8S_SERVICE
    else:
        return

    node_id = f"k8s:{kind.lower()}:{namespace or '_'}:{name}"

    containers: list[dict[str, Any]] = []
    pod_template = spec.get("template", {}) or {}

    if kind == "CronJob":
        pod_template = (
            spec.get("jobTemplate", {})
            .get("spec", {})
            .get("template", {})
            or {}
        )

    pod_spec = pod_template.get("spec", {}) or {}
    pod_metadata = pod_template.get("metadata", {}) or {}
    pod_labels = pod_metadata.get("labels") or metadata.get("labels", {})

    for container in pod_spec.get("containers", []) or []:
        if isinstance(container, dict):
            containers.append(container)

    ports = []
    container_port_details = []
    resource_limits = []
    security_contexts = []

    for container in containers:
        for port in container.get("ports", []) or []:
            ports.append(port.get("containerPort"))
            container_port_details.append({
                "containerPort": port.get("containerPort"),
                "name": port.get("name"),
            })

        resources = container.get("resources", {}) or {}
        resource_limits.append(resources.get("limits", {}))

        if container.get("securityContext"):
            security_contexts.append(container["securityContext"])

    attributes = {
        "name": name,
        "namespace": namespace,
        "labels": pod_labels,
        "replicas": spec.get("replicas"),
        "container_ports": ports,
        "container_port_details": container_port_details,
        "resource_limits": resource_limits,
        "security_context": security_contexts,
        "pod_security_context": pod_spec.get("securityContext", {}),
        "host_network": pod_spec.get("hostNetwork", False),
        "file": source,
        "resource_kind": kind,
    }

    if node_type == NodeType.K8S_SERVICE:
        service_ports = spec.get("ports", []) or []
        attributes.update({
            "service_type": spec.get("type"),
            "selector": spec.get("selector", {}),
            "ports": service_ports,
            "target_ports": [
                port.get("targetPort") for port in service_ports
            ],
        })

    _add_node(graph, node_id, node_type, **attributes)

    if namespace:
        namespace_id = f"k8s-namespace:{namespace}"
        _add_node(
            graph,
            namespace_id,
            NodeType.K8S_NAMESPACE,
            name=namespace,
        )
        _add_edge(
            graph, node_id, namespace_id, EdgeType.TARGETS_NS
        )


def _connect_kubernetes_services(graph: nx.MultiDiGraph) -> None:
    workloads = [
        (node_id, attrs)
        for node_id, attrs in graph.nodes(data=True)
        if attrs.get("node_type") == NodeType.K8S_WORKLOAD.value
    ]

    services = [
        (node_id, attrs)
        for node_id, attrs in graph.nodes(data=True)
        if attrs.get("node_type") == NodeType.K8S_SERVICE.value
    ]

    for service_id, service in services:
        selector = service.get("selector") or {}
        if not selector:
            continue

        for workload_id, workload in workloads:
            if service.get("namespace") != workload.get("namespace"):
                continue

            labels = workload.get("labels") or {}
            if all(labels.get(key) == value for key, value in selector.items()):
                _add_edge(
                    graph,
                    service_id,
                    workload_id,
                    EdgeType.EXPOSES_PORT,
                    ports=service.get("ports", []),
                )



def _parse_kubernetes(
    root: Path | None,
    graph: nx.MultiDiGraph,
    template_root: Path | None = None,
) -> None:
    # Resolve Kustomize overlays first. This prevents a patch from becoming
    # a second, duplicate workload node.
    kustomization_files = (
        list(root.rglob("kustomization.yaml"))
        + list(root.rglob("kustomization.yml"))
        if root is not None and root.is_dir()
        else []
    )
    kustomize_patch_files: set[Path] = set()
    for kustomization in sorted(
        kustomization_files,
        key=lambda path: (
            path.as_posix().casefold(),
            path.as_posix(),
        ),
    ):
        try:
            config = yaml.safe_load(
                kustomization.read_text(encoding="utf-8")
            ) or {}
            for patch in config.get("patches", []):
                if isinstance(patch, dict) and patch.get("path"):
                    kustomize_patch_files.add(
                        (kustomization.parent / str(patch["path"])).resolve()
                    )

            resources, _ = _collect_kustomize_resources(
                kustomization.parent
            )
            for document in resources:
                _parse_kubernetes_resource(
                    document,
                    graph,
                    source=_relative(kustomization, root),
                )
        except Exception as exc:
            graph.graph.setdefault("parse_errors", []).append({
                "file": str(kustomization),
                "error": str(exc),
            })

    # Parse standalone YAML files not already represented by a Kustomize
    # resource. The node ID makes repeated base/overlay references harmless.
    for file_path in _walk_files(root, ("*.yaml", "*.yml")):
        if file_path.name in {"kustomization.yaml", "kustomization.yml"}:
            continue
        if file_path.resolve() in kustomize_patch_files:
            continue

        try:
            documents, _ = _load_yaml_documents(
                file_path.read_text(encoding="utf-8")
            )
            for document in documents:
                if isinstance(document, dict):
                    _parse_kubernetes_resource(
                        document,
                        graph,
                        source=_relative(file_path, root),
                    )
        except Exception as exc:
            graph.graph.setdefault("parse_errors", []).append({
                "file": str(file_path),
                "error": str(exc),
            })

    # Parse Jinja templates separately and preserve their original expressions.
    template_search_root = template_root if template_root is not None else root
    for file_path in _walk_files(template_search_root, ("*.tpl",)):
        try:
            original = file_path.read_text(encoding="utf-8")
            documents, expressions = _load_yaml_documents(
                original, template=True
            )

            relative = _relative(file_path, template_search_root)
            template_id = f"k8s-template:{relative}"

            first = next(
                (doc for doc in documents if isinstance(doc, dict)),
                {},
            )

            _add_node(
                graph,
                template_id,
                NodeType.K8S_TEMPLATE,
                name=file_path.name,
                file=relative,
                resource_kind=first.get("kind"),
                original_content=original,
                template_expressions=expressions,
                parsed_document=first,
            )
        except Exception as exc:
            graph.graph.setdefault("parse_errors", []).append({
                "file": str(file_path),
                "error": str(exc),
            })

    _connect_kubernetes_services(graph)


# ---------------------------------------------------------------------
# SQLAlchemy tenant metadata
# ---------------------------------------------------------------------

def add_tenant_metadata(
    graph: nx.MultiDiGraph,
    *,
    users: Iterable[Any] = (),
    projects: Iterable[Any] = (),
    deployments: Iterable[Any] = (),
) -> nx.MultiDiGraph:
    """
    Add DB_TENANT nodes using existing User, Project and Deployment objects.

    This function does not create or require a separate Tenant database table.
    Pass loaded SQLAlchemy model objects through the keyword arguments.
    """
    projects_by_owner: dict[str, list[Any]] = {}

    for project in projects:
        owner_id = str(getattr(project, "owner_id", ""))
        projects_by_owner.setdefault(owner_id, []).append(project)

    deployments_by_project: dict[str, list[Any]] = {}

    for deployment in deployments:
        project_id = str(getattr(deployment, "project_id", ""))
        deployments_by_project.setdefault(project_id, []).append(deployment)

    for user in sorted(users, key=lambda item: str(getattr(item, "id", ""))):
        user_id = str(getattr(user, "id", ""))
        if not user_id:
            continue

        owned_projects = projects_by_owner.get(user_id, [])
        project_ids = {
            str(getattr(project, "id", "")) for project in owned_projects
        }

        replicas = []
        namespaces = []

        for project_id in sorted(project_ids):
            for deployment in deployments_by_project.get(project_id, []):
                replica_count = getattr(deployment, "replicas", None)
                if replica_count is not None:
                    replicas.append(replica_count)

                namespace = getattr(deployment, "namespace", None)
                if namespace:
                    namespaces.append(str(namespace))

        tenant_id = f"db-tenant:{user_id}"
        role = getattr(user, "role", "")
        role = getattr(role, "value", role)

        _add_node(
            graph,
            tenant_id,
            NodeType.DB_TENANT,
            user_id=user_id,
            role=str(role),
            existing_projects=len(owned_projects),
            existing_replicas=sum(replicas),
            namespaces=sorted(set(namespaces)),
        )

        for project in owned_projects:
            project_id = str(getattr(project, "id", ""))
            owner_id = str(getattr(project, "owner_id", ""))

            # Ownership is represented only where a matching infrastructure
            # resource can be identified. Do not invent resource relationships.
            service_name = getattr(project, "service_name", None)

            if service_name:
                for node_id, attrs in graph.nodes(data=True):
                    if (
                        attrs.get("node_type") == NodeType.K8S_WORKLOAD.value
                        and attrs.get("name") == service_name
                    ):
                        _add_edge(
                            graph,
                            node_id,
                            tenant_id,
                            EdgeType.OWNED_BY,
                            project_id=project_id,
                            owner_id=owner_id,
                        )

        for namespace in sorted(set(namespaces)):
            namespace_id = f"k8s-namespace:{namespace}"
            if namespace_id in graph:
                _add_edge(
                    graph,
                    tenant_id,
                    namespace_id,
                    EdgeType.OWNED_BY,
                )

    return graph


# ---------------------------------------------------------------------
# Public graph compiler
# ---------------------------------------------------------------------

def build_infrastructure_graph(
    iac_root: str | Path | None = None,
    workflows_root: str | Path | None = None,
    k8s_root: str | Path | None = None,
    *,
    users: Iterable[Any] = (),
    projects: Iterable[Any] = (),
    deployments: Iterable[Any] = (),
) -> nx.MultiDiGraph:
    """
    Compile Terraform, GitHub Actions, Kubernetes and tenant metadata
    into one deterministic typed directed multigraph.

    Roots are the directories containing Terraform files, workflow files
    and Kubernetes manifests respectively.
    """
    graph = nx.MultiDiGraph()

    iac_path = Path(iac_root) if iac_root is not None else None
    workflows_path = (
        Path(workflows_root) if workflows_root is not None else None
    )
    k8s_path = Path(k8s_root) if k8s_root is not None else None

    _parse_terraform(iac_path, graph)
    _parse_workflows(workflows_path, graph)
    _parse_kubernetes(
        k8s_path,
        graph,
        template_root=(iac_path / "templates" if iac_path is not None else None),
    )

    add_tenant_metadata(
        graph,
        users=users,
        projects=projects,
        deployments=deployments,
    )

    # Stable graph metadata makes debugging and serialization predictable.
    graph.graph["compiler"] = "UMIG"
    graph.graph["version"] = 1

    return graph


# A shorter alias for callers that prefer the name used in design documents.
build_graph = build_infrastructure_graph


class UMIGBuilder:
    """Configured facade for compiling infrastructure into a UMIG graph."""

    def __init__(
        self,
        iac_root: str | Path | None = None,
        workflows_root: str | Path | None = None,
        k8s_root: str | Path | None = None,
    ) -> None:
        self.iac_root = iac_root
        self.workflows_root = workflows_root
        self.k8s_root = k8s_root

    def build(
        self,
        *,
        users: Iterable[Any] = (),
        projects: Iterable[Any] = (),
        deployments: Iterable[Any] = (),
    ) -> nx.MultiDiGraph:
        return build_infrastructure_graph(
            iac_root=self.iac_root,
            workflows_root=self.workflows_root,
            k8s_root=self.k8s_root,
            users=users,
            projects=projects,
            deployments=deployments,
        )


def compute_graph_delta(
    G_base: nx.MultiDiGraph,
    G_staged: nx.MultiDiGraph,
) -> GraphDelta:
    delta = GraphDelta()

    def attribute_changes(
        base_attributes: dict[str, Any],
        staged_attributes: dict[str, Any],
    ) -> dict[str, dict[str, Any]]:
        changes: dict[str, dict[str, Any]] = {}
        for name in sorted(
            base_attributes.keys() | staged_attributes.keys()
        ):
            base_value = base_attributes.get(name)
            staged_value = staged_attributes.get(name)
            if (
                name not in base_attributes
                or name not in staged_attributes
                or base_value != staged_value
            ):
                changes[name] = {
                    "before": base_value,
                    "after": staged_value,
                }
        return changes

    for node_id in sorted(
        G_staged.nodes - G_base.nodes,
        key=str,
    ):
        delta.added_nodes.append({
            "node_id": node_id,
            "attributes": dict(G_staged.nodes[node_id]),
        })

    for node_id in sorted(
        G_base.nodes - G_staged.nodes,
        key=str,
    ):
        delta.removed_nodes.append({
            "node_id": node_id,
            "attributes": dict(G_base.nodes[node_id]),
        })

    for node_id in sorted(
        G_base.nodes & G_staged.nodes,
        key=str,
    ):
        changes = attribute_changes(
            dict(G_base.nodes[node_id]),
            dict(G_staged.nodes[node_id]),
        )
        if changes:
            delta.modified_nodes.append({
                "node_id": node_id,
                "changes": changes,
            })

    def get_edges(
        graph: nx.MultiDiGraph,
    ) -> dict[tuple[Any, Any, Any], dict[str, Any]]:
        return {
            (source, target, key): dict(attributes)
            for source, target, key, attributes
            in graph.edges(keys=True, data=True)
        }

    base_edges = get_edges(G_base)
    staged_edges = get_edges(G_staged)

    for edge_id in sorted(
        staged_edges.keys() - base_edges.keys(),
        key=lambda item: tuple(map(str, item)),
    ):
        delta.added_edges.append({
            "source": edge_id[0],
            "target": edge_id[1],
            "key": edge_id[2],
            "attributes": staged_edges[edge_id],
        })

    for edge_id in sorted(
        base_edges.keys() - staged_edges.keys(),
        key=lambda item: tuple(map(str, item)),
    ):
        delta.removed_edges.append({
            "source": edge_id[0],
            "target": edge_id[1],
            "key": edge_id[2],
            "attributes": base_edges[edge_id],
        })

    for edge_id in sorted(
        base_edges.keys() & staged_edges.keys(),
        key=lambda item: tuple(map(str, item)),
    ):
        changes = attribute_changes(
            base_edges[edge_id],
            staged_edges[edge_id],
        )
        if changes:
            delta.modified_edges.append({
                "source": edge_id[0],
                "target": edge_id[1],
                "key": edge_id[2],
                "changes": changes,
            })

    return delta
