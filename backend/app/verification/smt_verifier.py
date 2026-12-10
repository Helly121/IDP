"""Z3-backed policy verification for staged infrastructure graphs."""

from __future__ import annotations

import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import networkx as nx
import z3

from app.mcp_servers.policy_server import (
    GUIDE_MAX_REPLICAS,
    STUDENT_MAX_REPLICAS,
)
from app.verification.models import (
    CounterexampleWitness,
    EdgeType,
    GraphDelta,
    NodeType,
    VerificationResult,
)


_PLATFORM_NAMESPACE = "idp-platform"
_SYSTEM_NAMESPACES = {
    "default",
    "kube-node-lease",
    "kube-public",
    "kube-system",
}


def _role_value(value: Any) -> str:
    value = getattr(value, "value", value)
    return str(value or "").lower()


def _user_value(user_context: Any, key: str, default: Any = None) -> Any:
    if isinstance(user_context, dict):
        return user_context.get(key, default)
    return getattr(user_context, key, default)


def _paths(*values: Any) -> list[str]:
    found: set[str] = set()
    for value in values:
        if isinstance(value, str) and value:
            found.add(value.replace("\\", "/"))
        elif isinstance(value, (list, tuple, set)):
            found.update(
                str(item).replace("\\", "/")
                for item in value
                if isinstance(item, str) and item
            )
    return sorted(found)


def _safe_int(value: Any) -> int | None:
    try:
        if isinstance(value, bool):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _node_type(attributes: dict[str, Any]) -> str:
    return str(attributes.get("node_type", ""))


def _changed_node_records(delta: GraphDelta) -> list[tuple[str, dict[str, Any]]]:
    records: list[tuple[str, dict[str, Any]]] = []
    for item in delta.added_nodes:
        records.append((str(item.get("node_id", "")), dict(item.get("attributes", {}))))
    for item in delta.removed_nodes:
        records.append((str(item.get("node_id", "")), dict(item.get("attributes", {}))))
    for item in delta.modified_nodes:
        attributes: dict[str, Any] = {"node_type": item.get("node_type")}
        for name, change in item.get("changes", {}).items():
            if isinstance(change, dict):
                attributes[name] = change.get("after")
        records.append((str(item.get("node_id", "")), attributes))
    return records


class SymbolicPolicyVerifier:
    """Verify staged UMIG graph state and return deterministic Z3 witnesses."""

    def __init__(self) -> None:
        self.witness_catalog: dict[str, dict[str, Any]] = {}

    def verify(
        self,
        G_staged: nx.MultiDiGraph,
        delta: GraphDelta,
        user_context: Any,
    ) -> VerificationResult:
        started = time.perf_counter()
        solver = z3.Solver()
        solver.set(unsat_core=True)
        tracked: dict[str, z3.BoolRef] = {}
        self.witness_catalog = {}

        def add(
            rule_id: str,
            condition: z3.BoolRef,
            *,
            description: str,
            file_paths: list[str] | None = None,
            node_ids: list[str] | None = None,
            expected_bound: Any = None,
            actual_value: Any = None,
            repair_hint: str,
        ) -> None:
            identifier = rule_id
            suffix = 2
            while identifier in tracked:
                identifier = f"{rule_id}_{suffix}"
                suffix += 1

            metadata = {
                "rule_id": identifier,
                "file_paths": sorted(set(file_paths or [])),
                "node_ids": sorted(set(node_ids or [])),
                "expected_bound": expected_bound,
                "actual_value": actual_value,
                "repair_hint": repair_hint,
                "description": description,
            }
            tracked[identifier] = condition
            self.witness_catalog[identifier] = metadata
            solver.assert_and_track(condition, z3.Bool(identifier))

        nodes = sorted(
            G_staged.nodes(data=True),
            key=lambda item: str(item[0]),
        )
        node_attrs = {str(node_id): attrs for node_id, attrs in nodes}
        tenant_nodes = [
            (str(node_id), attrs)
            for node_id, attrs in nodes
            if _node_type(attrs) == NodeType.DB_TENANT.value
        ]

        context_role = _role_value(_user_value(user_context, "role"))
        context_user_id = _user_value(user_context, "user_id")
        if context_user_id is None:
            context_user = _user_value(
                user_context,
                "user",
                user_context,
            )
            context_user_id = getattr(context_user, "id", None)
            if context_role == "":
                context_role = _role_value(getattr(context_user, "role", ""))
        context_existing = _safe_int(
            _user_value(user_context, "existing_replicas")
        )

        if not tenant_nodes and (context_role or context_existing is not None):
            tenant_nodes = [
                (
                    f"db-tenant:{context_user_id or 'context'}",
                    {
                        "role": context_role,
                        "user_id": str(context_user_id or ""),
                        "existing_replicas": context_existing or 0,
                    },
                )
            ]

        tenant_by_id = {node_id: attrs for node_id, attrs in tenant_nodes}
        workload_delta: dict[str, int] = {}
        workload_delta_files: dict[str, list[str]] = {}
        for item in delta.added_nodes:
            attrs = item.get("attributes", {})
            if _node_type(attrs) == NodeType.K8S_WORKLOAD.value:
                node_id = str(item.get("node_id", ""))
                replicas = _safe_int(attrs.get("replicas"))
                workload_delta[node_id] = (
                    1 if replicas is None else replicas
                )
                workload_delta_files[node_id] = _paths(attrs.get("file"))
        for item in delta.removed_nodes:
            attrs = item.get("attributes", {})
            if _node_type(attrs) == NodeType.K8S_WORKLOAD.value:
                node_id = str(item.get("node_id", ""))
                replicas = _safe_int(attrs.get("replicas"))
                workload_delta[node_id] = -(
                    1 if replicas is None else replicas
                )
                workload_delta_files[node_id] = _paths(attrs.get("file"))
        for item in delta.modified_nodes:
            node_id = str(item.get("node_id", ""))
            changes = item.get("changes", {})
            replica_change = changes.get("replicas")
            if isinstance(replica_change, dict):
                before = _safe_int(replica_change.get("before"))
                after = _safe_int(replica_change.get("after"))
                if before is not None and after is not None:
                    workload_delta[node_id] = after - before

        workload_tenants: dict[str, set[str]] = {}
        for source, target, attributes in G_staged.edges(data=True):
            if attributes.get("edge_type") == EdgeType.OWNED_BY.value:
                if str(target) in tenant_by_id:
                    workload_tenants.setdefault(str(source), set()).add(str(target))
        for edge in delta.removed_edges:
            if (
                edge.get("attributes", {}).get("edge_type")
                == EdgeType.OWNED_BY.value
                and str(edge.get("target", "")) in tenant_by_id
            ):
                workload_tenants.setdefault(
                    str(edge.get("source", "")), set()
                ).add(str(edge["target"]))

        approved_bound = _safe_int(
            _user_value(user_context, "approved_max_replicas")
        )
        if approved_bound is None:
            approved_bound = _safe_int(
                _user_value(user_context, "approved_replicas")
            )
        escalation_approved = (
            _user_value(user_context, "approved_quota_escalation", False)
            or _user_value(user_context, "quota_escalation_approved", False)
            or approved_bound is not None
        )
        if not escalation_approved:
            approved_bound = None

        for tenant_id, tenant in tenant_nodes:
            role = _role_value(tenant.get("role"))
            if tenant_id.startswith("db-tenant:") and context_role and (
                context_user_id is not None
                and str(tenant.get("user_id", "")) == str(context_user_id)
            ):
                role = context_role
            limit = (
                STUDENT_MAX_REPLICAS
                if role == "student"
                else GUIDE_MAX_REPLICAS
                if role == "guide"
                else None
            )
            if limit is None:
                continue
            if approved_bound is not None:
                limit = max(limit, approved_bound)

            existing = _safe_int(tenant.get("existing_replicas"))
            if existing is None:
                existing = context_existing or 0
            change_total = 0
            changed_workloads: list[str] = []
            changed_files: list[str] = []
            for workload_id, change in sorted(workload_delta.items()):
                owners = workload_tenants.get(workload_id, set())
                if owners and tenant_id not in owners:
                    continue
                if not owners and context_user_id is not None:
                    workload = node_attrs.get(workload_id, {})
                    owner = str(
                        (workload.get("labels") or {}).get(
                            "idp.academic/owner", ""
                        )
                    )
                    if owner and owner not in {
                        str(context_user_id),
                        str(_user_value(user_context, "owner", "")),
                    }:
                        continue
                change_total += change
                changed_workloads.append(workload_id)
                changed_files.extend(workload_delta_files.get(workload_id, []))
                changed_files.extend(
                    _paths(node_attrs.get(workload_id, {}).get("file"))
                )

            actual = existing + change_total
            quota_condition = (
                z3.IntVal(actual) <= z3.IntVal(limit)
                if change_total > 0
                else z3.BoolVal(True)
            )
            add(
                "R1_TENANT_REPLICA_QUOTA",
                quota_condition,
                description=(
                    f"{role.title()} tenant replica total is {actual}; maximum is {limit}."
                    if change_total > 0
                    else f"{role.title()} proposal adds no new replicas ({change_total}); quota check preserved."
                ),
                file_paths=changed_files,
                node_ids=[tenant_id, *changed_workloads],
                expected_bound=limit,
                actual_value=actual,
                repair_hint=(
                    "Reduce staged replicas to fit the tenant quota or obtain "
                    "and record an approved quota escalation."
                ),
            )

        # Terraform namespace definitions and pod ceilings are sourced from
        # parsed module/resource attributes in the staged graph.
        terraform_namespaces: dict[str, tuple[int | None, str, str]] = {}
        for node_id, attrs in nodes:
            if _node_type(attrs) not in {
                NodeType.TF_MODULE.value,
                NodeType.TF_RESOURCE.value,
            }:
                continue
            name = attrs.get("namespace_name")
            resource_type = str(attrs.get("resource_type", ""))
            if not name and resource_type == "kubernetes_namespace":
                name = attrs.get("name")
            if not name and resource_type == "kubernetes_resource_quota":
                name = attrs.get("name")
                if isinstance(name, str) and name.endswith("-quota"):
                    name = name[: -len("-quota")]
            if not isinstance(name, str) or not name:
                continue
            ceiling = _safe_int(attrs.get("max_pods"))
            previous = terraform_namespaces.get(name)
            if previous is None or (
                ceiling is not None
                and (previous[0] is None or ceiling < previous[0])
            ):
                terraform_namespaces[name] = (
                    ceiling,
                    str(node_id),
                    str(attrs.get("file", "")),
                )

        approved_namespaces = set(_SYSTEM_NAMESPACES)
        supplied_namespaces = _user_value(
            user_context, "approved_system_namespaces", ()
        ) or ()
        approved_namespaces.update(str(name) for name in supplied_namespaces)
        known_namespaces = set(terraform_namespaces) | approved_namespaces

        workloads = [
            (str(node_id), attrs)
            for node_id, attrs in nodes
            if _node_type(attrs) == NodeType.K8S_WORKLOAD.value
        ]
        namespace_workloads: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for node_id, attrs in workloads:
            namespace = attrs.get("namespace") or "default"
            namespace = str(namespace)
            namespace_workloads.setdefault(namespace, []).append((node_id, attrs))

            if namespace not in known_namespaces:
                add(
                    f"R3_NAMESPACE_EXISTS:{node_id}",
                    z3.BoolVal(False),
                    description=f"Workload references undefined namespace '{namespace}'.",
                    file_paths=_paths(attrs.get("file")),
                    node_ids=[node_id],
                    expected_bound=sorted(known_namespaces),
                    actual_value=namespace,
                    repair_hint=(
                        "Define the namespace in Terraform or explicitly approve "
                        "it as a system namespace."
                    ),
                )

        for node_id, attrs in nodes:
            if _node_type(attrs) != NodeType.K8S_SERVICE.value:
                continue
            namespace = str(attrs.get("namespace") or "default")
            if namespace not in known_namespaces:
                add(
                    f"R3_NAMESPACE_EXISTS:{node_id}",
                    z3.BoolVal(False),
                    description=f"Service references undefined namespace '{namespace}'.",
                    file_paths=_paths(attrs.get("file")),
                    node_ids=[node_id],
                    expected_bound=sorted(known_namespaces),
                    actual_value=namespace,
                    repair_hint=(
                        "Define the namespace in Terraform or explicitly approve "
                        "it as a system namespace."
                    ),
                )

        for node_id, attrs in nodes:
            if _node_type(attrs) != NodeType.CI_JOB.value:
                continue
            target = attrs.get("deployment_target") or attrs.get("namespace")
            if target and str(target) not in known_namespaces:
                add(
                    f"R3_CI_DEPLOYMENT_NAMESPACE:{node_id}",
                    z3.BoolVal(False),
                    description=f"CI job targets undefined namespace '{target}'.",
                    file_paths=_paths(attrs.get("file")),
                    node_ids=[node_id],
                    expected_bound=sorted(known_namespaces),
                    actual_value=str(target),
                    repair_hint=(
                        "Set the CI deployment target to a Terraform-defined or "
                        "explicitly approved namespace."
                    ),
                )

        for namespace, namespace_nodes in sorted(namespace_workloads.items()):
            if namespace not in terraform_namespaces:
                continue
            ceiling, quota_node, quota_file = terraform_namespaces[namespace]
            actual = sum(
                _safe_int(attrs.get("replicas"))
                if _safe_int(attrs.get("replicas")) is not None
                else 1
                for _, attrs in namespace_nodes
            )
            if ceiling is None:
                add(
                    f"R2_NAMESPACE_POD_CEILING:{namespace}",
                    z3.BoolVal(False),
                    description=f"Terraform namespace '{namespace}' has no explicit max_pods ceiling.",
                    file_paths=_paths(
                        quota_file,
                        [attrs.get("file") for _, attrs in namespace_nodes],
                    ),
                    node_ids=[quota_node, *(item[0] for item in namespace_nodes)],
                    expected_bound="explicit Terraform max_pods",
                    actual_value=actual,
                    repair_hint="Configure max_pods for this Terraform namespace.",
                )
            else:
                add(
                    f"R2_NAMESPACE_POD_CEILING:{namespace}",
                    z3.IntVal(actual) <= z3.IntVal(ceiling),
                    description=f"Namespace '{namespace}' uses {actual} pods; maximum is {ceiling}.",
                    file_paths=_paths(
                        quota_file,
                        [attrs.get("file") for _, attrs in namespace_nodes],
                    ),
                    node_ids=[quota_node, *(item[0] for item in namespace_nodes)],
                    expected_bound=ceiling,
                    actual_value=actual,
                    repair_hint=(
                        "Reduce workload replicas or increase the Terraform "
                        "max_pods quota through an authorized change."
                    ),
                )

        services = [
            (str(node_id), attrs)
            for node_id, attrs in nodes
            if _node_type(attrs) == NodeType.K8S_SERVICE.value
        ]
        edge_workloads: dict[str, set[str]] = {}
        for source, target, attrs in G_staged.edges(data=True):
            if attrs.get("edge_type") == EdgeType.EXPOSES_PORT.value:
                edge_workloads.setdefault(str(source), set()).add(str(target))

        for service_id, service in services:
            namespace = str(service.get("namespace") or "default")
            selected = edge_workloads.get(service_id, set())
            selector = service.get("selector") or {}
            if not selected and selector:
                selected = {
                    workload_id
                    for workload_id, workload in workloads
                    if str(workload.get("namespace") or "default") == namespace
                    and all(
                        (workload.get("labels") or {}).get(key) == value
                        for key, value in selector.items()
                    )
                }
            service_ports = service.get("ports") or []
            for workload_id in sorted(selected):
                workload = node_attrs.get(workload_id)
                if workload is None:
                    continue
                available_ports = set(workload.get("container_ports") or [])
                for container_port in workload.get("container_port_details", []) or []:
                    if isinstance(container_port, dict):
                        if container_port.get("containerPort") is not None:
                            available_ports.add(container_port["containerPort"])
                        if container_port.get("name"):
                            available_ports.add(container_port["name"])
                for port_index, port in enumerate(service_ports):
                    if not isinstance(port, dict):
                        continue
                    target = port.get("targetPort")
                    if target is None:
                        target = port.get("port")
                    if target is None:
                        continue
                    if isinstance(target, str):
                        try:
                            target = int(target)
                        except ValueError:
                            pass
                    add(
                        f"R4_PORT_PARITY:{service_id}:{workload_id}:{port_index}",
                        z3.BoolVal(target in available_ports),
                        description=(
                            f"Service targetPort {target} does not match a "
                            f"containerPort on workload '{workload_id}'."
                            if target not in available_ports
                            else f"Service and workload ports match for '{workload_id}'."
                        ),
                        file_paths=_paths(
                            service.get("file"),
                            workload.get("file"),
                        ),
                        node_ids=[service_id, workload_id],
                        expected_bound=sorted(map(str, available_ports)),
                        actual_value=target,
                        repair_hint=(
                            "Make the Service targetPort match a declared "
                            "containerPort or named container port."
                        ),
                    )

        repository_root_value = _user_value(user_context, "repository_root")
        repository_root = (
            Path(repository_root_value).resolve()
            if repository_root_value
            else None
        )
        for node_id, attrs in nodes:
            if _node_type(attrs) != NodeType.CI_JOB.value:
                continue
            raw_wds = attrs.get("working_directories")
            working_directories = (
                [str(wd) for wd in raw_wds if wd]
                if isinstance(raw_wds, (list, tuple)) and raw_wds
                else ([str(attrs["working_directory"])] if attrs.get("working_directory") else [])
            )
            if not working_directories or repository_root is None:
                continue
            for wd_index, working_directory in enumerate(working_directories):
                candidate = (repository_root / working_directory).resolve()
                try:
                    candidate.relative_to(repository_root)
                    valid_directory = candidate.is_dir()
                except ValueError:
                    valid_directory = False
                suffix = f":{wd_index}" if wd_index > 0 else ""
                add(
                    f"R5_CI_WORKING_DIRECTORY:{node_id}{suffix}",
                    z3.BoolVal(valid_directory),
                    description=(
                        f"CI working directory '{working_directory}' does not exist "
                        "inside the repository."
                        if not valid_directory
                        else f"CI working directory '{working_directory}' exists."
                    ),
                    file_paths=_paths(attrs.get("file")),
                    node_ids=[node_id],
                    expected_bound="existing directory inside repository root",
                    actual_value=working_directory,
                    repair_hint="Set working-directory to an existing repository directory.",
                )

        role = context_role or (
            _role_value(tenant_nodes[0][1].get("role"))
            if tenant_nodes
            else ""
        )
        if role == "student":
            changed = _changed_node_records(delta)
            platform_changes: list[tuple[str, dict[str, Any]]] = []
            for node_id, attrs in changed:
                labels = attrs.get("labels") or {}
                tier = attrs.get("tier") or labels.get("idp.academic/tier")
                names = " ".join(
                    str(value)
                    for value in (
                        node_id,
                        attrs.get("name"),
                        attrs.get("namespace_name"),
                    )
                ).lower()
                if (
                    str(tier).lower() == "platform"
                    or "idp_platform" in names
                    or _PLATFORM_NAMESPACE in names
                ):
                    platform_changes.append((node_id, attrs))
            for item in delta.added_edges + delta.removed_edges + delta.modified_edges:
                source = str(item.get("source", ""))
                target = str(item.get("target", ""))
                platform_endpoints = [
                    endpoint
                    for endpoint in (source, target)
                    if "idp_platform" in endpoint.lower()
                    or _PLATFORM_NAMESPACE in endpoint.lower()
                ]
                for endpoint in platform_endpoints:
                    platform_changes.append(
                        (
                            f"{source}->{target}",
                            {
                                "file": node_attrs.get(endpoint, {}).get("file")
                            },
                        )
                    )
            add(
                "R6_RBAC_PLATFORM_ISOLATION",
                z3.BoolVal(not platform_changes),
                description=(
                    "Student changes platform-tier infrastructure."
                    if platform_changes
                    else "Student changes are isolated from platform infrastructure."
                ),
                file_paths=_paths(
                    [
                        attrs.get("file")
                        or node_attrs.get(node_id, {}).get("file")
                        for node_id, attrs in platform_changes
                    ]
                ),
                node_ids=[node_id for node_id, _ in platform_changes],
                expected_bound="no student changes to idp_platform",
                actual_value=[node_id for node_id, _ in platform_changes],
                repair_hint=(
                    "Do not modify or delete platform-tier infrastructure; "
                    "request an authorized guide/admin change."
                ),
            )

        security_workloads = list(workloads)
        template_kinds = {
            "Deployment",
            "StatefulSet",
            "DaemonSet",
            "Job",
            "CronJob",
        }
        for node_id, attributes in nodes:
            if (
                _node_type(attributes) != NodeType.K8S_TEMPLATE.value
                or attributes.get("resource_kind") not in template_kinds
            ):
                continue
            document = attributes.get("parsed_document") or {}
            spec = document.get("spec") or {}
            pod_template = spec.get("template") or {}
            if attributes.get("resource_kind") == "CronJob":
                pod_template = (
                    spec.get("jobTemplate", {})
                    .get("spec", {})
                    .get("template", {})
                    or {}
                )
            pod_spec = pod_template.get("spec") or {}
            containers = [
                container
                for container in pod_spec.get("containers", []) or []
                if isinstance(container, dict)
            ]
            security_workloads.append(
                (
                    str(node_id),
                    {
                        "file": attributes.get("file"),
                        "security_context": [
                            container["securityContext"]
                            for container in containers
                            if container.get("securityContext")
                        ],
                        "host_network": pod_spec.get("hostNetwork", False),
                        "resource_limits": [
                            (container.get("resources") or {}).get("limits", {})
                            for container in containers
                        ],
                    },
                )
            )

        for workload_id, workload in security_workloads:
            security_contexts = workload.get("security_context") or []
            if isinstance(security_contexts, dict):
                security_contexts = [security_contexts]
            privileged = any(
                isinstance(context, dict) and context.get("privileged") is True
                for context in security_contexts
            )
            host_network = workload.get("host_network") is True
            limits = workload.get("resource_limits") or []
            if isinstance(limits, dict):
                limits = [limits]
            has_cpu = bool(limits) and all(
                isinstance(item, dict) and item.get("cpu") not in (None, "")
                for item in limits
            )
            has_memory = bool(limits) and all(
                isinstance(item, dict) and item.get("memory") not in (None, "")
                for item in limits
            )
            for rule_suffix, valid, expected, actual, hint in (
                (
                    "PRIVILEGED_CONTAINER",
                    not privileged,
                    "privileged=false",
                    privileged,
                    "Set securityContext.privileged to false or remove it.",
                ),
                (
                    "HOST_NETWORK",
                    not host_network,
                    "hostNetwork=false",
                    host_network,
                    "Disable host networking for this workload.",
                ),
                (
                    "CPU_LIMIT",
                    has_cpu,
                    "explicit CPU limit",
                    limits,
                    "Set resources.limits.cpu for every workload container.",
                ),
                (
                    "MEMORY_LIMIT",
                    has_memory,
                    "explicit memory limit",
                    limits,
                    "Set resources.limits.memory for every workload container.",
                ),
            ):
                add(
                    f"R7_{rule_suffix}:{workload_id}",
                    z3.BoolVal(valid),
                    description=(
                        f"Workload '{workload_id}' violates {rule_suffix.lower().replace('_', ' ')}."
                        if not valid
                        else f"Workload '{workload_id}' satisfies {rule_suffix.lower().replace('_', ' ')}."
                    ),
                    file_paths=_paths(workload.get("file")),
                    node_ids=[workload_id],
                    expected_bound=expected,
                    actual_value=actual,
                    repair_hint=hint,
                )

        invalid_path_records = []
        for node_id, attrs in _changed_node_records(delta):
            file_path = attrs.get("file")
            if not isinstance(file_path, str) or not file_path:
                continue
            posix_path = PurePosixPath(file_path.replace("\\", "/"))
            windows_path = PureWindowsPath(file_path)
            if (
                posix_path.is_absolute()
                or windows_path.is_absolute()
                or windows_path.drive
                or ".." in posix_path.parts
                or "\x00" in file_path
            ):
                invalid_path_records.append((node_id, file_path))
        if delta.added_nodes or delta.modified_nodes:
            add(
                "R5_STAGED_INFRASTRUCTURE_PATHS",
                z3.BoolVal(not invalid_path_records),
                description=(
                    "Staged infrastructure contains paths that escape their allowed root."
                    if invalid_path_records
                    else "Changed infrastructure paths are relative and contained."
                ),
                file_paths=_paths([item[1] for item in invalid_path_records]),
                node_ids=[item[0] for item in invalid_path_records],
                expected_bound="relative path without parent traversal",
                actual_value=[item[1] for item in invalid_path_records],
                repair_hint=(
                    "Keep staged paths relative to their infrastructure root and "
                    "remove parent-directory traversal."
                ),
            )

        checked = solver.check()
        elapsed_ms = (time.perf_counter() - started) * 1000
        checks = {
            rule_id: z3.is_true(z3.simplify(condition))
            for rule_id, condition in tracked.items()
        }
        if checked == z3.sat:
            return VerificationResult(
                passed=True,
                summary="All formal policy constraints passed.",
                checks=checks,
                details={
                    "unsat_core": [],
                    "mus": [],
                    "mus_minimal": True,
                },
                verification_ms=elapsed_ms,
            )
        if checked == z3.unknown:
            raise RuntimeError(f"Z3 could not decide policy constraints: {solver.reason_unknown()}")

        core_ids = sorted(str(literal) for literal in solver.unsat_core())
        mus_ids = self._minimize_core(core_ids, tracked)
        elapsed_ms = (time.perf_counter() - started) * 1000
        witnesses = [
            CounterexampleWitness(
                description=self.witness_catalog[rule_id]["description"],
                trace=[
                    *self.witness_catalog[rule_id]["file_paths"],
                    *self.witness_catalog[rule_id]["node_ids"],
                ],
                details=dict(self.witness_catalog[rule_id]),
            )
            for rule_id in mus_ids
        ]
        for rule_id in mus_ids:
            checks[rule_id] = False
        return VerificationResult(
            passed=False,
            summary=f"Policy verification failed with {len(witnesses)} minimal counterexample(s).",
            checks=checks,
            counterexamples=witnesses,
            details={
                "unsat_core": core_ids,
                "mus": mus_ids,
                "mus_minimal": True,
            },
            verification_ms=elapsed_ms,
        )

    @staticmethod
    def _minimize_core(
        core_ids: list[str],
        constraints: dict[str, z3.BoolRef],
    ) -> list[str]:
        """Return a deterministic deletion-minimal subset of a Z3 unsat core."""
        candidate = sorted(core_ids)
        for rule_id in list(candidate):
            trial = [item for item in candidate if item != rule_id]
            if not trial:
                continue
            minimizer = z3.Solver()
            minimizer.add(*(constraints[item] for item in trial))
            if minimizer.check() == z3.unsat:
                candidate = trial
        return candidate


__all__ = ["SymbolicPolicyVerifier"]
