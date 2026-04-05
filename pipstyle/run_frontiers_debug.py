#!/usr/bin/env python3
"""
Run resolution for a comma-separated list of node_ids only (same context and
frontiers as run_frontiers: load or build frontiers, then resolve only the
given nodes). Prints per-node timing and result; supports --debug for trees.

Usage:
  python -m pipstyle.run_frontiers_debug --subgraph numpy_subgraph --root-bit-index 73 \\
    --node-ids 123,456,789 [--debug]
"""

from __future__ import annotations

import argparse
import logging
import time
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    from pymongo import MongoClient
    _HAS_PYMONGO = True
except ImportError:
    _HAS_PYMONGO = False

from packaging.utils import canonicalize_name

from pipstyle import load_context, ResolutionRunner
from pipstyle.loader import ResolutionContext
from pipstyle.provider import (
    PREFERENCE_STRATEGY_ORIGINAL,
    PREFERENCE_STRATEGY_CANDIDATE_COUNT,
    PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT,
    INTERSECTION_STRATEGY_SET,
    INTERSECTION_STRATEGY_LIST,
)

# Reuse frontier loading/building from run_frontiers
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
        description="Run resolution for a comma-separated list of node_ids only; print timing and result per node."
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
        "--node-ids",
        type=str,
        default="",
        help="Comma-separated node_ids to run resolution for (e.g. 123,456,789). Optional if using frontier-based selection.",
    )
    ap.add_argument(
        "--frontier-index",
        type=int,
        default=None,
        help="Frontier index to sample nodes from (0-based, as printed by run_frontiers). Optional.",
    )
    ap.add_argument(
        "--frontier-start-pos",
        type=int,
        default=1,
        help="1-based position within the chosen frontier to start from (used with --frontier-index and --frontier-count). Default: 1.",
    )
    ap.add_argument(
        "--frontier-count",
        type=int,
        default=None,
        help="Number of nodes to run starting at --frontier-start-pos within --frontier-index. Optional.",
    )
    ap.add_argument("--debug", action="store_true", help="Compute dependency tree per node (no file output; tree not written)")
    ap.add_argument("--profile", action="store_true", help="Record pipeline-stage timings per node and print breakdown on stdout")
    ap.add_argument("--chunk-cache-cap", type=int, default=200_000, help="LRU cap for small-chunk cache")
    ap.add_argument("--header-cache-cap", type=int, default=500_000, help="LRU cap for header cache")
    ap.add_argument("--chunk-cache-size-threshold", type=int, default=200, help="Only cache chunk 0 in small cache when len(dst_ids) < this")
    ap.add_argument("--chunk-large-cache-cap", type=int, default=20_000, help="LRU cap for large-chunk cache")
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
        choices=[INTERSECTION_STRATEGY_SET, INTERSECTION_STRATEGY_LIST],
        help=(
            "Intersection strategy for multi-parent requirements: "
            f"{INTERSECTION_STRATEGY_SET} (set-based, default), "
            f"{INTERSECTION_STRATEGY_LIST} (list-based K-way intersection)"
        ),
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
        help="Abort resolution for a node when process RSS increases by more than this many GB. Failure reason too_large. Requires psutil.",
    )
    ap.add_argument(
        "--memory-grace-seconds",
        type=float,
        default=120.0,
        help="When --max-rss-delta-gb is set: do not check memory for this many seconds after each resolution start. Default: 120.",
    )
    ap.add_argument(
        "--memory-poll-interval-seconds",
        type=float,
        default=3.0,
        help="When --max-rss-delta-gb is set: poll RSS at most this often (seconds) after the grace period. Default: 3.",
    )

    return ap.parse_args()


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

    # Frontiers collection name
    if args.frontiers_collection:
        frontiers_collection_name = args.frontiers_collection
    else:
        frontiers_collection_name = f"{subgraph_name}_{bit_index}_frontiers"

    # Load or build frontiers (same logic as run_frontiers)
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
        print("[subgraph] Collecting nodes ...")
        nodes = collect_subgraph_nodes_for_bit(
            subgraph_coll, bit_index, args.mask_field, args.subgraph_batch_size
        )
        nodes.add(root_id)
        print(f"[subgraph] {len(nodes):,} nodes for bit {bit_index}")
        print("[frontiers] Assigning nodes to frontiers (reverse BFS) ...")
        frontier_map = assign_frontiers(
            subgraph_coll, root_id, nodes, bit_index, args.mask_field, args.subgraph_batch_size
        )
        frontiers = group_nodes_by_frontier(nodes, frontier_map)

    # Build list of node_ids to run, either from explicit --node-ids or via frontier-based selection.
    requested_node_ids: List[int] = []
    if args.node_ids:
        node_ids_raw = [x.strip() for x in args.node_ids.split(",") if x.strip()]
        if not node_ids_raw:
            raise ValueError("--node-ids must contain at least one node id when provided")
        try:
            requested_node_ids = [int(x) for x in node_ids_raw]
        except ValueError as e:
            raise ValueError(f"--node-ids must be comma-separated integers: {e}")
    elif args.frontier_index is not None and args.frontier_count is not None:
        if args.frontier_index not in frontiers:
            raise ValueError(f"--frontier-index {args.frontier_index} not found; available frontiers: {sorted(frontiers.keys())}")
        frontier_nodes = frontiers[args.frontier_index]
        if not frontier_nodes:
            raise RuntimeError(f"Frontier {args.frontier_index} is empty.")
        start_pos = max(1, args.frontier_start_pos)
        start_idx = start_pos - 1
        if start_idx >= len(frontier_nodes):
            raise ValueError(
                f"--frontier-start-pos {args.frontier_start_pos} is beyond the size of frontier {args.frontier_index} "
                f"(size={len(frontier_nodes)})."
            )
        end_idx = min(len(frontier_nodes), start_idx + args.frontier_count)
        requested_node_ids = frontier_nodes[start_idx:end_idx]
        print(
            f"[debug] Selected {len(requested_node_ids)} node(s) from frontier {args.frontier_index} "
            f"positions {start_pos}..{end_idx}."
        )
    else:
        raise RuntimeError(
            "You must provide either --node-ids or (--frontier-index and --frontier-count). "
            "Use run_frontiers to inspect frontier sizes and indices."
        )

    # Restrict to requested node_ids that exist in the subgraph
    to_run: List[int] = []
    for nid in requested_node_ids:
        if nid in nodes:
            to_run.append(nid)
        else:
            print(f"[warn] node_id={nid} not in subgraph, skipping")
    if not to_run:
        raise RuntimeError("No requested node_ids are in the subgraph.")

    print(f"[debug] Running resolution for {len(to_run)} node(s): {to_run[:20]}{'...' if len(to_run) > 20 else ''}")

    from pipstyle.resolvelib.resolvers.exceptions import ResolverException

    runner = ResolutionRunner(ctx, subgraph_nodes=nodes)

    # Header for per-node output
    print()
    print(f"{'node_id':<12} {'time_sec':<10} {'resolved':<8} {'depth':<6} {'failure_reason':<14} {'rounds':<8} {'conflicts':<10} {'cache_hits':<10}")
    print("-" * 90)

    for node_id in to_run:
        nt = ctx.node_time[node_id] if node_id < len(ctx.node_time) else None
        if nt is None:
            elapsed = 0.0
            resolved = False
            depth = ""
            stats = {"failure_reason": "no_timestamp", "rounds": 0, "conflicts": 0, "cache_hits": 0}
            tree = None
        else:
            t_cutoff = max(int(nt), root_time)
            start = time.perf_counter()
            try:
                max_rss_delta = (
                    int(args.max_rss_delta_gb * (1024 ** 3))
                    if getattr(args, "max_rss_delta_gb", None) is not None
                    else None
                )
                resolved, depth, tree, stats = runner.resolve(
                    node_id=node_id,
                    root_node_id=root_id,
                    root_name_id=root_name_id,
                    time=t_cutoff,
                    debug=args.debug,
                    preference_strategy=args.preference_strategy,
                    max_rounds=args.max_rounds,
                    profile=args.profile,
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
            elapsed = time.perf_counter() - start

        depth_str = str(depth) if isinstance(depth, int) and depth >= 0 else ("" if depth == -1 else str(depth))
        failure = stats.get("failure_reason", "")
        rounds = stats.get("rounds", 0)
        conflicts = stats.get("conflicts", 0)
        cache_hits = stats.get("cache_hits", 0)

        print(f"{node_id:<12} {elapsed:<10.3f} {str(resolved):<8} {depth_str:<6} {failure:<14} {rounds:<8} {conflicts:<10} {cache_hits:<10}")

        if args.profile and "profile_timers" in stats:
            print(stats["profile_timers"].format_for_stdout())

    print("-" * 90)
    print(f"Done. Processed {len(to_run)} node(s).")


if __name__ == "__main__":
    run()
