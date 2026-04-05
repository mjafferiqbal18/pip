#!/usr/bin/env python3
"""
Re-run only "resolved but not reached" nodes from a prior run_frontiers CSV.

This script mirrors run_frontiers behavior (same context/frontiers loading and
resolution parameters), but restricts processing to node_ids selected from
--source-csv where:
  resolved == True and depth is empty (depth == -1 in internal semantics).

It also writes an explicit check:
  root_present_in_final_mapping
which indicates whether final mapping contains root_name_id -> root_node_id.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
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

from pipstyle import load_context, ResolutionRunner
from pipstyle.provider import (
    PREFERENCE_STRATEGY_ORIGINAL,
    PREFERENCE_STRATEGY_CANDIDATE_COUNT,
    PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT,
    INTERSECTION_STRATEGY_SET,
    INTERSECTION_STRATEGY_LIST,
    INTERSECTION_STRATEGY_SET_EARLY,
)
from pipstyle.run_frontiers import (
    load_root_from_meta,
    load_frontiers_with_fallback,
    collect_subgraph_nodes_for_bit,
    assign_frontiers,
    group_nodes_by_frontier,
)


logger = logging.getLogger(__name__)
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=(
            "Re-run only nodes that were resolved-but-not-reached from a previous "
            "run_frontiers CSV, and check whether root is present in final mapping."
        )
    )
    ap.add_argument("--mongo-uri", default="mongodb://localhost:27017", help="MongoDB connection URI")
    ap.add_argument("--pypi-db", default="pypi_dump", help="Database name for PyPI collections")
    ap.add_argument(
        "--frontiers-db",
        default="frontiers",
        help="Database name for precomputed frontiers collections",
    )
    ap.add_argument("--subgraphs-db", default="subgraphs", help="Database name for subgraph collections")

    ap.add_argument("--subgraph", required=True, help="Subgraph collection name (e.g. numpy_subgraph)")
    ap.add_argument(
        "--root-bit-index",
        type=int,
        default=None,
        help="Root version bit index (0..nbits-1). Default: latest (nbits-1).",
    )
    ap.add_argument(
        "--frontiers-collection",
        type=str,
        default=None,
        help="Frontiers collection name (default: <subgraph>_<root_bit_index>_frontiers).",
    )
    ap.add_argument("--mask-field", default="roots_bits", help="Field used for bit filter on edges")
    ap.add_argument("--meta-coll", default=None, help="Meta collection name (default: <subgraph>__meta)")
    ap.add_argument("--subgraph-batch-size", type=int, default=100_000, help="Batch size when streaming subgraph edges")

    ap.add_argument(
        "--source-csv",
        required=True,
        help="Prior run_frontiers CSV to filter from (select rows with resolved=True and empty depth).",
    )
    ap.add_argument("--output-dir", default="output", help="Output directory for CSV and optional debug trees")
    ap.add_argument(
        "--output-file",
        default=None,
        help="Output CSV filename (default: <subgraph>_<bit_index>_not_reached_rerun.csv).",
    )

    ap.add_argument("--chunk-cache-cap", type=int, default=200_000, help="LRU cap for small-chunk cache")
    ap.add_argument("--chunk-large-cache-cap", type=int, default=20_000, help="LRU cap for large-chunk cache")
    ap.add_argument("--header-cache-cap", type=int, default=500_000, help="LRU cap for header cache")
    ap.add_argument("--chunk-cache-size-threshold", type=int, default=200, help="Only cache chunk 0 in small cache when len(dst_ids) < this (default 200)")
    ap.add_argument("--debug", action="store_true", help="Store resolved dependency trees per node")
    ap.add_argument(
        "--preference-strategy",
        type=str,
        default=PREFERENCE_STRATEGY_ORIGINAL,
        choices=[PREFERENCE_STRATEGY_ORIGINAL, PREFERENCE_STRATEGY_CANDIDATE_COUNT, PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT],
        help="Preference strategy for name_id selection",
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
        help="Intersection strategy for multi-parent requirements",
    )
    ap.add_argument(
        "--edge-struct-cache-cap",
        type=int,
        default=20_000,
        help="Max number of edges to cache in per-edge structural allowed_set cache (default 20000, 0 disables).",
    )
    ap.add_argument(
        "--cache-intersections",
        action="store_true",
        help="Enable per-identifier structural intersection cache (multi-layer caching).",
    )
    ap.add_argument(
        "--identifier-struct-cache-cap",
        type=int,
        default=20_000,
        help="Max number of identifier+parents combinations to cache in structural intersection cache (default 20000, 0 disables).",
    )
    ap.add_argument(
        "--max-rss-delta-gb",
        type=float,
        default=None,
        metavar="GB",
        help="Abort resolution when process RSS increases by more than this many GB. Requires psutil.",
    )
    ap.add_argument(
        "--memory-grace-seconds",
        type=float,
        default=120.0,
        help="When --max-rss-delta-gb is set: do not check memory for this many seconds after each resolution start.",
    )
    ap.add_argument(
        "--memory-poll-interval-seconds",
        type=float,
        default=3.0,
        help="When --max-rss-delta-gb is set: poll RSS at most this often (seconds) after the grace period.",
    )
    return ap.parse_args()


def load_target_node_ids(source_csv: str) -> Set[int]:
    target: Set[int] = set()
    with open(source_csv, newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            node_raw = row.get("node_id", "").strip()
            resolved_raw = row.get("resolved", "").strip()
            depth_raw = row.get("depth", "").strip()
            if not node_raw:
                continue
            # Select "resolved but not reached": resolved true and empty depth.
            if resolved_raw.lower() == "true" and depth_raw == "":
                try:
                    target.add(int(node_raw))
                except ValueError:
                    continue
    return target


def run() -> None:
    args = parse_args()
    if not _HAS_PYMONGO:
        raise RuntimeError("pymongo is required. Install with: pip install pymongo")

    target_node_ids = load_target_node_ids(args.source_csv)
    if not target_node_ids:
        raise RuntimeError(f"No resolved-not-reached node_ids found in source CSV: {args.source_csv}")
    print(f"[input] Loaded {len(target_node_ids):,} target node_ids from {args.source_csv}")

    client = MongoClient(args.mongo_uri)
    pypi_db = client[args.pypi_db]
    frontiers_db = client[args.frontiers_db]
    sub_db = client[args.subgraphs_db]

    subgraph_name = args.subgraph
    meta_name = args.meta_coll or f"{subgraph_name}__meta"
    meta_coll = sub_db[meta_name]
    subgraph_coll = sub_db[subgraph_name]

    root_pkg, root_ver, bit_index, root_id, nbits = load_root_from_meta(
        meta_coll, subgraph_name, args.root_bit_index
    )
    root_pkg_canon = canonicalize_name(root_pkg)
    print(f"[root] pkg={root_pkg} ver={root_ver} bit_index={bit_index} root_id={root_id} nbits={nbits}")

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
    print(f"[root] root_name_id={root_name_id}")

    if root_id >= len(ctx.node_time) or ctx.node_time[root_id] is None:
        raise RuntimeError("Root node has no timestamp; cannot proceed.")
    root_time = int(ctx.node_time[root_id])

    if args.frontiers_collection:
        frontiers_collection_name = args.frontiers_collection
    else:
        frontiers_collection_name = f"{subgraph_name}_{bit_index}_frontiers"

    frontier_map: Dict[int, int] = {}
    frontiers: Dict[int, List[int]] = {}
    nodes: Set[int] = set()
    try:
        frontier_map, frontiers, source_db = load_frontiers_with_fallback(
            frontiers_db=frontiers_db,
            pypi_db=pypi_db,
            collection_name=frontiers_collection_name,
            root_id=root_id,
        )
        nodes = set(frontier_map.keys())
        print(f"[subgraph] Loaded {len(nodes):,} nodes from frontiers collection in DB {source_db}")
    except (RuntimeError, Exception) as e:
        print(f"[frontiers] Could not load from frontiers/pypi_dump DBs: {e}")
        print("[frontiers] Building frontiers from scratch ...")
        nodes = collect_subgraph_nodes_for_bit(
            subgraph_coll, bit_index, args.mask_field, args.subgraph_batch_size
        )
        nodes.add(root_id)
        frontier_map = assign_frontiers(
            subgraph_coll, root_id, nodes, bit_index, args.mask_field, args.subgraph_batch_size
        )
        frontiers = group_nodes_by_frontier(nodes, frontier_map)

    # Keep only targets that are in this bit's subgraph/frontiers.
    filtered_targets = target_node_ids & nodes
    print(f"[input] Target node_ids present in this subgraph: {len(filtered_targets):,}")
    if not filtered_targets:
        raise RuntimeError("No target node_ids are present in this subgraph/frontier set.")

    # Preserve frontier ordering.
    ordered_targets: List[int] = []
    for frontier_num in sorted(frontiers.keys()):
        for nid in frontiers[frontier_num]:
            if nid in filtered_targets:
                ordered_targets.append(nid)
    print(f"[run] Will resolve {len(ordered_targets):,} nodes in frontier order")

    os.makedirs(args.output_dir, exist_ok=True)
    if args.output_file:
        csv_name = args.output_file
    else:
        csv_name = f"{subgraph_name}_{bit_index}_not_reached_rerun.csv"
    csv_path = os.path.join(args.output_dir, csv_name)

    trees_dir: Optional[str] = None
    if args.debug:
        trees_dir = os.path.join(args.output_dir, f"{subgraph_name}_{bit_index}_not_reached_rerun_trees")
        os.makedirs(trees_dir, exist_ok=True)
        print(f"[debug] Resolved trees will be written to {trees_dir!r}")

    runner = ResolutionRunner(ctx, subgraph_nodes=nodes)
    from pipstyle.resolvelib.resolvers.exceptions import ResolverException

    with open(csv_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "node_id",
            "resolved",
            "depth",
            "failure_reason",
            "rounds",
            "conflicts",
            "cache_hits",
            "root_present_in_final_mapping",
        ])

        for node_id in tqdm(ordered_targets, desc="Rerun not-reached nodes"):
            nt = ctx.node_time[node_id] if node_id < len(ctx.node_time) else None
            if nt is None:
                writer.writerow([node_id, False, "", "no_timestamp", 0, 0, 0, ""])
                continue

            t_cutoff = max(int(nt), root_time)
            try:
                max_rss_delta = None
                if args.max_rss_delta_gb is not None:
                    max_rss_delta = int(args.max_rss_delta_gb * (1024 ** 3))
                # Force debug=True internally so we can inspect final mapping for root presence.
                resolved, depth, tree, stats = runner.resolve(
                    node_id=node_id,
                    root_node_id=root_id,
                    root_name_id=root_name_id,
                    time=t_cutoff,
                    debug=True,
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
                resolved = False
                depth = -1
                tree = None
                stats = {"failure_reason": "too_deep", "rounds": 0, "conflicts": 0, "cache_hits": 0}
            except ResolverException:
                resolved = False
                depth = -1
                tree = None
                stats = {"failure_reason": "exception", "rounds": 0, "conflicts": 0, "cache_hits": 0}

            root_present = ""
            if resolved and tree is not None:
                mapping = tree.get("mapping", {})
                root_key = str(root_name_id)
                if root_key in mapping:
                    root_present = str(int(mapping[root_key]) == int(root_id))
                elif root_name_id in mapping:
                    root_present = str(int(mapping[root_name_id]) == int(root_id))
                else:
                    root_present = "False"

            depth_out: Any = ""
            if resolved:
                depth_out = depth if depth >= 0 else -1

            writer.writerow([
                node_id,
                resolved,
                depth_out,
                stats.get("failure_reason", ""),
                stats.get("rounds", 0),
                stats.get("conflicts", 0),
                stats.get("cache_hits", 0),
                root_present,
            ])

            if args.debug and tree is not None and trees_dir is not None:
                tree_path = os.path.join(trees_dir, f"{node_id}.json")
                with open(tree_path, "w") as tf:
                    json.dump(tree, tf, indent=0)

    print(f"[output] Wrote {csv_path}")


if __name__ == "__main__":
    run()

