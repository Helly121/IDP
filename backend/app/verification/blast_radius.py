"""
Differential Causal Blast-Radius & Impact Diffusion Scorer.

Computes an objective risk score R in [0, 100] over the structural graph delta
Delta G = G_staged (-) G_base using damped personalized impact diffusion on the
union dependency graph G_union = G_base U G_staged.
"""

from __future__ import annotations

import math
from typing import Any

import networkx as nx

from app.core.config import settings
from app.verification.models import (
    BlastRadiusReport,
    EDGE_CRITICALITY,
    EdgeType,
    GraphDelta,
    NodeType,
)

# Operation severity factors (alpha_op)
OPERATION_FACTORS: dict[str, float] = {
    "DELETE": 1.0,
    "MODIFY": 0.65,
    "ADD": 0.35,
}

# Edge types along which reverse dependency impact propagates (0.5 * gamma)
REVERSE_PROPAGATION_EDGE_TYPES: frozenset[str] = frozenset(
    {
        EdgeType.PROVISIONS.value,
        EdgeType.DEPENDS_ON.value,
        EdgeType.TARGETS_NS.value,
    }
)

SECURITY_SENSITIVE_ATTRIBUTES: frozenset[str] = frozenset(
    {
        "privileged",
        "host_network",
        "hostNetwork",
        "security_context",
        "securityContext",
        "secrets",
        "role",
        "permissions",
        "rbac",
    }
)

CAPACITY_SENSITIVE_ATTRIBUTES: frozenset[str] = frozenset(
    {
        "max_pods",
        "replicas",
        "cpu_limit",
        "memory_limit",
        "resource_limits",
        "hard_limits",
        "limits",
    }
)

_DEFAULT_MAX_ITERATIONS = 50
_DEFAULT_TOLERANCE = 1e-6
_SATURATION_SCALE = 3.0


def classify_risk_tier(score: float) -> str:
    """Deterministically map a normalized risk score in [0, 100] to a risk tier."""
    if score < 25.0:
        return "LOW"
    if score < 55.0:
        return "MEDIUM"
    if score < 80.0:
        return "HIGH"
    return "CRITICAL"


def _edge_type_str(edata: dict[str, Any]) -> str:
    et = edata.get("edge_type")
    if hasattr(et, "value"):
        return str(et.value)
    return str(et or EdgeType.DEPENDS_ON.value)


def _edge_weight(edata: dict[str, Any]) -> float:
    w = edata.get("weight")
    if isinstance(w, (int, float)) and w > 0:
        return min(float(w), 1.0)
    et_str = _edge_type_str(edata)
    for et in EdgeType:
        if et.value == et_str:
            return EDGE_CRITICALITY[et]
    return 0.5


def _node_type_str(attrs: dict[str, Any]) -> str:
    nt = attrs.get("node_type")
    if hasattr(nt, "value"):
        return str(nt.value)
    return str(nt or "unknown")


def _tier_factor(node_id: str, attrs: dict[str, Any]) -> float:
    """Compute tier/criticality multiplier: platform > shared > student."""
    labels = attrs.get("labels") if isinstance(attrs.get("labels"), dict) else {}
    tier = str(attrs.get("tier") or labels.get("idp.academic/tier") or "").lower()
    name = str(attrs.get("name") or "")
    ns = str(attrs.get("namespace_name") or attrs.get("namespace") or "")
    ntype = _node_type_str(attrs)

    if (
        tier == "platform"
        or "idp_platform" in node_id
        or "idp-platform" in node_id
        or name in ("idp_platform", "idp-platform")
        or ns == "idp-platform"
    ):
        return 2.6
    if (
        tier == "shared"
        or "shared" in node_id
        or "shared" in name
        or ntype
        in (
            NodeType.CI_WORKFLOW.value,
            NodeType.CI_SECRET.value,
            NodeType.TF_RESOURCE.value,
            NodeType.K8S_SERVICE.value,
        )
    ):
        return 1.5
    if tier == "student" or "student" in node_id or "student" in ns:
        return 0.8
    return 1.1


def _extract_meaningful_attrs(attrs: dict[str, Any]) -> list[str]:
    """Extract sensitivity-relevant attribute names for ADD/DELETE without inflating benign defaults."""
    if not isinstance(attrs, dict):
        return []
    relevant: list[str] = []
    for k, v in sorted(attrs.items()):
        if k in ("host_network", "hostNetwork", "privileged") and not v:
            continue
        if k in ("security_context", "securityContext", "secrets") and not v:
            continue
        if k in SECURITY_SENSITIVE_ATTRIBUTES or k in CAPACITY_SENSITIVE_ATTRIBUTES:
            relevant.append(k)
    return relevant


def _attribute_sensitivity_factor(changed_attrs: list[str]) -> float:
    """Compute sensitivity boost from changed security and capacity attributes."""
    if not changed_attrs:
        return 1.0
    boost = 0.0
    for attr in sorted(set(changed_attrs)):
        if attr in SECURITY_SENSITIVE_ATTRIBUTES:
            boost += 0.45
        elif attr in CAPACITY_SENSITIVE_ATTRIBUTES:
            boost += 0.25
        else:
            boost += 0.05
    return 1.0 + boost


def build_union_graph(
    G_base: nx.MultiDiGraph,
    G_staged: nx.MultiDiGraph,
) -> nx.MultiDiGraph:
    """
    Construct G_union = G_base U G_staged preserving deleted baseline nodes/edges
    and avoiding duplicate edges.
    """
    union = nx.MultiDiGraph()

    all_nodes = sorted(
        set(str(n) for n in G_base.nodes()) | set(str(n) for n in G_staged.nodes())
    )
    for nid in all_nodes:
        in_base = G_base.has_node(nid)
        in_staged = G_staged.has_node(nid)
        merged: dict[str, Any] = {}
        if in_base:
            merged.update(dict(G_base.nodes[nid]))
        if in_staged:
            merged.update(dict(G_staged.nodes[nid]))
        merged["graph_origin"] = (
            "both" if (in_base and in_staged) else ("staged" if in_staged else "base")
        )
        union.add_node(nid, **merged)

    seen_edges: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for origin_name, g in (("base", G_base), ("staged", G_staged)):
        for u, v, k, d in sorted(
            g.edges(keys=True, data=True),
            key=lambda item: (str(item[0]), str(item[1]), str(item[2])),
        ):
            attrs = dict(d)
            et_str = _edge_type_str(attrs)
            attrs["edge_type"] = et_str
            attrs["weight"] = _edge_weight(attrs)
            ek = (str(u), str(v), et_str, str(k))
            if ek in seen_edges:
                attrs["graph_origin"] = "both"
                seen_edges[ek].update(attrs)
            else:
                attrs["graph_origin"] = origin_name
                seen_edges[ek] = attrs

    for (u, v, et_str, k), attrs in sorted(seen_edges.items()):
        union.add_edge(u, v, key=f"{et_str}:{k}", **attrs)

    return union


def _iter_changed_specs(delta: GraphDelta) -> list[tuple[str, str, list[str]]]:
    """Extract (node_id, operation, changed_attrs) tuples from upstream GraphDelta."""
    specs: list[tuple[str, str, list[str]]] = []

    for item in sorted(delta.removed_nodes, key=lambda d: str(d.get("node_id", ""))):
        nid = str(item.get("node_id", ""))
        attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
        if nid:
            specs.append((nid, "DELETE", _extract_meaningful_attrs(attrs)))

    for item in sorted(delta.modified_nodes, key=lambda d: str(d.get("node_id", ""))):
        nid = str(item.get("node_id", ""))
        changes = item.get("changes") if isinstance(item.get("changes"), dict) else {}
        if nid:
            specs.append((nid, "MODIFY", sorted(str(k) for k in changes.keys())))

    for item in sorted(delta.added_nodes, key=lambda d: str(d.get("node_id", ""))):
        nid = str(item.get("node_id", ""))
        attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
        if nid:
            specs.append((nid, "ADD", _extract_meaningful_attrs(attrs)))

    seen_ids = {nid for nid, _, _ in specs}
    for edge_list, op in (
        (delta.added_edges, "ADD"),
        (delta.removed_edges, "DELETE"),
        (delta.modified_edges, "MODIFY"),
    ):
        for edge_entry in edge_list:
            src = str(edge_entry.get("source", ""))
            if src and src not in seen_ids:
                seen_ids.add(src)
                specs.append((src, op, []))

    return specs


def compute_blast_radius(
    G_base: nx.MultiDiGraph,
    G_staged: nx.MultiDiGraph,
    delta: GraphDelta,
    gamma: float | None = None,
    *,
    max_iterations: int = _DEFAULT_MAX_ITERATIONS,
    tolerance: float = _DEFAULT_TOLERANCE,
) -> BlastRadiusReport:
    """
    Compute damped personalized impact diffusion over G_union = G_base U G_staged
    for the structural diff Delta G, returning a BlastRadiusReport with risk score
    in [0, 100], tier classification, and top-5 dependency traces.
    """
    effective_gamma = settings.BLAST_RADIUS_GAMMA if gamma is None else float(gamma)
    if not (0.0 < effective_gamma < 1.0):
        raise ValueError(f"gamma must satisfy 0 < gamma < 1, got {effective_gamma}")

    union = build_union_graph(G_base, G_staged)
    changed_specs = _iter_changed_specs(delta)

    # 1. Seed impact vector s_0(v) for changed nodes in Delta G
    seeds: dict[str, float] = {}
    seed_ops: dict[str, str] = {}
    breakdown: list[dict[str, Any]] = []

    for nid, op, changed_attrs in changed_specs:
        if not union.has_node(nid):
            continue
        node_attrs = dict(union.nodes[nid])
        alpha_op = OPERATION_FACTORS[op]
        t_factor = _tier_factor(nid, node_attrs)
        a_factor = _attribute_sensitivity_factor(changed_attrs)
        seed_val = alpha_op * t_factor * a_factor

        if nid not in seeds or seed_val > seeds[nid]:
            seeds[nid] = seed_val
            seed_ops[nid] = op

        breakdown.append(
            {
                "node_id": nid,
                "node_type": _node_type_str(node_attrs),
                "operation": op,
                "operation_factor": alpha_op,
                "tier_factor": round(t_factor, 4),
                "attribute_factor": round(a_factor, 4),
                "changed_attributes": changed_attrs,
                "seed_impact": round(seed_val, 4),
            }
        )

    if not seeds:
        return BlastRadiusReport(
            changed_nodes=[],
            affected_nodes=[],
            affected_edges=[],
            risk_score=0.0,
            risk_tier="LOW",
            total_impact=0.0,
            impacted_nodes=[],
            impact_paths=[],
            iterations=0,
            converged=True,
            blocked=False,
            summary="No infrastructure changes detected.",
            details={"gamma": effective_gamma, "breakdown": []},
        )

    # 2. Build forward and reverse transition maps on G_union
    all_node_ids = sorted(str(n) for n in union.nodes())
    fwd_transitions: dict[str, list[tuple[str, float, str, float]]] = {
        n: [] for n in all_node_ids
    }
    rev_transitions: dict[str, list[tuple[str, float, str, float]]] = {
        n: [] for n in all_node_ids
    }

    for u in all_node_ids:
        out_edges = sorted(
            union.out_edges(u, keys=True, data=True),
            key=lambda item: (str(item[1]), str(item[2])),
        )
        if out_edges:
            weights = [_edge_weight(d) for _, _, _, d in out_edges]
            w_sum = sum(weights)
            w_max = max(weights)
            for (_, v, _, d), w in zip(out_edges, weights):
                v_str = str(v)
                et_str = _edge_type_str(d)
                prob = (w / w_sum) * w_max if w_sum > 0 else 0.0
                fwd_transitions[u].append((v_str, prob, et_str, w))

        in_edges = sorted(
            union.in_edges(u, keys=True, data=True),
            key=lambda item: (str(item[0]), str(item[2])),
        )
        eligible_rev = [
            (str(src), d)
            for src, _, _, d in in_edges
            if _edge_type_str(d) in REVERSE_PROPAGATION_EDGE_TYPES
        ]
        if eligible_rev:
            rev_weights = [_edge_weight(d) for _, d in eligible_rev]
            rw_sum = sum(rev_weights)
            rw_max = max(rev_weights)
            for (src_str, d), w in zip(eligible_rev, rev_weights):
                et_str = _edge_type_str(d)
                prob = (w / rw_sum) * rw_max if rw_sum > 0 else 0.0
                rev_transitions[u].append((src_str, prob, et_str, w))

    # 3. Damped personalized impact diffusion (forward gamma, reverse 0.5 * gamma)
    gamma_rev = 0.5 * effective_gamma
    i_fwd: dict[str, float] = {n: seeds.get(n, 0.0) for n in all_node_ids}
    i_rev: dict[str, float] = {n: seeds.get(n, 0.0) for n in all_node_ids}

    iterations = 0
    converged = False
    for it in range(1, max_iterations + 1):
        iterations = it
        next_fwd = {n: seeds.get(n, 0.0) for n in all_node_ids}
        next_rev = {n: seeds.get(n, 0.0) for n in all_node_ids}

        for u in all_node_ids:
            u_fwd = i_fwd[u]
            if u_fwd > 0:
                for v_str, prob, _, _ in fwd_transitions[u]:
                    next_fwd[v_str] += effective_gamma * prob * u_fwd

            u_rev = i_rev[u]
            if u_rev > 0:
                for src_str, prob, _, _ in rev_transitions[u]:
                    next_rev[src_str] += gamma_rev * prob * u_rev

        max_diff = 0.0
        for n in all_node_ids:
            df = abs(next_fwd[n] - i_fwd[n])
            dr = abs(next_rev[n] - i_rev[n])
            if df > max_diff:
                max_diff = df
            if dr > max_diff:
                max_diff = dr

        i_fwd = next_fwd
        i_rev = next_rev

        if max_diff <= tolerance:
            converged = True
            break

    final_impact: dict[str, float] = {}
    for n in all_node_ids:
        val = i_fwd[n] + i_rev[n] - seeds.get(n, 0.0)
        if val > 1e-9:
            final_impact[n] = val

    total_impact = sum(final_impact.values())
    raw_score = 100.0 * (1.0 - math.exp(-total_impact / _SATURATION_SCALE))
    risk_score = round(min(100.0, max(0.0, raw_score)), 2)
    risk_tier = classify_risk_tier(risk_score)
    blocked = risk_score >= settings.BLAST_RADIUS_BLOCK_THRESHOLD

    ranked_nodes = sorted(
        final_impact.items(),
        key=lambda item: (-round(item[1], 9), item[0]),
    )
    impacted_nodes = [
        {
            "node_id": nid,
            "node_type": _node_type_str(union.nodes[nid]),
            "impact": round(score, 4),
            "operation": seed_ops.get(nid),
        }
        for nid, score in ranked_nodes
    ]
    affected_nodes = [nid for nid, _ in ranked_nodes]

    # 4. Extract top-5 highest-impact dependency traces (cycle-safe BFS)
    candidate_traces: list[dict[str, Any]] = []
    seen_trace_keys: set[tuple[str, str, str, str]] = set()

    for src in sorted(seeds.keys()):
        src_op = seed_ops[src]
        src_type = _node_type_str(union.nodes[src])

        for direction, adj, d_factor in (
            ("forward", fwd_transitions, effective_gamma),
            ("reverse", rev_transitions, gamma_rev),
        ):
            visited = {src}
            queue: list[tuple[str, int]] = [(src, 0)]
            while queue:
                curr, depth = queue.pop(0)
                if depth >= 3:
                    continue
                for nxt, prob, et_str, w in adj[curr]:
                    trace_key = (curr, et_str, nxt, direction)
                    if trace_key not in seen_trace_keys:
                        seen_trace_keys.add(trace_key)
                        tgt_type = _node_type_str(union.nodes[nxt])
                        step_impact = final_impact.get(curr, 0.0) * d_factor * prob
                        candidate_traces.append(
                            {
                                "source_node": curr,
                                "source_type": _node_type_str(union.nodes[curr]),
                                "edge_type": et_str,
                                "weight": w,
                                "impacted_node": nxt,
                                "impacted_type": tgt_type,
                                "direction": direction,
                                "operation": src_op if curr == src else None,
                                "origin_seed": src,
                                "origin_type": src_type,
                                "impact_score": round(step_impact, 4),
                                "trace": f"{curr} -> {et_str} -> {nxt}",
                            }
                        )
                    if nxt not in visited:
                        visited.add(nxt)
                        queue.append((nxt, depth + 1))

    candidate_traces.sort(
        key=lambda t: (
            -t["impact_score"],
            t["source_node"],
            t["edge_type"],
            t["impacted_node"],
            t["direction"],
        )
    )
    top_traces = candidate_traces[:5]

    summary = (
        f"Blast-radius score {risk_score:.2f} ({risk_tier}) across "
        f"{len(impacted_nodes)} node(s) from {len(seeds)} changed resource(s)."
    )

    return BlastRadiusReport(
        changed_nodes=sorted(seeds.keys()),
        affected_nodes=affected_nodes,
        affected_edges=top_traces,
        risk_score=risk_score,
        risk_tier=risk_tier,
        total_impact=round(total_impact, 4),
        impacted_nodes=impacted_nodes,
        impact_paths=top_traces,
        iterations=iterations,
        converged=converged,
        blocked=blocked,
        summary=summary,
        details={
            "gamma": effective_gamma,
            "block_threshold": settings.BLAST_RADIUS_BLOCK_THRESHOLD,
            "breakdown": breakdown,
        },
    )
