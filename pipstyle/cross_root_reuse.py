"""
Cross-root reuse helpers (R2 newer bit -> R1 older bit) for cross-subgraph runs.

See experimenting_cross_frontier/cross_subgraph_reuse_plan.md.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set


def subtree_name_ids_under_root(
    root_name_id: int,
    forwards_name: Dict[int, List[int]],
) -> Set[int]:
    """
    Name-ids in the transitive closure following dependency edges
    (parent name_id -> children it depends on), starting at the root package.
    """
    out: Set[int] = set()
    stack = [root_name_id]
    while stack:
        u = stack.pop()
        if u in out:
            continue
        out.add(u)
        for v in forwards_name.get(u, ()):
            if v not in out:
                stack.append(v)
    return out


def build_s_common_forced_pins(
    mapping_name_to_node: Dict[int, int],
    forwards_name: Dict[int, List[int]],
    root_name_id: int,
) -> Dict[int, int]:
    """
    Forced pins for identifiers outside the root's resolved subtree (S_common).
    Does not pin root_name_id — the provider pins the older root separately.
    """
    c2 = subtree_name_ids_under_root(root_name_id, forwards_name)
    pins: Dict[int, int] = {}
    for name_id, node_id in mapping_name_to_node.items():
        if name_id == root_name_id:
            continue
        if name_id in c2:
            continue
        pins[name_id] = node_id
    return pins


def reuse_outcome_label_when_root_unseen(
    prev_resolved: bool,
    prev_depth: int,
    prev_failure: Optional[str],
) -> Optional[str]:
    """
    If root_name_id never entered constraints on the prior run, return a reuse
    label when we may copy the qualitative outcome; else None.

    True+reached is handled separately (S_common pin + fallback).
    """
    if prev_resolved:
        if prev_depth >= 0:
            return None
        return "reuse_true_not_reached"
    fr = prev_failure or ""
    if fr in ("cache_hit", "exception"):
        return None
    if fr == "impossible":
        return "reuse_impossible"
    if fr in ("too_deep", "too_large"):
        return f"reuse_heuristic_{fr}"
    return None


def should_try_s_common_pin(
    prev_resolved: bool,
    prev_depth: int,
    prev_root_name_id_seen: bool,
    reuse_snapshot: Optional[Dict[str, Any]],
) -> bool:
    """True if prior run was True+reached and we have snapshot data to build pins."""
    if not prev_resolved or prev_depth < 0:
        return False
    if not prev_root_name_id_seen:
        return False
    if not reuse_snapshot:
        return False
    return True
