"""
Z3 SMT Formal Policy & Cross-Layer Invariant Verifier with MUS Counterexample Extraction.

Converts the staged Unified Multi-plane Infrastructure Graph (G_staged),
structural delta (Delta G), and tenant database context into Z3 SMT constraints
enforcing seven policy invariants (R1-R7) independently of LLM reasoning:

  R1 - Cumulative Tenant Replica Quota
  R2 - Namespace Pod Ceiling
  R3 - Namespace Existence & CI Deployment Target Validity
  R4 - Cross-Layer Port Parity (Service targetPort <-> Workload containerPort)
  R5 - CI/CD Integrity & Staged Infrastructure Path Validity
  R6 - RBAC Platform Isolation
  R7 - Container Security & Resource Limits
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Iterable

import networkx as nx
import z3

from app.mcp_servers.policy_server import GUIDE_MAX_REPLICAS, STUDENT_MAX_REPLICAS
from app.verification.models import (
    CounterexampleWitness,
    EdgeType,
    GraphDelta,
    NodeType,
    VerificationResult,
)

APPROVED_SYSTEM_NAMESPACES: frozenset[str] = frozenset(
    {
        "default",
        "kube-system",
        "kube-public",
        "kube-node-lease",
        "argocd",
        "ingress-nginx",
    }
)

ALLOWED_CI_ENVIRONMENTS: frozenset[str] = frozenset({"dev", "staging", "production"})


class _ClassOrInstanceMethod:
    """Descriptor allowing verify() to be called on the class or an instance."""

    def __init__(self, func: Any) -> None:
        self.func = func

    def __get__(self, instance: Any, owner: Any) -> Any:
        target = instance if instance is not None else owner()
        return self.func.__get__(target, owner)


def _is_platform_node(node_id: str, attrs: dict[str, Any]) -> bool:
    """Return True if a graph node represents platform-tier infrastructure."""
    if "idp_platform" in node_id or "idp-platform" in node_id:
        return True
    name = str(attrs.get("name") or "")
    ns_name = str(attrs.get("namespace_name") or "")
    ns = str(attrs.get("namespace") or "")
    if name in ("idp_platform", "idp-platform") or "idp-platform" in (ns_name, ns):
        return True
    labels = attrs.get("labels") if isinstance(attrs.get("labels"), dict) else {}
    if attrs.get("tier") == "platform" or labels.get("idp.academic/tier") == "platform":
        return True
    return False


def _has_path_traversal(raw_path: str) -> bool:
    """Detect relative escape ('..') or absolute path injection."""
    norm = raw_path.strip().replace("\\", "/")
    if norm.startswith("/"):
        return True
    parts = [p for p in norm.split("/") if p]
    return ".." in parts


class SymbolicPolicyVerifier:
    """
    Z3 SMT formal policy verifier with Minimal Unsatisfiable Subset (MUS)
    counterexample extraction.
    """

    def __init__(
        self,
        iac_root: Path | None = None,
        k8s_root: Path | None = None,
        approved_system_namespaces: Iterable[str] | None = None,
    ) -> None:
        self.iac_root = iac_root.resolve() if iac_root else None
        self.k8s_root = k8s_root.resolve() if k8s_root else None
        self.approved_system_namespaces = set(APPROVED_SYSTEM_NAMESPACES)
        if approved_system_namespaces:
            self.approved_system_namespaces.update(approved_system_namespaces)

    @staticmethod
    def minimize_unsat_core(
        background_facts: list[z3.BoolRef],
        tracked_exprs: dict[str, z3.BoolRef],
        initial_core_ids: Iterable[str],
    ) -> list[str]:
        """
        Shrink a Z3 unsat_core() to a Minimal Unsatisfiable Subset (MUS) using
        deletion-based minimization.
        """
        core = sorted(set(str(r) for r in initial_core_ids))
        if len(core) <= 1:
            return core

        current = list(core)
        for candidate in core:
            remaining = [r for r in current if r != candidate]
            if not remaining:
                continue
            check_solver = z3.Solver()
            for fact in background_facts:
                check_solver.add(fact)
            for r in remaining:
                if r in tracked_exprs:
                    check_solver.add(tracked_exprs[r])
            if check_solver.check() == z3.unsat:
                current = remaining

        return current

    @_ClassOrInstanceMethod
    def verify(
        self,
        G_staged: nx.MultiDiGraph,
        delta: GraphDelta | None = None,
        user_context: dict[str, Any] | None = None,
    ) -> VerificationResult:
        """
        Verify G_staged, Delta G, and user_context against invariants R1-R7.
        Returns VerificationResult with sat status and MUS CounterexampleWitnesses.
        """
        t0 = time.perf_counter()
        ctx = dict(user_context or {})

        solver = z3.Solver()
        solver.set(unsat_core=True)

        background_facts: list[z3.BoolRef] = []
        tracked_exprs: dict[str, z3.BoolRef] = {}
        witness_catalog: dict[str, dict[str, Any]] = {}

        def _add_fact(fact: z3.BoolRef) -> None:
            background_facts.append(fact)
            solver.add(fact)

        def _track(
            rule_id: str,
            expr: z3.BoolRef,
            *,
            file: str | None,
            node_id: str | None,
            expected_bound: Any,
            actual_value: Any,
            message: str,
            remediation_hint: str,
        ) -> None:
            lit = z3.Bool(rule_id)
            solver.assert_and_track(expr, lit)
            tracked_exprs[rule_id] = expr
            witness_catalog[rule_id] = {
                "rule_id": rule_id,
                "file": file,
                "node_id": node_id,
                "expected_bound": expected_bound,
                "actual_value": actual_value,
                "message": message,
                "remediation_hint": remediation_hint,
            }

        # Collect common graph metadata deterministically
        nodes_sorted = sorted(
            ((str(nid), dict(data)) for nid, data in G_staged.nodes(data=True)),
            key=lambda item: item[0],
        )

        tf_modules = [
            (nid, d) for nid, d in nodes_sorted if d.get("node_type") == NodeType.TF_MODULE
        ]
        tf_resources = [
            (nid, d) for nid, d in nodes_sorted if d.get("node_type") == NodeType.TF_RESOURCE
        ]
        tf_vars = [
            (nid, d) for nid, d in nodes_sorted if d.get("node_type") == NodeType.TF_VAR
        ]
        k8s_namespaces = [
            (nid, d) for nid, d in nodes_sorted if d.get("node_type") == NodeType.K8S_NAMESPACE
        ]
        k8s_workloads = [
            (nid, d) for nid, d in nodes_sorted if d.get("node_type") == NodeType.K8S_WORKLOAD
        ]
        k8s_services = [
            (nid, d) for nid, d in nodes_sorted if d.get("node_type") == NodeType.K8S_SERVICE
        ]
        ci_workflows = [
            (nid, d) for nid, d in nodes_sorted if d.get("node_type") == NodeType.CI_WORKFLOW
        ]
        ci_jobs = [
            (nid, d) for nid, d in nodes_sorted if d.get("node_type") == NodeType.CI_JOB
        ]
        db_tenants = [
            (nid, d) for nid, d in nodes_sorted if d.get("node_type") == NodeType.DB_TENANT
        ]

        # Approved system namespaces
        approved_ns = set(self.approved_system_namespaces)
        if ctx.get("approved_system_namespaces"):
            approved_ns.update(str(ns) for ns in ctx["approved_system_namespaces"])

        # Terraform-defined namespaces and max_pods ceilings
        tf_namespace_info: dict[str, dict[str, Any]] = {}
        tf_environments: set[str] = set()
        for nid, d in tf_modules:
            env = d.get("environment")
            if isinstance(env, str) and env:
                tf_environments.add(env)
            ns_name = d.get("namespace_name")
            if isinstance(ns_name, str) and ns_name:
                tf_namespace_info[ns_name] = {
                    "max_pods": d.get("max_pods"),
                    "file": d.get("file"),
                    "node_id": nid,
                }
        for nid, d in tf_resources:
            if d.get("resource_type") == "kubernetes_namespace":
                mname = d.get("metadata_name")
                if isinstance(mname, str) and mname and not mname.startswith("${"):
                    tf_namespace_info.setdefault(
                        mname,
                        {"max_pods": None, "file": d.get("file"), "node_id": nid},
                    )
        for nid, d in k8s_namespaces:
            # Explicit Namespace manifest files or TF-provisioned K8S_NAMESPACE nodes
            has_tf_provision = any(
                edata.get("edge_type") == EdgeType.PROVISIONS
                for _, _, edata in G_staged.in_edges(nid, data=True)
            )
            if has_tf_provision or d.get("file"):
                ns_name = str(d.get("name") or "")
                if ns_name:
                    info = tf_namespace_info.setdefault(
                        ns_name,
                        {"max_pods": d.get("max_pods"), "file": d.get("file"), "node_id": nid},
                    )
                    if info.get("max_pods") is None and d.get("max_pods") is not None:
                        info["max_pods"] = d.get("max_pods")

        valid_namespaces = set(tf_namespace_info.keys()) | approved_ns

        # ── R1: Cumulative Tenant Replica Quota ───────────────────
        role_raw = ctx.get("role", "student")
        role = str(role_raw.value if hasattr(role_raw, "value") else role_raw).lower()
        user_id = str(ctx.get("user_id") or "")

        existing_replicas = ctx.get("existing_replicas")
        if existing_replicas is None:
            existing_replicas = 0
            for _, td in db_tenants:
                if user_id and str(td.get("user_id")) == user_id:
                    existing_replicas = int(td.get("existing_replicas", 0))
                    break
        else:
            existing_replicas = int(existing_replicas)

        if role in ("student", "guide"):
            base_limit = STUDENT_MAX_REPLICAS if role == "student" else GUIDE_MAX_REPLICAS
            approved_rep = ctx.get("approved_replicas")
            if approved_rep is None and ctx.get("approved_escalation"):
                approved_rep = ctx.get("approved_max_replicas")
            q_max = (
                max(base_limit, int(approved_rep))
                if approved_rep is not None
                else base_limit
            )

            delta_replicas = 0
            checked_wl_ids: set[str] = set()

            if delta is not None:
                for nid, attrs in sorted(delta.added_nodes.items()):
                    if attrs.get("node_type") == NodeType.K8S_WORKLOAD and attrs.get("replicas") is not None:
                        rep = int(attrs["replicas"])
                        delta_replicas += rep
                        checked_wl_ids.add(nid)
                        wl_sym = z3.Int(f"r1_wl_rep_{nid}")
                        max_sym = z3.Int(f"r1_max_{nid}")
                        _add_fact(wl_sym == rep)
                        _add_fact(max_sym == q_max)
                        _track(
                            f"R1_TENANT_REPLICA_QUOTA:{nid}",
                            wl_sym <= max_sym,
                            file=attrs.get("file"),
                            node_id=nid,
                            expected_bound=q_max,
                            actual_value=rep,
                            message=(
                                f"Role '{role}' is limited to {q_max} replicas, "
                                f"but staged workload '{nid}' requests {rep}."
                            ),
                            remediation_hint=(
                                f"Reduce replicas to <= {q_max} or request guide/admin quota escalation."
                            ),
                        )

                for nid, diffs in sorted(delta.modified_nodes.items()):
                    wl_attrs = G_staged.nodes[nid] if G_staged.has_node(nid) else {}
                    if wl_attrs.get("node_type") != NodeType.K8S_WORKLOAD:
                        continue
                    for diff in diffs:
                        if diff.attribute == "replicas" and diff.after is not None:
                            before_val = int(diff.before) if diff.before is not None else 0
                            after_val = int(diff.after)
                            delta_replicas += after_val - before_val
                            checked_wl_ids.add(nid)
                            wl_sym = z3.Int(f"r1_wl_rep_{nid}")
                            max_sym = z3.Int(f"r1_max_{nid}")
                            _add_fact(wl_sym == after_val)
                            _add_fact(max_sym == q_max)
                            _track(
                                f"R1_TENANT_REPLICA_QUOTA:{nid}",
                                wl_sym <= max_sym,
                                file=wl_attrs.get("file"),
                                node_id=nid,
                                expected_bound=q_max,
                                actual_value=after_val,
                                message=(
                                    f"Role '{role}' is limited to {q_max} replicas, "
                                    f"but '{nid}' specifies {after_val}."
                                ),
                                remediation_hint=(
                                    f"Set replicas <= {q_max} or request guide/admin approval."
                                ),
                            )

                for nid, attrs in sorted(delta.removed_nodes.items()):
                    if attrs.get("node_type") == NodeType.K8S_WORKLOAD and attrs.get("replicas") is not None:
                        delta_replicas -= int(attrs["replicas"])
            else:
                if ctx.get("requested_replicas") is not None:
                    delta_replicas = int(ctx["requested_replicas"])
                else:
                    for nid, attrs in k8s_workloads:
                        if _is_platform_node(nid, attrs):
                            continue
                        if attrs.get("replicas") is not None:
                            rep = int(attrs["replicas"])
                            checked_wl_ids.add(nid)
                            wl_sym = z3.Int(f"r1_wl_rep_{nid}")
                            max_sym = z3.Int(f"r1_max_{nid}")
                            _add_fact(wl_sym == rep)
                            _add_fact(max_sym == q_max)
                            _track(
                                f"R1_TENANT_REPLICA_QUOTA:{nid}",
                                wl_sym <= max_sym,
                                file=attrs.get("file"),
                                node_id=nid,
                                expected_bound=q_max,
                                actual_value=rep,
                                message=(
                                    f"Role '{role}' is limited to {q_max} replicas, "
                                    f"but '{nid}' specifies {rep}."
                                ),
                                remediation_hint=(
                                    f"Reduce replicas to <= {q_max} or request guide/admin escalation."
                                ),
                            )

            ex_sym = z3.Int("r1_existing_replicas")
            d_sym = z3.Int("r1_delta_replicas")
            cum_max_sym = z3.Int("r1_cumulative_q_max")
            _add_fact(ex_sym == existing_replicas)
            _add_fact(d_sym == delta_replicas)
            _add_fact(cum_max_sym == q_max)
            _track(
                "R1_CUMULATIVE_TENANT_REPLICA_QUOTA",
                ex_sym + d_sym <= cum_max_sym,
                file=None,
                node_id=f"db_tenant:{user_id}" if user_id else None,
                expected_bound=q_max,
                actual_value=existing_replicas + delta_replicas,
                message=(
                    f"Cumulative tenant replicas ({existing_replicas} existing + "
                    f"{delta_replicas} staged delta = {existing_replicas + delta_replicas}) "
                    f"exceed {role} limit of {q_max}."
                ),
                remediation_hint=(
                    f"Scale down staged or existing workloads so cumulative replicas <= {q_max}, "
                    f"or obtain guide/admin escalation."
                ),
            )

        # ── R2: Namespace Pod Ceiling ─────────────────────────────
        ns_workloads: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for nid, attrs in k8s_workloads:
            ns = attrs.get("namespace")
            if isinstance(ns, str) and ns:
                ns_workloads.setdefault(ns, []).append((nid, attrs))

        for ns, wl_list in sorted(ns_workloads.items()):
            if ns in approved_ns and ns not in tf_namespace_info:
                continue

            tf_info = tf_namespace_info.get(ns)
            max_pods = tf_info.get("max_pods") if tf_info else None
            if max_pods is None or not isinstance(max_pods, int):
                has_cfg_sym = z3.Bool(f"r2_has_tf_quota_{ns}")
                _add_fact(has_cfg_sym == False)
                _track(
                    f"R2_MISSING_NAMESPACE_CONFIG:{ns}",
                    has_cfg_sym == True,
                    file=wl_list[0][1].get("file"),
                    node_id=f"k8s_namespace:{ns}",
                    expected_bound="max_pods configured in Terraform",
                    actual_value=None,
                    message=(
                        f"Namespace '{ns}' lacks a Terraform max_pods ResourceQuota configuration."
                    ),
                    remediation_hint=(
                        f"Define a Terraform module/resource provisioning '{ns}' with an integer max_pods."
                    ),
                )
                continue

            # Deduplicate Kustomize overlay patches targeting the same (kind, name)
            effective_replicas_by_key: dict[tuple[str, str], tuple[int, str, str | None]] = {}
            for wl_id, wl_attrs in wl_list:
                if wl_attrs.get("replicas") is None:
                    continue
                rep = int(wl_attrs["replicas"])
                key = (str(wl_attrs.get("kind") or "Deployment"), str(wl_attrs.get("name") or wl_id))
                file_str = str(wl_attrs.get("file") or "")
                is_overlay = "overlays" in file_str or "patch" in file_str
                if key not in effective_replicas_by_key or is_overlay:
                    effective_replicas_by_key[key] = (rep, wl_id, wl_attrs.get("file"))

            total_ns_pods = sum(item[0] for item in effective_replicas_by_key.values())
            pod_sum_sym = z3.Int(f"r2_ns_pods_{ns}")
            ceil_sym = z3.Int(f"r2_max_pods_{ns}")
            _add_fact(pod_sum_sym == total_ns_pods)
            _add_fact(ceil_sym == int(max_pods))
            _track(
                f"R2_NAMESPACE_POD_CEILING:{ns}",
                pod_sum_sym <= ceil_sym,
                file=tf_info.get("file") or wl_list[0][1].get("file"),
                node_id=tf_info.get("node_id") or f"k8s_namespace:{ns}",
                expected_bound=int(max_pods),
                actual_value=total_ns_pods,
                message=(
                    f"Total pods ({total_ns_pods}) in namespace '{ns}' exceed "
                    f"Terraform max_pods ceiling ({max_pods})."
                ),
                remediation_hint=(
                    f"Reduce workload replicas in '{ns}' to <= {max_pods} or increase Terraform max_pods."
                ),
            )

        # ── R3: Namespace Existence & CI Deployment Target ────────
        for nid, attrs in k8s_workloads + k8s_services:
            ns = attrs.get("namespace")
            if isinstance(ns, str) and ns:
                ns_exists_sym = z3.Bool(f"r3_ns_exists_{nid}")
                _add_fact(ns_exists_sym == (ns in valid_namespaces))
                _track(
                    f"R3_NAMESPACE_EXISTENCE:{nid}",
                    ns_exists_sym == True,
                    file=attrs.get("file"),
                    node_id=nid,
                    expected_bound=sorted(valid_namespaces),
                    actual_value=ns,
                    message=(
                        f"Kubernetes resource '{nid}' targets unknown namespace '{ns}' "
                        f"which is neither Terraform-defined nor an approved system namespace."
                    ),
                    remediation_hint=(
                        f"Provision namespace '{ns}' in iac/ or target an existing valid namespace."
                    ),
                )

        for job_id, jattrs in ci_jobs:
            target_ns = jattrs.get("target_namespace") or jattrs.get("namespace")
            if isinstance(target_ns, str) and target_ns and "${{" not in target_ns:
                ci_ns_sym = z3.Bool(f"r3_ci_ns_{job_id}")
                _add_fact(ci_ns_sym == (target_ns in valid_namespaces))
                _track(
                    f"R3_INVALID_CI_TARGET:{job_id}:namespace",
                    ci_ns_sym == True,
                    file=jattrs.get("file"),
                    node_id=job_id,
                    expected_bound=sorted(valid_namespaces),
                    actual_value=target_ns,
                    message=(
                        f"CI job '{job_id}' targets non-existent namespace '{target_ns}'."
                    ),
                    remediation_hint="Target a Terraform-provisioned or approved system namespace.",
                )

            ci_env = jattrs.get("environment")
            if isinstance(ci_env, str) and ci_env and "${{" not in ci_env:
                allowed_envs = set(ALLOWED_CI_ENVIRONMENTS) | tf_environments
                env_sym = z3.Bool(f"r3_ci_env_{job_id}")
                _add_fact(env_sym == (ci_env in allowed_envs))
                _track(
                    f"R3_INVALID_CI_TARGET:{job_id}:environment",
                    env_sym == True,
                    file=jattrs.get("file"),
                    node_id=job_id,
                    expected_bound=sorted(allowed_envs),
                    actual_value=ci_env,
                    message=(
                        f"CI job '{job_id}' specifies invalid deployment environment '{ci_env}'."
                    ),
                    remediation_hint=f"Use a valid environment ({', '.join(sorted(allowed_envs))}).",
                )

        # ── R4: Cross-Layer Port Parity ───────────────────────────
        for u, v, _, edata in sorted(
            G_staged.edges(keys=True, data=True),
            key=lambda item: (str(item[0]), str(item[1]), str(item[2])),
        ):
            if edata.get("edge_type") != EdgeType.EXPOSES_PORT:
                continue
            svc_attrs = G_staged.nodes[u]
            wl_attrs = G_staged.nodes[v]
            target_ports = svc_attrs.get("target_ports") or []
            container_ports = wl_attrs.get("container_ports") or []
            container_port_names = wl_attrs.get("container_port_names") or []

            for tp in target_ports:
                if isinstance(tp, int):
                    if not container_ports:
                        has_cp_sym = z3.Bool(f"r4_has_cp_{u}_{v}_{tp}")
                        _add_fact(has_cp_sym == False)
                        _track(
                            f"R4_PORT_PARITY:{u}:{v}:{tp}",
                            has_cp_sym == True,
                            file=svc_attrs.get("file"),
                            node_id=u,
                            expected_bound=f"containerPort={tp} on {v}",
                            actual_value=[],
                            message=(
                                f"Service '{u}' exposes targetPort={tp}, but workload '{v}' "
                                f"declares no containerPort."
                            ),
                            remediation_hint=(
                                f"Expose containerPort: {tp} on workload '{v}' or adjust targetPort."
                            ),
                        )
                    else:
                        tp_sym = z3.Int(f"r4_tp_{u}_{v}_{tp}")
                        _add_fact(tp_sym == tp)
                        parity_expr = z3.Or([tp_sym == int(cp) for cp in container_ports])
                        _track(
                            f"R4_PORT_PARITY:{u}:{v}:{tp}",
                            parity_expr,
                            file=svc_attrs.get("file"),
                            node_id=u,
                            expected_bound=container_ports,
                            actual_value=tp,
                            message=(
                                f"Port parity mismatch: Service '{u}' has targetPort={tp}, "
                                f"while workload '{v}' exposes containerPorts={container_ports}."
                            ),
                            remediation_hint=(
                                f"Update targetPort on '{u}' to match {container_ports} "
                                f"or expose containerPort {tp} on '{v}'."
                            ),
                        )
                elif isinstance(tp, str):
                    name_ok_sym = z3.Bool(f"r4_named_tp_{u}_{v}_{tp}")
                    _add_fact(name_ok_sym == (tp in container_port_names))
                    _track(
                        f"R4_PORT_PARITY:{u}:{v}:{tp}",
                        name_ok_sym == True,
                        file=svc_attrs.get("file"),
                        node_id=u,
                        expected_bound=container_port_names,
                        actual_value=tp,
                        message=(
                            f"Named port parity mismatch: Service '{u}' targets port '{tp}', "
                            f"not found on workload '{v}' ({container_port_names})."
                        ),
                        remediation_hint=f"Define named port '{tp}' on '{v}' or use numeric port.",
                    )

        # ── R5: CI/CD Integrity & Staged Infrastructure Paths ─────
        valid_dirs: set[str] = {"iac", "k8s"}
        for _, d in tf_modules + tf_resources + tf_vars:
            tf_dir = d.get("directory")
            if isinstance(tf_dir, str) and tf_dir and not _has_path_traversal(tf_dir):
                rel = "" if tf_dir == "." else tf_dir.strip("/")
                full = f"iac/{rel}".rstrip("/")
                valid_dirs.add(full)
                for parent in Path(full).parents:
                    p_str = parent.as_posix()
                    if p_str != ".":
                        valid_dirs.add(p_str)

        for _, d in k8s_workloads + k8s_services:
            kf = d.get("file")
            if isinstance(kf, str) and kf and not _has_path_traversal(kf):
                parent_rel = Path(kf).parent.as_posix()
                full = "k8s" if parent_rel == "." else f"k8s/{parent_rel}"
                valid_dirs.add(full)
                for parent in Path(full).parents:
                    p_str = parent.as_posix()
                    if p_str != ".":
                        valid_dirs.add(p_str)

        if self.iac_root and self.iac_root.exists():
            for p in self.iac_root.rglob("*"):
                if p.is_dir() and ".terraform" not in p.parts:
                    rel = p.relative_to(self.iac_root).as_posix()
                    valid_dirs.add("iac" if rel == "." else f"iac/{rel}")

        if self.k8s_root and self.k8s_root.exists():
            for p in self.k8s_root.rglob("*"):
                if p.is_dir():
                    rel = p.relative_to(self.k8s_root).as_posix()
                    valid_dirs.add("k8s" if rel == "." else f"k8s/{rel}")

        for job_id, jattrs in ci_jobs:
            wds = list(jattrs.get("working_directories") or [])
            if not wds and jattrs.get("working_directory"):
                wds = [str(jattrs["working_directory"])]

            for wd in wds:
                wd_str = str(wd)
                clean_wd = wd_str.strip().lstrip("./").rstrip("/")
                if _has_path_traversal(wd_str):
                    wd_valid = False
                elif clean_wd == "iac" or clean_wd.startswith("iac/") or clean_wd == "k8s" or clean_wd.startswith("k8s/"):
                    wd_valid = clean_wd in valid_dirs
                else:
                    wd_valid = True

                wd_sym = z3.Bool(f"r5_wd_{job_id}_{clean_wd}")
                _add_fact(wd_sym == wd_valid)
                _track(
                    f"R5_CICD_INTEGRITY:{job_id}:{clean_wd}",
                    wd_sym == True,
                    file=jattrs.get("file"),
                    node_id=job_id,
                    expected_bound=sorted(valid_dirs),
                    actual_value=wd_str,
                    message=(
                        f"CI job '{job_id}' references invalid or non-existent "
                        f"working directory '{wd_str}'."
                    ),
                    remediation_hint=(
                        "Point working-directory to a valid iac/ or k8s/ directory."
                    ),
                )

        # Reject invalid/traversal paths in staged infrastructure nodes or workflow push_paths
        for nid, d in tf_modules + tf_resources + tf_vars + k8s_workloads + k8s_services:
            fpath = d.get("file")
            if isinstance(fpath, str) and _has_path_traversal(fpath):
                path_sym = z3.Bool(f"r5_path_{nid}")
                _add_fact(path_sym == False)
                _track(
                    f"R5_INVALID_STAGED_PATH:{nid}",
                    path_sym == True,
                    file=fpath,
                    node_id=nid,
                    expected_bound="relative path inside plane root without '..'",
                    actual_value=fpath,
                    message=f"Staged resource '{nid}' uses invalid path '{fpath}'.",
                    remediation_hint="Use a relative path confined to the workspace root.",
                )

        for wf_id, wattrs in ci_workflows:
            for p_pat in (wattrs.get("push_paths") or []) + (wattrs.get("pull_request_paths") or []):
                p_str = str(p_pat).strip()
                if _has_path_traversal(p_str):
                    pat_valid = False
                else:
                    # Check explicit non-wildcard iac/... or k8s/... prefixes
                    stripped = p_str.rstrip("*").rstrip("/")
                    if (
                        "*" not in stripped
                        and (stripped.startswith("iac/") or stripped.startswith("k8s/"))
                    ):
                        # Valid if it's a known dir or parent of a known file
                        known_files = {
                            f"iac/{d.get('file')}"
                            for _, d in tf_modules + tf_resources + tf_vars
                            if d.get("file")
                        } | {
                            f"k8s/{d.get('file')}"
                            for _, d in k8s_workloads + k8s_services
                            if d.get("file")
                        }
                        pat_valid = (stripped in valid_dirs) or (stripped in known_files)
                    else:
                        pat_valid = True

                if not pat_valid:
                    pat_sym = z3.Bool(f"r5_wf_path_{wf_id}_{p_str}")
                    _add_fact(pat_sym == False)
                    _track(
                        f"R5_INVALID_STAGED_PATH:{wf_id}:{p_str}",
                        pat_sym == True,
                        file=wattrs.get("file"),
                        node_id=wf_id,
                        expected_bound=sorted(valid_dirs),
                        actual_value=p_str,
                        message=(
                            f"Workflow '{wf_id}' watches non-existent infrastructure path '{p_str}'."
                        ),
                        remediation_hint="Update workflow paths filter to match existing iac/ or k8s/ paths.",
                    )

        # ── R6: RBAC Platform Isolation ───────────────────────────
        if role == "student":
            rbac_targets: list[tuple[str, dict[str, Any], str]] = []
            if delta is not None:
                for nid, attrs in sorted(delta.added_nodes.items()):
                    if _is_platform_node(nid, attrs):
                        rbac_targets.append((nid, attrs, "add"))
                for nid in sorted(delta.modified_nodes.keys()):
                    attrs = dict(G_staged.nodes[nid]) if G_staged.has_node(nid) else {}
                    if _is_platform_node(nid, attrs):
                        rbac_targets.append((nid, attrs, "modify"))
                for nid, attrs in sorted(delta.removed_nodes.items()):
                    if _is_platform_node(nid, attrs):
                        rbac_targets.append((nid, attrs, "delete"))

            explicit_target = ctx.get("target_node") or ctx.get("target_namespace")
            if explicit_target and _is_platform_node(str(explicit_target), {}):
                rbac_targets.append((str(explicit_target), {}, "modify"))

            for nid, attrs, op in rbac_targets:
                rbac_sym = z3.Bool(f"r6_rbac_{nid}")
                _add_fact(rbac_sym == False)
                _track(
                    f"R6_RBAC_ISOLATION:{nid}",
                    rbac_sym == True,
                    file=attrs.get("file"),
                    node_id=nid,
                    expected_bound="guide or admin role required for platform tier",
                    actual_value=f"student attempted to {op} '{nid}'",
                    message=(
                        f"RBAC violation: Student role cannot {op} platform-tier "
                        f"resource '{nid}'."
                    ),
                    remediation_hint=(
                        "Target a student-tier namespace (e.g. idp-student-*) or escalate to guide/admin."
                    ),
                )

        # ── R7: Container Security & Resource Limits ──────────────
        for wl_id, attrs in k8s_workloads:
            wl_file = attrs.get("file")
            host_net = bool(attrs.get("host_network", False))
            hn_sym = z3.Bool(f"r7_host_network_{wl_id}")
            _add_fact(hn_sym == host_net)
            _track(
                f"R7_CONTAINER_SECURITY_HOST_NETWORK:{wl_id}",
                z3.Not(hn_sym),
                file=wl_file,
                node_id=wl_id,
                expected_bound=False,
                actual_value=host_net,
                message=f"Workload '{wl_id}' uses hostNetwork=True, which is forbidden.",
                remediation_hint="Remove hostNetwork or set spec.template.spec.hostNetwork: false.",
            )

            sec_containers = (attrs.get("security_context") or {}).get("containers", {})
            for cname, csec in sorted(sec_containers.items()):
                is_priv = bool(csec.get("privileged", False))
                priv_sym = z3.Bool(f"r7_privileged_{wl_id}_{cname}")
                _add_fact(priv_sym == is_priv)
                _track(
                    f"R7_CONTAINER_SECURITY_PRIVILEGED:{wl_id}:{cname}",
                    z3.Not(priv_sym),
                    file=wl_file,
                    node_id=wl_id,
                    expected_bound=False,
                    actual_value=is_priv,
                    message=(
                        f"Container '{cname}' in workload '{wl_id}' sets privileged=True, "
                        f"which violates container security policy."
                    ),
                    remediation_hint="Set securityContext.privileged: false.",
                )

            if attrs.get("has_containers"):
                container_names = attrs.get("container_names") or ["default"]
                limits = attrs.get("resource_limits") or {}
                for cname in container_names:
                    clims = limits.get(cname) or {}
                    has_cpu = bool(clims.get("cpu"))
                    has_mem = bool(clims.get("memory"))

                    cpu_sym = z3.Bool(f"r7_cpu_limit_{wl_id}_{cname}")
                    _add_fact(cpu_sym == has_cpu)
                    _track(
                        f"R7_CONTAINER_SECURITY_CPU_LIMIT:{wl_id}:{cname}",
                        cpu_sym == True,
                        file=wl_file,
                        node_id=wl_id,
                        expected_bound="explicit resources.limits.cpu",
                        actual_value=clims.get("cpu"),
                        message=(
                            f"Container '{cname}' in workload '{wl_id}' is missing explicit CPU limits."
                        ),
                        remediation_hint="Add resources.limits.cpu (e.g. '500m') to the container spec.",
                    )

                    mem_sym = z3.Bool(f"r7_mem_limit_{wl_id}:{cname}")
                    _add_fact(mem_sym == has_mem)
                    _track(
                        f"R7_CONTAINER_SECURITY_MEMORY_LIMIT:{wl_id}:{cname}",
                        mem_sym == True,
                        file=wl_file,
                        node_id=wl_id,
                        expected_bound="explicit resources.limits.memory",
                        actual_value=clims.get("memory"),
                        message=(
                            f"Container '{cname}' in workload '{wl_id}' is missing explicit memory limits."
                        ),
                        remediation_hint="Add resources.limits.memory (e.g. '512Mi') to the container spec.",
                    )

        # ── Solve & Extract MUS Counterexamples ───────────────────
        status = solver.check()
        if status == z3.sat:
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return VerificationResult(
                sat=True,
                risk_tier="LOW",
                summary="Verification successful",
                impact_paths=[],
                violations=[],
                verification_ms=elapsed_ms,
                delta=delta,
            )

        raw_core = solver.unsat_core()
        mus_ids = self.minimize_unsat_core(background_facts, tracked_exprs, raw_core)

        violations: list[CounterexampleWitness] = []
        for rule_id in mus_ids:
            entry = witness_catalog.get(rule_id, {})
            violations.append(
                CounterexampleWitness(
                    property_name=rule_id,
                    rule_id=rule_id,
                    message=entry.get("message", f"Policy invariant {rule_id} violated."),
                    node_id=entry.get("node_id"),
                    file=entry.get("file"),
                    expected_bound=entry.get("expected_bound"),
                    actual_value=entry.get("actual_value"),
                    violating_values={
                        "expected_bound": entry.get("expected_bound"),
                        "actual_value": entry.get("actual_value"),
                        "file": entry.get("file"),
                    },
                    remediation_hint=entry.get("remediation_hint"),
                )
            )

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return VerificationResult(
            sat=False,
            risk_tier="HIGH",
            summary=f"Verification failed with {len(violations)} MUS policy violation(s).",
            impact_paths=[],
            violations=violations,
            verification_ms=elapsed_ms,
            delta=delta,
        )
