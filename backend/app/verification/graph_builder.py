"""
Deterministic AST-to-Graph Compiler (UMIGBuilder) & Structural Graph Diff Engine.

Compiles Terraform HCL (iac/), GitHub Actions YAML (.github/workflows/),
Kubernetes manifests/templates (k8s/, iac/templates/*.tpl), and SQLAlchemy
tenant metadata into a typed, weighted directed multigraph:

    G = (V, E, tau, omega)

And computes structural deltas between baseline and staged graphs:

    Delta G = G_staged (-) G_base
"""

from __future__ import annotations

from functools import lru_cache
import io
import logging
import re
from pathlib import Path
from typing import Any, Iterable

import hcl2
import networkx as nx
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.project import Project
from app.models.user import User
from app.verification.models import (
    AttributeDiff,
    EdgeType,
    GraphDelta,
    NodeType,
)

logger = logging.getLogger(__name__)

_SECRET_REF_RE = re.compile(r"\$\{\{\s*secrets\.([A-Za-z0-9_]+)\s*\}\}")
_JINJA_EXPR_RE = re.compile(r"\{\{\s*(.*?)\s*\}\}")
_JINJA_DEFAULT_RE = re.compile(r"default\(\s*(['\"]?)([^)'\"]+)\1\s*\)")
_JINJA_STMT_RE = re.compile(r"\{%-?.*?-?%\}", re.DOTALL)
_JINJA_COMMENT_RE = re.compile(r"\{#.*?#\}", re.DOTALL)

_WORKLOAD_KINDS = {
    "Deployment",
    "StatefulSet",
    "DaemonSet",
    "Job",
    "CronJob",
    "Pod",
}


# ── Normalization Helpers ─────────────────────────────────────────

@lru_cache(maxsize=256)
def _parse_hcl_text_cached(raw_text: str) -> Any:
    """Deterministic content-addressed HCL2 parser cache for unchanged .tf files."""
    raw_ast = hcl2.load(io.StringIO(raw_text))
    return _unquote_hcl(raw_ast)


def _unquote_hcl(value: Any) -> Any:
    """Strip outer double quotes emitted by python-hcl2 v8+ and remove AST metadata keys."""
    if isinstance(value, str):
        if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
            return value[1:-1]
        return value
    if isinstance(value, list):
        return [_unquote_hcl(item) for item in value]
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if k in ("__is_block__", "__comments__"):
                continue
            clean_key = _unquote_hcl(k)
            cleaned[clean_key] = _unquote_hcl(v)
        return cleaned
    return value


def _to_int_if_numeric(value: Any) -> Any:
    """Convert numeric strings (e.g. '10') to int for deterministic comparison."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped)
    return value


def _sanitize_jinja_yaml(raw_text: str) -> tuple[str, list[str]]:
    """
    Pre-strip Jinja2 statements/comments and replace {{ ... }} expressions
    with valid YAML values so yaml.safe_load_all() can parse .tpl files cleanly.
    Returns (sanitized_yaml, sorted_placeholder_names).
    """
    placeholders: set[str] = set()

    text = _JINJA_COMMENT_RE.sub("", raw_text)
    text = _JINJA_STMT_RE.sub("", text)

    def _replace_expr(match: re.Match[str]) -> str:
        expr = match.group(1).strip()
        var_name = expr.split("|")[0].strip().split()[0].strip()
        if var_name:
            placeholders.add(var_name)

        default_match = _JINJA_DEFAULT_RE.search(expr)
        if default_match:
            return default_match.group(2)

        return "__jinja__"

    sanitized = _JINJA_EXPR_RE.sub(_replace_expr, text)
    return sanitized, sorted(placeholders)


def _extract_secrets_from_obj(obj: Any) -> list[str]:
    """Recursively find all ${{ secrets.NAME }} references in a YAML structure."""
    found: set[str] = set()

    def _walk(item: Any) -> None:
        if isinstance(item, str):
            for m in _SECRET_REF_RE.finditer(item):
                found.add(m.group(1))
        elif isinstance(item, dict):
            for k, v in item.items():
                _walk(k)
                _walk(v)
        elif isinstance(item, list):
            for elem in item:
                _walk(elem)

    _walk(obj)
    return sorted(found)


def _collect_working_directories(job_cfg: dict[str, Any]) -> list[str]:
    """Extract job-level and step-level working-directory values in deterministic order."""
    dirs: list[str] = []
    default_wd = (
        (job_cfg.get("defaults") or {}).get("run", {}).get("working-directory")
        if isinstance(job_cfg.get("defaults"), dict)
        else None
    )
    if isinstance(default_wd, str) and default_wd not in dirs:
        dirs.append(default_wd)

    for step in job_cfg.get("steps") or []:
        if isinstance(step, dict):
            wd = step.get("working-directory")
            if isinstance(wd, str) and wd not in dirs:
                dirs.append(wd)
    return dirs


def _extract_container_specs(doc: dict[str, Any]) -> dict[str, Any]:
    """Extract container ports, resource limits/requests, securityContext, and secret refs."""
    spec = doc.get("spec") or {}
    if not isinstance(spec, dict):
        return {
            "container_ports": [],
            "container_port_names": [],
            "resource_limits": {},
            "resource_requests": {},
            "security_context": {},
            "secret_refs": [],
            "host_network": False,
            "has_containers": False,
            "container_names": [],
        }

    # PodSpec lives at spec.template.spec for Deployment/StatefulSet/DaemonSet/Job,
    # spec.jobTemplate.spec.template.spec for CronJob, or directly at spec for Pod.
    pod_spec = spec
    if isinstance(spec.get("template"), dict) and isinstance(spec["template"].get("spec"), dict):
        pod_spec = spec["template"]["spec"]
    elif isinstance(spec.get("jobTemplate"), dict):
        jt_spec = spec["jobTemplate"].get("spec") or {}
        if isinstance(jt_spec.get("template"), dict) and isinstance(
            jt_spec["template"].get("spec"), dict
        ):
            pod_spec = jt_spec["template"]["spec"]

    containers = list(pod_spec.get("containers") or []) + list(
        pod_spec.get("initContainers") or []
    )

    ports: set[int] = set()
    port_names: set[str] = set()
    limits: dict[str, dict[str, Any]] = {}
    requests: dict[str, dict[str, Any]] = {}
    container_sec: dict[str, dict[str, Any]] = {}
    secret_refs: set[str] = set()
    container_names: list[str] = []

    for container in containers:
        if not isinstance(container, dict):
            continue
        cname = str(container.get("name", "default"))
        container_names.append(cname)

        for port_entry in container.get("ports") or []:
            if isinstance(port_entry, dict):
                if "containerPort" in port_entry:
                    cport = _to_int_if_numeric(port_entry["containerPort"])
                    if isinstance(cport, int):
                        ports.add(cport)
                if port_entry.get("name"):
                    port_names.add(str(port_entry["name"]))

        res = container.get("resources") or {}
        if isinstance(res, dict):
            if isinstance(res.get("limits"), dict) and res["limits"]:
                limits[cname] = dict(sorted(res["limits"].items()))
            if isinstance(res.get("requests"), dict) and res["requests"]:
                requests[cname] = dict(sorted(res["requests"].items()))

        if isinstance(container.get("securityContext"), dict) and container["securityContext"]:
            container_sec[cname] = dict(sorted(container["securityContext"].items()))

        for env_from in container.get("envFrom") or []:
            if isinstance(env_from, dict) and isinstance(env_from.get("secretRef"), dict):
                sname = env_from["secretRef"].get("name")
                if sname:
                    secret_refs.add(str(sname))

        for env_item in container.get("env") or []:
            if isinstance(env_item, dict):
                vf = env_item.get("valueFrom") or {}
                if isinstance(vf, dict) and isinstance(vf.get("secretKeyRef"), dict):
                    sname = vf["secretKeyRef"].get("name")
                    if sname:
                        secret_refs.add(str(sname))

    for vol in pod_spec.get("volumes") or []:
        if isinstance(vol, dict) and isinstance(vol.get("secret"), dict):
            sname = vol["secret"].get("secretName")
            if sname:
                secret_refs.add(str(sname))

    security_context: dict[str, Any] = {}
    pod_sec = pod_spec.get("securityContext")
    if isinstance(pod_sec, dict) and pod_sec:
        security_context["pod"] = dict(sorted(pod_sec.items()))
    if container_sec:
        security_context["containers"] = dict(sorted(container_sec.items()))

    return {
        "container_ports": sorted(ports),
        "container_port_names": sorted(port_names),
        "resource_limits": dict(sorted(limits.items())),
        "resource_requests": dict(sorted(requests.items())),
        "security_context": security_context,
        "secret_refs": sorted(secret_refs),
        "host_network": bool(pod_spec.get("hostNetwork", False)),
        "has_containers": len(container_names) > 0,
        "container_names": container_names,
    }


# ── UMIG Builder ──────────────────────────────────────────────────

class UMIGBuilder:
    """
    Deterministic Unified Multi-plane Infrastructure Graph (UMIG) compiler.

    Parses Terraform HCL, GitHub Actions workflows, Kubernetes manifests/templates,
    and SQLAlchemy tenant metadata into a `networkx.MultiDiGraph`.
    """

    def __init__(self) -> None:
        self.graph: nx.MultiDiGraph = nx.MultiDiGraph()
        self._module_resource_links: list[tuple[str, str]] = []
        self._workflow_path_links: list[tuple[str, list[str]]] = []

    def _add_node(self, node_id: str, node_type: NodeType, **attrs: Any) -> str:
        """Add or deterministically merge a typed node into the graph."""
        clean_attrs = {k: v for k, v in sorted(attrs.items()) if v is not None}
        clean_attrs["node_type"] = node_type
        if self.graph.has_node(node_id):
            existing = dict(self.graph.nodes[node_id])
            existing.update(clean_attrs)
            self.graph.nodes[node_id].clear()
            self.graph.nodes[node_id].update(sorted(existing.items()))
        else:
            self.graph.add_node(node_id, **dict(sorted(clean_attrs.items())))
        return node_id

    def _add_edge(
        self,
        source: str,
        target: str,
        edge_type: EdgeType,
        key: str | None = None,
        **attrs: Any,
    ) -> None:
        """Add a weighted, typed directed edge with a deterministic key."""
        edge_key = key or edge_type.value
        edge_attrs = {
            "edge_type": edge_type,
            "weight": edge_type.weight,
        }
        for k, v in sorted(attrs.items()):
            if v is not None:
                edge_attrs[k] = v
        self.graph.add_edge(source, target, key=edge_key, **edge_attrs)

    def _ensure_namespace_node(self, namespace_name: str, **attrs: Any) -> str:
        """Ensure a K8S_NAMESPACE node exists and merge optional attributes."""
        ns_id = f"k8s_namespace:{namespace_name}"
        return self._add_node(ns_id, NodeType.K8S_NAMESPACE, name=namespace_name, **attrs)

    # ── A. Terraform HCL Parsing ──────────────────────────────────

    def parse_terraform(self, iac_root: Path | None) -> None:
        """Recursively parse iac/**/*.tf (skipping .terraform/) into TF_* and K8S_NAMESPACE nodes."""
        if not iac_root or not iac_root.exists() or not iac_root.is_dir():
            return

        root = iac_root.resolve()
        tf_files = sorted(
            (
                p
                for p in root.rglob("*.tf")
                if ".terraform" not in p.relative_to(root).parts
            ),
            key=lambda p: p.relative_to(root).as_posix(),
        )

        for tf_file in tf_files:
            rel_path = tf_file.relative_to(root)
            rel_posix = rel_path.as_posix()
            rel_dir = rel_path.parent.as_posix()

            try:
                raw_text = tf_file.read_text(encoding="utf-8")
                ast = _parse_hcl_text_cached(raw_text)
            except Exception as exc:
                logger.warning("Failed to parse Terraform file %s: %s", rel_posix, exc)
                continue

            if not isinstance(ast, dict):
                continue

            # Variables -> TF_VAR
            for var_block in ast.get("variable") or []:
                if not isinstance(var_block, dict):
                    continue
                for var_name, var_body in sorted(var_block.items()):
                    if not isinstance(var_body, dict):
                        var_body = {}
                    var_id = f"tf_var:{rel_dir}:{var_name}"
                    self._add_node(
                        var_id,
                        NodeType.TF_VAR,
                        name=var_name,
                        file=rel_posix,
                        directory=rel_dir,
                        var_type=var_body.get("type"),
                        default=_to_int_if_numeric(var_body.get("default"))
                        if var_name == "max_pods"
                        else var_body.get("default"),
                        description=var_body.get("description"),
                    )

            # Resources -> TF_RESOURCE
            for res_block in ast.get("resource") or []:
                if not isinstance(res_block, dict):
                    continue
                for res_type, res_instances in sorted(res_block.items()):
                    if not isinstance(res_instances, dict):
                        continue
                    for res_name, res_body in sorted(res_instances.items()):
                        if not isinstance(res_body, dict):
                            res_body = {}
                        res_id = f"tf_resource:{rel_dir}:{res_type}.{res_name}"
                        attrs: dict[str, Any] = {
                            "name": res_name,
                            "resource_type": res_type,
                            "file": rel_posix,
                            "directory": rel_dir,
                        }
                        metadata = res_body.get("metadata")
                        if isinstance(metadata, list) and metadata and isinstance(metadata[0], dict):
                            meta = metadata[0]
                            if "name" in meta:
                                attrs["metadata_name"] = meta["name"]
                            if "namespace" in meta:
                                attrs["namespace"] = meta["namespace"]

                        spec = res_body.get("spec")
                        if isinstance(spec, list) and spec and isinstance(spec[0], dict):
                            spec0 = spec[0]
                            if isinstance(spec0.get("hard"), dict):
                                attrs["hard_limits"] = dict(sorted(spec0["hard"].items()))
                            if "limit" in spec0:
                                attrs["limit_ranges"] = spec0["limit"]

                        self._add_node(res_id, NodeType.TF_RESOURCE, **attrs)

            # Modules -> TF_MODULE (+ K8S_NAMESPACE provisioning)
            for mod_block in ast.get("module") or []:
                if not isinstance(mod_block, dict):
                    continue
                for mod_name, mod_body in sorted(mod_block.items()):
                    if not isinstance(mod_body, dict):
                        mod_body = {}
                    mod_id = f"tf_module:{rel_dir}:{mod_name}"

                    labels = mod_body.get("labels")
                    if not isinstance(labels, dict):
                        labels = {}
                    labels = dict(sorted(labels.items()))

                    max_pods = _to_int_if_numeric(mod_body.get("max_pods"))
                    namespace_name = mod_body.get("namespace_name")
                    tier = labels.get("idp.academic/tier")
                    owner = labels.get("idp.academic/owner")

                    attrs = {
                        "name": mod_name,
                        "file": rel_posix,
                        "directory": rel_dir,
                        "source": mod_body.get("source"),
                        "namespace_name": namespace_name,
                        "environment": mod_body.get("environment"),
                        "description": mod_body.get("description"),
                        "cpu_limit": mod_body.get("cpu_limit"),
                        "memory_limit": mod_body.get("memory_limit"),
                        "max_pods": max_pods,
                        "labels": labels,
                        "tier": tier,
                        "owner": owner,
                    }
                    # Preserve any additional scalar/map attributes defined on module call
                    for extra_k, extra_v in sorted(mod_body.items()):
                        if extra_k not in attrs:
                            attrs[extra_k] = extra_v

                    self._add_node(mod_id, NodeType.TF_MODULE, **attrs)

                    source_rel = mod_body.get("source")
                    if isinstance(source_rel, str):
                        candidate = (tf_file.parent / source_rel).resolve()
                        try:
                            target_rel_dir = candidate.relative_to(root).as_posix()
                            self._module_resource_links.append((mod_id, target_rel_dir))
                        except ValueError:
                            pass

                    if isinstance(namespace_name, str) and namespace_name:
                        ns_id = self._ensure_namespace_node(
                            namespace_name,
                            environment=mod_body.get("environment"),
                            labels=labels,
                            tier=tier,
                            owner=owner,
                            cpu_limit=mod_body.get("cpu_limit"),
                            memory_limit=mod_body.get("memory_limit"),
                            max_pods=max_pods,
                        )
                        self._add_edge(mod_id, ns_id, EdgeType.PROVISIONS)

        # Link modules to resources inside their referenced local module directory
        for mod_id, target_dir in sorted(self._module_resource_links):
            for node_id, data in sorted(self.graph.nodes(data=True)):
                if (
                    data.get("node_type") == NodeType.TF_RESOURCE
                    and data.get("directory") == target_dir
                ):
                    self._add_edge(
                        mod_id,
                        node_id,
                        EdgeType.PROVISIONS,
                        key=f"{EdgeType.PROVISIONS.value}:{node_id}",
                    )

    # ── B. GitHub Actions Workflow Parsing ────────────────────────

    def parse_workflows(self, workflows_root: Path | None) -> None:
        """Recursively parse .github/workflows/*.yml|yaml into CI_WORKFLOW, CI_JOB, CI_SECRET."""
        if not workflows_root or not workflows_root.exists() or not workflows_root.is_dir():
            return

        root = workflows_root.resolve()
        wf_files = sorted(
            set(root.rglob("*.yml")) | set(root.rglob("*.yaml")),
            key=lambda p: p.relative_to(root).as_posix(),
        )

        for wf_file in wf_files:
            rel_posix = wf_file.relative_to(root).as_posix()
            try:
                raw_text = wf_file.read_text(encoding="utf-8")
                data = yaml.safe_load(raw_text)
            except Exception as exc:
                logger.warning("Failed to parse workflow %s: %s", rel_posix, exc)
                continue

            if not isinstance(data, dict):
                continue

            # PyYAML (YAML 1.1) parses unquoted `on:` as boolean True
            on_cfg = data.get("on") if "on" in data else data.get(True)
            push_paths: list[str] = []
            pr_paths: list[str] = []
            triggers: list[str] = []

            if isinstance(on_cfg, dict):
                triggers = sorted(str(k) for k in on_cfg.keys())
                push_cfg = on_cfg.get("push")
                if isinstance(push_cfg, dict) and isinstance(push_cfg.get("paths"), list):
                    push_paths = [str(p) for p in push_cfg["paths"]]
                pr_cfg = on_cfg.get("pull_request")
                if isinstance(pr_cfg, dict) and isinstance(pr_cfg.get("paths"), list):
                    pr_paths = [str(p) for p in pr_cfg["paths"]]
            elif isinstance(on_cfg, list):
                triggers = sorted(str(t) for t in on_cfg)
            elif isinstance(on_cfg, str):
                triggers = [on_cfg]

            wf_id = f"ci_workflow:{rel_posix}"
            wf_secrets = _extract_secrets_from_obj(data)

            self._add_node(
                wf_id,
                NodeType.CI_WORKFLOW,
                name=str(data.get("name") or wf_file.stem),
                file=rel_posix,
                triggers=triggers,
                push_paths=push_paths,
                pull_request_paths=pr_paths,
                secrets=wf_secrets,
            )

            all_watch_paths = list(dict.fromkeys(push_paths + pr_paths))
            if all_watch_paths:
                self._workflow_path_links.append((wf_id, all_watch_paths))

            jobs = data.get("jobs")
            if not isinstance(jobs, dict):
                continue

            for job_id, job_cfg in sorted(jobs.items()):
                if not isinstance(job_cfg, dict):
                    continue
                job_node_id = f"ci_job:{rel_posix}:{job_id}"

                raw_env = job_cfg.get("environment")
                if isinstance(raw_env, dict):
                    environment = raw_env.get("name")
                else:
                    environment = raw_env

                working_dirs = _collect_working_directories(job_cfg)
                working_dir = working_dirs[0] if working_dirs else None

                raw_needs = job_cfg.get("needs")
                if isinstance(raw_needs, str):
                    needs = [raw_needs]
                elif isinstance(raw_needs, list):
                    needs = [str(n) for n in raw_needs]
                else:
                    needs = []

                job_secrets = _extract_secrets_from_obj(job_cfg)

                self._add_node(
                    job_node_id,
                    NodeType.CI_JOB,
                    name=str(job_cfg.get("name") or job_id),
                    job_id=str(job_id),
                    file=rel_posix,
                    runs_on=job_cfg.get("runs-on"),
                    environment=environment,
                    working_directory=working_dir,
                    working_directories=working_dirs,
                    needs=needs,
                    secrets=job_secrets,
                )

                self._add_edge(wf_id, job_node_id, EdgeType.TRIGGERS_ON)

                for dep_job in needs:
                    dep_node_id = f"ci_job:{rel_posix}:{dep_job}"
                    self._add_edge(
                        job_node_id,
                        dep_node_id,
                        EdgeType.DEPENDS_ON,
                        key=f"{EdgeType.DEPENDS_ON.value}:{dep_job}",
                    )

                for secret_name in job_secrets:
                    secret_node_id = f"ci_secret:{secret_name}"
                    self._add_node(
                        secret_node_id,
                        NodeType.CI_SECRET,
                        name=secret_name,
                    )
                    self._add_edge(
                        job_node_id,
                        secret_node_id,
                        EdgeType.DEPENDS_ON,
                        key=f"{EdgeType.DEPENDS_ON.value}:secret:{secret_name}",
                    )

    # ── C. Kubernetes Manifests & Jinja Templates Parsing ─────────

    def _collect_kustomize_namespaces(self, k8s_root: Path) -> dict[str, str]:
        """
        Inspect kustomization.yaml files to map relative directory paths (and patch files)
        to their configured namespace.
        """
        dir_namespaces: dict[str, str] = {}
        kustomize_files = sorted(
            set(k8s_root.rglob("kustomization.yaml"))
            | set(k8s_root.rglob("kustomization.yml")),
            key=lambda p: p.relative_to(k8s_root).as_posix(),
        )

        for kfile in kustomize_files:
            try:
                doc = yaml.safe_load(kfile.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(doc, dict):
                continue

            ns = doc.get("namespace")
            if not isinstance(ns, str) or not ns:
                continue

            kdir_rel = kfile.parent.relative_to(k8s_root).as_posix()
            dir_namespaces[kdir_rel] = ns

            for res_ref in doc.get("resources") or []:
                if not isinstance(res_ref, str):
                    continue
                target = (kfile.parent / res_ref).resolve()
                try:
                    target_rel = target.relative_to(k8s_root).as_posix()
                    dir_namespaces.setdefault(target_rel, ns)
                except ValueError:
                    pass

        return dir_namespaces

    def parse_kubernetes(
        self,
        k8s_root: Path | None,
        iac_root: Path | None = None,
    ) -> None:
        """Parse k8s/**/*.yaml|yml manifests and iac/templates/*.tpl templates."""
        if k8s_root and k8s_root.exists() and k8s_root.is_dir():
            root = k8s_root.resolve()
            dir_namespaces = self._collect_kustomize_namespaces(root)

            manifest_files = sorted(
                set(root.rglob("*.yaml")) | set(root.rglob("*.yml")),
                key=lambda p: p.relative_to(root).as_posix(),
            )

            workloads: list[tuple[str, dict[str, Any]]] = []
            services: list[tuple[str, dict[str, Any]]] = []

            for mfile in manifest_files:
                if mfile.name in ("kustomization.yaml", "kustomization.yml"):
                    continue
                rel_path = mfile.relative_to(root)
                rel_posix = rel_path.as_posix()
                rel_dir = rel_path.parent.as_posix()

                try:
                    docs = list(yaml.safe_load_all(mfile.read_text(encoding="utf-8")))
                except Exception as exc:
                    logger.warning("Failed to parse K8s manifest %s: %s", rel_posix, exc)
                    continue

                for idx, doc in enumerate(docs):
                    if not isinstance(doc, dict):
                        continue
                    kind = doc.get("kind")
                    meta = doc.get("metadata") or {}
                    if not isinstance(meta, dict):
                        meta = {}
                    name = meta.get("name") or f"{mfile.stem}-{idx}"
                    namespace = meta.get("namespace") or dir_namespaces.get(rel_dir)

                    if kind == "Namespace":
                        ns_id = self._ensure_namespace_node(
                            str(name),
                            file=rel_posix,
                            labels=dict(sorted((meta.get("labels") or {}).items())),
                        )
                        continue

                    if kind in _WORKLOAD_KINDS:
                        spec = doc.get("spec") or {}
                        if not isinstance(spec, dict):
                            spec = {}
                        replicas = _to_int_if_numeric(spec.get("replicas"))

                        labels: dict[str, Any] = {}
                        if isinstance(meta.get("labels"), dict):
                            labels.update(meta["labels"])
                        tpl_meta = (spec.get("template") or {}).get("metadata") or {}
                        if isinstance(tpl_meta, dict) and isinstance(tpl_meta.get("labels"), dict):
                            labels.update(tpl_meta["labels"])
                        labels = dict(sorted(labels.items()))

                        container_info = _extract_container_specs(doc)
                        workload_id = f"k8s_workload:{rel_posix}:{name}"

                        attrs = {
                            "name": str(name),
                            "kind": str(kind),
                            "file": rel_posix,
                            "namespace": namespace,
                            "replicas": replicas,
                            "labels": labels,
                            **container_info,
                        }
                        self._add_node(workload_id, NodeType.K8S_WORKLOAD, **attrs)
                        workloads.append((workload_id, attrs))

                        if isinstance(namespace, str) and namespace:
                            ns_id = self._ensure_namespace_node(namespace)
                            self._add_edge(workload_id, ns_id, EdgeType.TARGETS_NS)

                        for sec_name in container_info["secret_refs"]:
                            sec_id = f"ci_secret:{sec_name}"
                            self._add_node(sec_id, NodeType.CI_SECRET, name=sec_name)
                            self._add_edge(
                                workload_id,
                                sec_id,
                                EdgeType.DEPENDS_ON,
                                key=f"{EdgeType.DEPENDS_ON.value}:secret:{sec_name}",
                            )

                    elif kind == "Service":
                        spec = doc.get("spec") or {}
                        if not isinstance(spec, dict):
                            spec = {}
                        selector = (
                            dict(sorted(spec["selector"].items()))
                            if isinstance(spec.get("selector"), dict)
                            else {}
                        )
                        raw_ports = spec.get("ports") or []
                        ports_list: list[dict[str, Any]] = []
                        target_ports: list[Any] = []
                        for p in raw_ports:
                            if isinstance(p, dict):
                                ports_list.append(dict(sorted(p.items())))
                                if "targetPort" in p:
                                    target_ports.append(_to_int_if_numeric(p["targetPort"]))

                        svc_id = f"k8s_service:{rel_posix}:{name}"
                        svc_attrs = {
                            "name": str(name),
                            "kind": "Service",
                            "file": rel_posix,
                            "namespace": namespace,
                            "service_type": spec.get("type", "ClusterIP"),
                            "selector": selector,
                            "ports": ports_list,
                            "target_ports": target_ports,
                            "labels": dict(sorted((meta.get("labels") or {}).items())),
                        }
                        self._add_node(svc_id, NodeType.K8S_SERVICE, **svc_attrs)
                        services.append((svc_id, svc_attrs))

                        if isinstance(namespace, str) and namespace:
                            ns_id = self._ensure_namespace_node(namespace)
                            self._add_edge(svc_id, ns_id, EdgeType.TARGETS_NS)

            # Link Services -> Workloads via EXPOSES_PORT when selector matches labels
            for svc_id, svc_attrs in services:
                selector = svc_attrs.get("selector") or {}
                if not selector:
                    continue
                svc_ns = svc_attrs.get("namespace")
                for wl_id, wl_attrs in workloads:
                    wl_labels = wl_attrs.get("labels") or {}
                    wl_ns = wl_attrs.get("namespace")
                    if svc_ns and wl_ns and svc_ns != wl_ns:
                        continue
                    if all(wl_labels.get(k) == v for k, v in selector.items()):
                        self._add_edge(
                            svc_id,
                            wl_id,
                            EdgeType.EXPOSES_PORT,
                            key=f"{EdgeType.EXPOSES_PORT.value}:{wl_id}",
                            target_ports=svc_attrs.get("target_ports"),
                        )

        # Parse Jinja2 templates under iac/templates/*.tpl
        if iac_root and iac_root.exists() and iac_root.is_dir():
            tpl_dir = iac_root.resolve() / "templates"
            if tpl_dir.exists() and tpl_dir.is_dir():
                for tpl_file in sorted(tpl_dir.glob("*.tpl"), key=lambda p: p.name):
                    rel_posix = f"templates/{tpl_file.name}"
                    try:
                        raw_text = tpl_file.read_text(encoding="utf-8")
                        sanitized, placeholders = _sanitize_jinja_yaml(raw_text)
                        docs = list(yaml.safe_load_all(sanitized))
                    except Exception as exc:
                        logger.warning("Failed to parse template %s: %s", rel_posix, exc)
                        continue

                    for idx, doc in enumerate(docs):
                        if not isinstance(doc, dict):
                            continue
                        kind = doc.get("kind")
                        meta = doc.get("metadata") or {}
                        name = (
                            meta.get("name")
                            if isinstance(meta, dict) and meta.get("name")
                            else f"{tpl_file.stem}-{idx}"
                        )
                        spec = doc.get("spec") or {}
                        if not isinstance(spec, dict):
                            spec = {}

                        tpl_attrs: dict[str, Any] = {
                            "name": str(name),
                            "kind": str(kind) if kind else None,
                            "file": rel_posix,
                            "namespace": meta.get("namespace") if isinstance(meta, dict) else None,
                            "placeholders": placeholders,
                        }

                        if kind in _WORKLOAD_KINDS:
                            container_info = _extract_container_specs(doc)
                            tpl_attrs["replicas"] = _to_int_if_numeric(spec.get("replicas"))
                            tpl_attrs.update(container_info)
                        elif kind == "Service":
                            raw_ports = spec.get("ports") or []
                            tpl_attrs["ports"] = [
                                dict(sorted(p.items())) for p in raw_ports if isinstance(p, dict)
                            ]
                            tpl_attrs["target_ports"] = [
                                _to_int_if_numeric(p["targetPort"])
                                for p in raw_ports
                                if isinstance(p, dict) and "targetPort" in p
                            ]

                        tpl_id = f"k8s_template:{rel_posix}"
                        if idx > 0:
                            tpl_id = f"k8s_template:{rel_posix}:{idx}"
                        self._add_node(tpl_id, NodeType.K8S_TEMPLATE, **tpl_attrs)

    # ── Cross-plane CI -> TF / K8s Linking ────────────────────────

    def _link_cross_plane_edges(self) -> None:
        """Link CI_WORKFLOW nodes to TF_MODULE and K8S_WORKLOAD nodes based on push paths."""
        tf_modules = sorted(
            nid
            for nid, data in self.graph.nodes(data=True)
            if data.get("node_type") == NodeType.TF_MODULE
        )
        k8s_workloads = sorted(
            nid
            for nid, data in self.graph.nodes(data=True)
            if data.get("node_type") == NodeType.K8S_WORKLOAD
        )

        for wf_id, watch_paths in sorted(self._workflow_path_links):
            watches_iac = any("iac" in p for p in watch_paths)
            watches_k8s = any("k8s" in p for p in watch_paths)

            if watches_iac:
                for mod_id in tf_modules:
                    self._add_edge(
                        wf_id,
                        mod_id,
                        EdgeType.TRIGGERS_ON,
                        key=f"{EdgeType.TRIGGERS_ON.value}:{mod_id}",
                    )
            if watches_k8s:
                for wl_id in k8s_workloads:
                    self._add_edge(
                        wf_id,
                        wl_id,
                        EdgeType.TRIGGERS_ON,
                        key=f"{EdgeType.TRIGGERS_ON.value}:{wl_id}",
                    )

    # ── D. SQLAlchemy Tenant Metadata Integration ─────────────────

    def add_tenant_metadata(self, tenants: Iterable[dict[str, Any] | User]) -> None:
        """
        Attach DB_TENANT nodes from tenant metadata dicts or SQLAlchemy User ORM objects
        and associate them with matching infrastructure resources via OWNED_BY edges.
        """
        normalized_tenants: list[dict[str, Any]] = []
        for entry in tenants:
            if isinstance(entry, dict):
                uid = str(entry["user_id"])
                role = entry.get("role", "student")
                if hasattr(role, "value"):
                    role = role.value
                normalized_tenants.append(
                    {
                        "user_id": uid,
                        "role": str(role),
                        "email": entry.get("email"),
                        "existing_projects": int(entry.get("existing_projects", 0)),
                        "existing_replicas": int(entry.get("existing_replicas", 0)),
                        "namespaces": sorted(set(str(ns) for ns in entry.get("namespaces", []))),
                    }
                )
            else:
                # SQLAlchemy User ORM instance
                projects = list(getattr(entry, "projects", []) or [])
                total_replicas = 0
                namespaces: set[str] = set()
                for proj in projects:
                    for dep in getattr(proj, "deployments", []) or []:
                        total_replicas += int(getattr(dep, "replicas", 0) or 0)
                        ns = getattr(dep, "namespace", None)
                        if ns:
                            namespaces.add(str(ns))
                role_val = getattr(entry, "role", "student")
                if hasattr(role_val, "value"):
                    role_val = role_val.value
                normalized_tenants.append(
                    {
                        "user_id": str(entry.id),
                        "role": str(role_val),
                        "email": getattr(entry, "email", None),
                        "existing_projects": len(projects),
                        "existing_replicas": total_replicas,
                        "namespaces": sorted(namespaces),
                    }
                )

        for tenant in sorted(normalized_tenants, key=lambda t: t["user_id"]):
            uid = tenant["user_id"]
            tenant_id = f"db_tenant:{uid}"
            self._add_node(
                tenant_id,
                NodeType.DB_TENANT,
                user_id=uid,
                role=tenant["role"],
                email=tenant.get("email"),
                existing_projects=tenant["existing_projects"],
                existing_replicas=tenant["existing_replicas"],
                namespaces=tenant["namespaces"],
            )

            email = tenant.get("email") or ""
            email_prefix = email.split("@")[0] if "@" in email else email
            owner_aliases = {a for a in (uid, email, email_prefix) if a}
            tenant_ns = set(tenant["namespaces"])

            for node_id, data in sorted(self.graph.nodes(data=True)):
                ntype = data.get("node_type")
                if ntype not in (
                    NodeType.K8S_NAMESPACE,
                    NodeType.K8S_WORKLOAD,
                    NodeType.TF_MODULE,
                ):
                    continue

                owner = data.get("owner")
                if not owner and isinstance(data.get("labels"), dict):
                    owner = data["labels"].get("idp.academic/owner")

                node_ns = data.get("namespace") or data.get("namespace_name") or (
                    data.get("name") if ntype == NodeType.K8S_NAMESPACE else None
                )

                if (owner and owner in owner_aliases) or (node_ns and node_ns in tenant_ns):
                    self._add_edge(
                        node_id,
                        tenant_id,
                        EdgeType.OWNED_BY,
                        key=f"{EdgeType.OWNED_BY.value}:{tenant_id}",
                    )

    async def load_tenants_from_db(self, db: AsyncSession) -> None:
        """Query User, Project, and Deployment records from SQLAlchemy and attach DB_TENANT nodes."""
        stmt = (
            select(User)
            .options(selectinload(User.projects).selectinload(Project.deployments))
            .order_by(User.id)
        )
        result = await db.execute(stmt)
        users = list(result.scalars().all())
        self.add_tenant_metadata(users)

    # ── Top-level Build API ───────────────────────────────────────

    @classmethod
    def build(
        cls,
        iac_root: Path | None = None,
        workflows_root: Path | None = None,
        k8s_root: Path | None = None,
        tenants: Iterable[dict[str, Any] | User] | None = None,
    ) -> nx.MultiDiGraph:
        """Compile all configured infrastructure planes into a deterministic MultiDiGraph."""
        builder = cls()
        builder.parse_terraform(iac_root)
        builder.parse_workflows(workflows_root)
        builder.parse_kubernetes(k8s_root, iac_root=iac_root)
        builder._link_cross_plane_edges()
        if tenants is not None:
            builder.add_tenant_metadata(tenants)
        return builder.graph

    @classmethod
    async def build_with_db(
        cls,
        db: AsyncSession,
        iac_root: Path | None = None,
        workflows_root: Path | None = None,
        k8s_root: Path | None = None,
    ) -> nx.MultiDiGraph:
        """Compile all infrastructure planes plus SQLAlchemy tenant records into a MultiDiGraph."""
        builder = cls()
        builder.parse_terraform(iac_root)
        builder.parse_workflows(workflows_root)
        builder.parse_kubernetes(k8s_root, iac_root=iac_root)
        builder._link_cross_plane_edges()
        await builder.load_tenants_from_db(db)
        return builder.graph


# ── Structural Graph Diff Engine ──────────────────────────────────

def compute_graph_delta(
    G_base: nx.MultiDiGraph,
    G_staged: nx.MultiDiGraph,
) -> GraphDelta:
    """
    Compute deterministic structural diff ΔG = G_staged ⊖ G_base.

    Classifies node and edge changes into added, removed, and modified,
    capturing exact attribute-level before/after values.
    """
    base_nodes = set(G_base.nodes())
    staged_nodes = set(G_staged.nodes())

    added_nodes = {
        nid: dict(sorted(G_staged.nodes[nid].items()))
        for nid in sorted(staged_nodes - base_nodes)
    }
    removed_nodes = {
        nid: dict(sorted(G_base.nodes[nid].items()))
        for nid in sorted(base_nodes - staged_nodes)
    }

    modified_nodes: dict[str, list[AttributeDiff]] = {}
    for nid in sorted(base_nodes & staged_nodes):
        base_attrs = G_base.nodes[nid]
        staged_attrs = G_staged.nodes[nid]
        diffs: list[AttributeDiff] = []
        for attr in sorted(set(base_attrs.keys()) | set(staged_attrs.keys())):
            before_val = base_attrs.get(attr)
            after_val = staged_attrs.get(attr)
            if before_val != after_val:
                diffs.append(
                    AttributeDiff(attribute=attr, before=before_val, after=after_val)
                )
        if diffs:
            modified_nodes[nid] = diffs

    base_edges = {
        (str(u), str(v), str(k)): dict(sorted(d.items()))
        for u, v, k, d in G_base.edges(keys=True, data=True)
    }
    staged_edges = {
        (str(u), str(v), str(k)): dict(sorted(d.items()))
        for u, v, k, d in G_staged.edges(keys=True, data=True)
    }

    base_edge_keys = set(base_edges.keys())
    staged_edge_keys = set(staged_edges.keys())

    added_edges = [
        {
            "source": u,
            "target": v,
            "key": k,
            "attributes": staged_edges[(u, v, k)],
        }
        for u, v, k in sorted(staged_edge_keys - base_edge_keys)
    ]
    removed_edges = [
        {
            "source": u,
            "target": v,
            "key": k,
            "attributes": base_edges[(u, v, k)],
        }
        for u, v, k in sorted(base_edge_keys - staged_edge_keys)
    ]

    modified_edges: list[dict[str, Any]] = []
    for u, v, k in sorted(base_edge_keys & staged_edge_keys):
        b_attrs = base_edges[(u, v, k)]
        s_attrs = staged_edges[(u, v, k)]
        edge_diffs: list[dict[str, Any]] = []
        for attr in sorted(set(b_attrs.keys()) | set(s_attrs.keys())):
            if b_attrs.get(attr) != s_attrs.get(attr):
                edge_diffs.append(
                    AttributeDiff(
                        attribute=attr,
                        before=b_attrs.get(attr),
                        after=s_attrs.get(attr),
                    ).model_dump()
                )
        if edge_diffs:
            modified_edges.append(
                {
                    "source": u,
                    "target": v,
                    "key": k,
                    "changes": edge_diffs,
                }
            )

    return GraphDelta(
        added_nodes=added_nodes,
        removed_nodes=removed_nodes,
        modified_nodes=modified_nodes,
        added_edges=added_edges,
        removed_edges=removed_edges,
        modified_edges=modified_edges,
    )
