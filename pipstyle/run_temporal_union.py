#!/usr/bin/env python3
"""
Run temporal union analysis for a subgraph across multiple root bits.

For each package present in the union of selected bit-node sets, build:
temporal[package] = sorted list of (time, version_node_id, depth, outcome)

and write one CSV row per package with the serialized tuple list.

Per-bit node sets: try loading from the frontiers collection (frontiers DB, then
pypi_dump fallback), same naming as run_across_subgraphs; if that fails, stream
edges from the subgraph collection.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    from pymongo import MongoClient

    _HAS_PYMONGO = True
except ImportError:
    _HAS_PYMONGO = False

try:
    from tqdm import tqdm
except ImportError:
    def tqdm(iterable, desc=None, **kwargs):
        return iterable

from packaging.utils import canonicalize_name

from pipstyle import ResolutionRunner, load_context
from pipstyle.provider import (
    INTERSECTION_STRATEGY_LIST,
    INTERSECTION_STRATEGY_SET,
    INTERSECTION_STRATEGY_SET_EARLY,
    PREFERENCE_STRATEGY_CANDIDATE_COUNT,
    PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT,
    PREFERENCE_STRATEGY_ORIGINAL,
)
from pipstyle.run_frontiers import (
    collect_subgraph_nodes_for_bit,
    load_root_from_meta,
)
from pipstyle.resolvelib.resolvers.exceptions import ResolverException


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=(
            "Build package-level temporal tuples across selected subgraph root bits."
        )
    )
    ap.add_argument("--mongo-uri", default="mongodb://localhost:27017", help="MongoDB connection URI")
    ap.add_argument("--pypi-db", default="pypi_dump", help="Database name for PyPI collections")
    ap.add_argument(
        "--frontiers-db",
        default="frontiers",
        help="Database name for precomputed frontiers collections (try before streaming edges)",
    )
    ap.add_argument("--subgraphs-db", default="subgraphs", help="Database name for subgraph collections")
    ap.add_argument("--subgraph", required=True, help="Subgraph collection name (e.g. selenium_subgraph)")
    ap.add_argument(
        "--root-bit-indices",
        type=int,
        nargs="+",
        required=True,
        help="Root version bit indices (0..nbits-1).",
    )
    ap.add_argument("--mask-field", default="roots_bits", help="Field used for bit filter on edges")
    ap.add_argument("--meta-coll", default=None, help="Meta collection name (default: <subgraph>__meta)")
    ap.add_argument("--subgraph-batch-size", type=int, default=100_000, help="Batch size when streaming subgraph edges")
    ap.add_argument(
        "--frontiers-collection",
        type=str,
        default=None,
        help=(
            "Frontiers collection base name. Per-bit collection is '<base>_<bit>' if set, else "
            "'<subgraph>_<bit>_frontiers'. Tried in frontiers DB then pypi_dump; on failure, edges are streamed."
        ),
    )

    ap.add_argument("--output-dir", default="output_temporal_union", help="Output directory for CSV")
    ap.add_argument("--output-file", default=None, help="Output CSV filename (default: <subgraph>_temporal_union.csv)")

    ap.add_argument(
        "--enable-negative-cache",
        action="store_true",
        help="Enable negative cache in ResolutionRunner (default disabled).",
    )
    ap.add_argument(
        "--naive",
        action="store_true",
        help=(
            "Skip resolution entirely. For in-subgraph versions (first_set), emit "
            "(time=node_time, depth=-1, outcome='true_reached')."
        ),
    )
    ap.add_argument("--chunk-cache-cap", type=int, default=200_000, help="LRU cap for small-chunk cache")
    ap.add_argument("--chunk-large-cache-cap", type=int, default=20_000, help="LRU cap for large-chunk cache")
    ap.add_argument("--header-cache-cap", type=int, default=500_000, help="LRU cap for header cache")
    ap.add_argument(
        "--chunk-cache-size-threshold",
        type=int,
        default=200,
        help="Only cache chunk 0 in small cache when len(dst_ids) < this (default 200)",
    )
    ap.add_argument(
        "--preference-strategy",
        type=str,
        default=PREFERENCE_STRATEGY_ORIGINAL,
        choices=[
            PREFERENCE_STRATEGY_ORIGINAL,
            PREFERENCE_STRATEGY_CANDIDATE_COUNT,
            PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT,
        ],
        help="Preference strategy for name_id selection.",
    )
    ap.add_argument(
        "--max-rounds",
        type=int,
        default=200_000,
        help="Maximum resolution rounds (resolvelib).",
    )
    ap.add_argument(
        "--intersection-strategy",
        type=str,
        default=INTERSECTION_STRATEGY_SET,
        choices=[INTERSECTION_STRATEGY_SET, INTERSECTION_STRATEGY_LIST, INTERSECTION_STRATEGY_SET_EARLY],
        help="Intersection strategy for multi-parent requirements.",
    )
    ap.add_argument(
        "--edge-struct-cache-cap",
        type=int,
        default=20_000,
        help="Max number of edges to cache in per-edge structural cache.",
    )
    ap.add_argument(
        "--cache-intersections",
        action="store_true",
        help="Enable per-identifier structural intersection cache.",
    )
    ap.add_argument(
        "--identifier-struct-cache-cap",
        type=int,
        default=20_000,
        help="Max identifier+parents structural cache size.",
    )
    ap.add_argument(
        "--max-rss-delta-gb",
        type=float,
        default=None,
        metavar="GB",
        help="Abort resolution when process RSS grows beyond this delta (GB).",
    )
    ap.add_argument(
        "--memory-grace-seconds",
        type=float,
        default=120.0,
        help="Grace window before RSS checks when max-rss-delta-gb is used.",
    )
    ap.add_argument(
        "--memory-poll-interval-seconds",
        type=float,
        default=3.0,
        help="RSS poll interval after grace window.",
    )
    return ap.parse_args()


def _node_sort_key(node_id: int, node_time: List[Optional[int]]) -> Tuple[int, int]:
    t = node_time[node_id] if 0 <= node_id < len(node_time) and node_time[node_id] is not None else -1
    return int(t), int(node_id)


def _map_failure_to_outcome(failure_reason: str) -> str:
    if failure_reason == "too_large":
        return "false_too_large"
    if failure_reason in ("too_deep", "exception"):
        return "false_too_deep"
    return "false_impossible"


def _load_nodes_from_frontiers_silent(
    frontiers_db: Any,
    pypi_db: Any,
    collection_name: str,
    root_id: int,
) -> Tuple[Set[int], Dict[int, int], str]:
    """
    Load node ids from a frontiers collection without verbose printing.

    Returns:
        (node_ids, node_to_frontier, source_db_label)
    """
    db_attempts = [("frontiers", frontiers_db), ("pypi_dump", pypi_db)]
    errors: List[str] = []
    for db_label, db in db_attempts:
        try:
            coll = db[collection_name]
            count = coll.count_documents({})
            if count == 0:
                raise RuntimeError("collection empty or missing")
            root_doc = coll.find_one({"_id": root_id})
            if not root_doc:
                raise RuntimeError(f"root_id {root_id} not found")
            saved_root_id = root_doc.get("root_id")
            if saved_root_id != root_id:
                raise RuntimeError(
                    f"root mismatch: collection root_id={saved_root_id}, expected {root_id}"
                )
            nodes: Set[int] = set()
            node_to_frontier: Dict[int, int] = {}
            for doc in coll.find({}, {"_id": 1, "frontier": 1}):
                node_id = doc.get("_id")
                if node_id is not None:
                    node_id_i = int(node_id)
                    nodes.add(node_id_i)
                    frontier_val = doc.get("frontier")
                    if frontier_val is not None:
                        node_to_frontier[node_id_i] = int(frontier_val)
            return nodes, node_to_frontier, db_label
        except Exception as exc:
            errors.append(f"{db_label}: {exc}")
    raise RuntimeError("; ".join(errors))


def _pick_naive_depth_for_node(
    *,
    node_id: int,
    version_time: int,
    bits_for_node: Set[int],
    bit_root_info: Dict[int, Tuple[int, int]],
    bit_to_frontier_map: Dict[int, Dict[int, int]],
) -> int:
    """
    Pick naive frontier depth using tuple order:
      1) t_val ascending where t_val=max(version_time, root_time(bit))
      2) bit descending for ties
    """
    tuples: List[Tuple[int, int]] = []
    for bit in bits_for_node:
        _root_id, root_time = bit_root_info[bit]
        t_val = max(version_time, root_time)
        tuples.append((t_val, bit))
    if not tuples:
        return -1

    tuples = sorted(set(tuples), key=lambda x: (x[0], -x[1]))
    _selected_t, selected_bit = tuples[0]
    return int(bit_to_frontier_map.get(selected_bit, {}).get(node_id, -1))


def _resolve_for_version(
    node_id: int,
    version_time: int,
    bits_for_node: Set[int],
    bit_root_info: Dict[int, Tuple[int, int]],
    runner: ResolutionRunner,
    root_name_id: int,
    args: argparse.Namespace,
) -> Tuple[int, int, str]:
    """
    Resolve a version across all (t, bit) tuples for bits that contain this node.

    Root node_id for each bit comes from meta (bit_root_info); it is redundant in the
    tuple list because bit uniquely determines the root. Sort order: t ascending, then
    bit ascending for ties.

    Returns:
        (selected_time, depth, outcome)
    """
    tuples: List[Tuple[int, int]] = []
    for bit in bits_for_node:
        root_id, root_time = bit_root_info[bit]
        t_val = max(version_time, root_time)
        tuples.append((t_val, bit))

    tuples = sorted(set(tuples), key=lambda x: (x[0], x[1]))
    if not tuples:
        return version_time, -1, "false_impossible"

    first_true_not_reached: Optional[Tuple[int, int, str]] = None
    last_failure: Tuple[int, int, str] = (tuples[-1][0], -1, "false_impossible")

    max_rss_delta = None
    if args.max_rss_delta_gb is not None:
        max_rss_delta = int(args.max_rss_delta_gb * (1024 ** 3))

    for t_val, bit in tuples:
        root_id, _root_time = bit_root_info[bit]
        try:
            resolved, depth, _tree, stats = runner.resolve(
                node_id=node_id,
                root_node_id=root_id,
                root_name_id=root_name_id,
                time=t_val,
                debug=False,
                preference_strategy=args.preference_strategy,
                max_rounds=args.max_rounds,
                intersection_strategy=args.intersection_strategy,
                edge_struct_cache_cap=args.edge_struct_cache_cap,
                cache_intersections=args.cache_intersections,
                identifier_struct_cache_cap=args.identifier_struct_cache_cap,
                max_rss_delta=max_rss_delta,
                memory_grace_seconds=args.memory_grace_seconds,
                memory_poll_interval_seconds=args.memory_poll_interval_seconds,
            )
        except RecursionError:
            resolved, depth, stats = False, -1, {"failure_reason": "too_deep"}
        except ResolverException:
            resolved, depth, stats = False, -1, {"failure_reason": "exception"}

        if resolved and depth >= 0:
            return t_val, depth, "true_reached"

        if resolved and depth < 0 and first_true_not_reached is None:
            first_true_not_reached = (t_val, -1, "true_not_reached")

        if not resolved:
            out = _map_failure_to_outcome(str(stats.get("failure_reason", "")))
            last_failure = (t_val, -1, out)

    if first_true_not_reached is not None:
        return first_true_not_reached
    return last_failure


def run() -> None:
    args = parse_args()
    if not _HAS_PYMONGO:
        raise RuntimeError("pymongo is required. Install with: pip install pymongo")

    client = MongoClient(args.mongo_uri)
    pypi_db = client[args.pypi_db]
    frontiers_db = client[args.frontiers_db]
    sub_db = client[args.subgraphs_db]

    subgraph_name = args.subgraph
    meta_name = args.meta_coll or f"{subgraph_name}__meta"
    meta_coll = sub_db[meta_name]
    subgraph_coll = sub_db[subgraph_name]

    bits: List[int] = sorted(set(args.root_bit_indices), reverse=True)
    if not bits:
        raise RuntimeError("--root-bit-indices must contain at least one bit index")

    root_pkg, _root_ver0, _bit0, _root_id0, _nbits = load_root_from_meta(
        meta_coll, subgraph_name, bits[0]
    )
    root_pkg_canon = canonicalize_name(root_pkg)

    print("[load] Loading resolution context from MongoDB ...")
    ctx = load_context(
        mongo_uri=args.mongo_uri,
        pypi_db=args.pypi_db,
        chunk_cache_cap=args.chunk_cache_cap,
        header_cache_cap=args.header_cache_cap,
        chunk_cache_size_threshold=args.chunk_cache_size_threshold,
        chunk_large_cache_cap=args.chunk_large_cache_cap,
    )

    name_to_id = {v: k for k, v in ctx.name_id_to_name.items()}
    root_name_id = name_to_id.get(root_pkg_canon)
    if root_name_id is None:
        raise RuntimeError(f"Root package {root_pkg_canon!r} not found in name_ids.")

    bit_nodes: Dict[int, Set[int]] = {}
    bit_root_info: Dict[int, Tuple[int, int]] = {}
    bit_to_frontier_map: Dict[int, Dict[int, int]] = {}
    node_to_bits: Dict[int, Set[int]] = defaultdict(set)
    frontier_hit_counts: Counter[str] = Counter()
    edge_stream_bits: List[int] = []
    frontier_failures: List[Tuple[int, str]] = []

    for bit in bits:
        root_pkg_b, _root_ver_b, bit_index_b, root_id_b, _nbits_b = load_root_from_meta(
            meta_coll, subgraph_name, bit
        )
        if root_pkg_b != root_pkg:
            raise RuntimeError(f"Root package mismatch across bits: {root_pkg_b!r} vs {root_pkg!r}")

        if root_id_b >= len(ctx.node_time) or ctx.node_time[root_id_b] is None:
            raise RuntimeError(f"Root node (bit={bit}) has no timestamp; cannot proceed.")
        root_time_b = int(ctx.node_time[root_id_b])
        bit_root_info[bit] = (root_id_b, root_time_b)

        coll_name = (
            f"{args.frontiers_collection}_{bit}"
            if args.frontiers_collection
            else f"{subgraph_name}_{bit}_frontiers"
        )
        nodes_b: Set[int]
        frontier_map_b: Dict[int, int] = {}
        try:
            nodes_b, frontier_map_b, source_db = _load_nodes_from_frontiers_silent(
                frontiers_db=frontiers_db,
                pypi_db=pypi_db,
                collection_name=coll_name,
                root_id=root_id_b,
            )
            nodes_b.add(root_id_b)
            frontier_hit_counts[source_db] += 1
        except Exception as e:
            edge_stream_bits.append(bit)
            frontier_failures.append((bit, str(e)))
            nodes_b = collect_subgraph_nodes_for_bit(
                subgraph_coll=subgraph_coll,
                bit_index=bit_index_b,
                mask_field=args.mask_field,
                batch_size=args.subgraph_batch_size,
            )
            nodes_b.add(root_id_b)
            frontier_map_b = {}

        bit_nodes[bit] = nodes_b
        bit_to_frontier_map[bit] = frontier_map_b
        for nid in nodes_b:
            node_to_bits[nid].add(bit)

    print("[nodes] load summary:")
    print(f"  bits_requested: {len(bits):,}")
    print(f"  loaded_from_frontiers_frontiers_db: {frontier_hit_counts.get('frontiers', 0):,}")
    print(f"  loaded_from_frontiers_pypi_db: {frontier_hit_counts.get('pypi_dump', 0):,}")
    print(f"  streamed_from_subgraph_edges: {len(edge_stream_bits):,}")
    if edge_stream_bits:
        print(f"  streamed_bits: {edge_stream_bits}")
        print(f"  frontiers_not_found_or_invalid: {len(frontier_failures):,}")

    union_nodes: Set[int] = set()
    for s in bit_nodes.values():
        union_nodes.update(s)
    print(f"[subgraph] union nodes across bits: {len(union_nodes):,}")

    name_to_union_nodes: Dict[str, Set[int]] = defaultdict(set)
    for node_id in union_nodes:
        if node_id < 0 or node_id >= len(ctx.node_name_id):
            continue
        name_id = ctx.node_name_id[node_id]
        if name_id is None:
            continue
        name = ctx.name_id_to_name.get(name_id)
        if name is None:
            continue
        name_to_union_nodes[str(name)].add(node_id)

    name_to_all_nodes: Dict[str, Set[int]] = defaultdict(set)
    for node_id, name_id in enumerate(ctx.node_name_id):
        if name_id is None:
            continue
        name = ctx.name_id_to_name.get(name_id)
        if name is None:
            continue
        name_to_all_nodes[str(name)].add(node_id)

    print(f"[packages] union package count: {len(name_to_union_nodes):,}")

    runner: Optional[ResolutionRunner] = None
    if not args.naive:
        runner_subgraph_nodes = union_nodes
        runner = ResolutionRunner(
            ctx,
            subgraph_nodes=runner_subgraph_nodes,
            disable_cache=not args.enable_negative_cache,
        )

    os.makedirs(args.output_dir, exist_ok=True)
    csv_name = args.output_file or f"{subgraph_name}_temporal_union.csv"
    csv_path = os.path.join(args.output_dir, csv_name)

    outcome_counts: Counter[str] = Counter()
    package_iter = sorted(name_to_union_nodes.keys())

    with open(csv_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["package", "temporal"])

        for pkg in tqdm(package_iter, desc="Packages"):
            first_set = name_to_union_nodes[pkg]
            all_set = name_to_all_nodes.get(pkg, set())
            second_set = all_set - first_set

            first_sorted = sorted(first_set, key=lambda n: _node_sort_key(n, ctx.node_time))
            second_sorted = sorted(second_set, key=lambda n: _node_sort_key(n, ctx.node_time))

            temporal: List[List[Any]] = []

            for node_id in first_sorted:
                nt = ctx.node_time[node_id] if node_id < len(ctx.node_time) else None
                if nt is None:
                    continue
                if args.naive:
                    # Naive mode: do not invoke resolver for in-subgraph versions.
                    # Choose depth from the first tuple by (t asc, bit desc).
                    depth_out = _pick_naive_depth_for_node(
                        node_id=node_id,
                        version_time=int(nt),
                        bits_for_node=node_to_bits.get(node_id, set()),
                        bit_root_info=bit_root_info,
                        bit_to_frontier_map=bit_to_frontier_map,
                    )
                    t_out, outcome = int(nt), "true_reached"
                else:
                    assert runner is not None
                    t_out, depth_out, outcome = _resolve_for_version(
                        node_id=node_id,
                        version_time=int(nt),
                        bits_for_node=node_to_bits.get(node_id, set()),
                        bit_root_info=bit_root_info,
                        runner=runner,
                        root_name_id=root_name_id,
                        args=args,
                    )
                temporal.append([int(t_out), int(node_id), int(depth_out), outcome])
                outcome_counts[outcome] += 1

            for node_id in second_sorted:
                nt = ctx.node_time[node_id] if node_id < len(ctx.node_time) else None
                if nt is None:
                    continue
                temporal.append([int(nt), int(node_id), -1, "false_not_in_sub"])
                outcome_counts["false_not_in_sub"] += 1

            temporal.sort(key=lambda x: (x[0], x[1]))
            writer.writerow([pkg, json.dumps(temporal, separators=(",", ":"))])
            f.flush()

    print(f"[output] Wrote {csv_path}")
    print("[summary] outcome counts:")
    for k, v in sorted(outcome_counts.items()):
        print(f"  {k}: {v:,}")


if __name__ == "__main__":
    run()

