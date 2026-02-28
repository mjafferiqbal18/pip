#!/usr/bin/env python3
"""
Run DB-backed resolution for every node in a subgraph (one root bit),
processing nodes frontier-by-frontier (reverse BFS from root) to
maximize negative cache hits.

Usage:
  python -m pipstyle.run_frontiers --subgraph urllib3_subgraph --root-bit-index 82 --output-dir output [--debug]
"""

from __future__ import annotations

import argparse
import csv
import json
import os
from collections import defaultdict, deque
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
from pipstyle.loader import ResolutionContext
from pipstyle.provider import (
    PREFERENCE_STRATEGY_ORIGINAL,
    PREFERENCE_STRATEGY_CANDIDATE_COUNT,
    PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT,
)


def manage_caches(ctx: ResolutionContext, node_count: int, stats_interval: int = 20000) -> None:
    """
    Manage caches: print stats and clear if needed.
    
    Args:
        ctx: ResolutionContext with caches
        node_count: Current number of nodes processed
        stats_interval: Print stats every N nodes
    """
    # Print stats every stats_interval nodes
    if node_count % stats_interval == 0:
        chunk_stats = ctx.chunk_lru.get_stats() if ctx.chunk_lru else {}
        header_stats = ctx.header_lru.get_stats() if ctx.header_lru else {}
        
        print(f"\n[cache] Node {node_count:,} stats:")
        if ctx.chunk_lru:
            print(f"  Chunk cache: {chunk_stats['size']:,}/{chunk_stats['capacity']:,} entries, "
                  f"{chunk_stats['hit_rate']:.2%} hit rate, "
                  f"{chunk_stats['hits']:,} hits, {chunk_stats['misses']:,} misses, "
                  f"{chunk_stats['evictions']:,} evictions")
        if ctx.header_lru:
            print(f"  Header cache: {header_stats['size']:,}/{header_stats['capacity']:,} entries, "
                  f"{header_stats['hit_rate']:.2%} hit rate, "
                  f"{header_stats['hits']:,} hits, {header_stats['misses']:,} misses, "
                  f"{header_stats['evictions']:,} evictions")
        
        # Clear caches if they're at 90% capacity
        if ctx.chunk_lru and len(ctx.chunk_lru) >= int(ctx.chunk_lru.cap * 0.9):
            cleared = ctx.chunk_lru.clear_percentage(0.7)
            print(f"  [cache] Cleared {cleared:,} chunk cache entries (70%)")
        
        if ctx.header_lru and len(ctx.header_lru) >= int(ctx.header_lru.cap * 0.9):
            cleared = ctx.header_lru.clear_percentage(0.7)
            print(f"  [cache] Cleared {cleared:,} header cache entries (70%)")


def parse_args() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=(
            "Run DB-backed resolution for all nodes in a subgraph (one root bit) "
            "using frontier-based processing."
        )
    )
    ap.add_argument("--mongo-uri", default="mongodb://localhost:27017", help="MongoDB connection URI")
    ap.add_argument("--pypi-db", default="pypi_dump", help="Database name for PyPI collections")
    ap.add_argument("--subgraphs-db", default="subgraphs", help="Database name for subgraph collections")

    ap.add_argument("--subgraph", required=True, help="Subgraph collection name (e.g. urllib3_subgraph)")
    ap.add_argument(
        "--root-bit-index",
        type=int,
        default=None,
        help="Root version bit index (0..nbits-1). Default: latest (nbits-1).",
    )
    ap.add_argument("--mask-field", default="roots_bits", help="Field used for bit filter on edges")
    ap.add_argument("--meta-coll", default=None, help="Meta collection name (default: <subgraph>__meta)")
    ap.add_argument("--subgraph-batch-size", type=int, default=100_000, help="Batch size when streaming subgraph edges")

    ap.add_argument("--output-dir", default="output", help="Output directory for CSV and optional tree subdir")
    ap.add_argument("--output-file", default=None, help="Output CSV filename (default: <subgraph>_<bit_index>_frontiers.csv). If provided, overrides auto-generated name.")
    ap.add_argument("--chunk-cache-cap", type=int, default=200_000, help="LRU cap for chunk cache")
    ap.add_argument("--header-cache-cap", type=int, default=500_000, help="LRU cap for header cache")
    ap.add_argument("--debug", action="store_true", help="Store resolved dependency trees per node")
    ap.add_argument(
        "--preference-strategy",
        type=str,
        default=PREFERENCE_STRATEGY_ORIGINAL,
        choices=[PREFERENCE_STRATEGY_ORIGINAL, PREFERENCE_STRATEGY_CANDIDATE_COUNT, PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT],
        help=f"Preference strategy for name_id selection: {PREFERENCE_STRATEGY_ORIGINAL} (vanilla), {PREFERENCE_STRATEGY_CANDIDATE_COUNT} (fewer candidates first), {PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT} (hops + candidate count)"
    )
    ap.add_argument(
        "--max-rounds",
        type=int,
        default=200_000,
        help="Maximum resolution rounds (resolvelib). Default: 200000 (matches pip's limit). ResolutionTooDeep is raised if exceeded."
    )

    return ap


def load_root_from_meta(
    meta_coll: Any,
    subgraph_name: str,
    root_bit_index: Optional[int],
) -> Tuple[str, str, int, int, int]:
    """
    Returns: (root_pkg, root_ver, bit_index, root_id, nbits)
    """
    doc = meta_coll.find_one({})
    if not doc:
        raise RuntimeError(f"Meta collection for {subgraph_name} is empty.")

    root_pkg = doc.get("pkg")
    root_versions = doc.get("root_versions") or []
    root_ids = doc.get("root_ids") or []
    nbits = int(doc.get("nbits", len(root_versions)))

    if not root_pkg or not root_versions or not root_ids or len(root_versions) != len(root_ids):
        raise RuntimeError("Bad meta doc: missing pkg/root_versions/root_ids or length mismatch.")

    if root_bit_index is None:
        bit_index = len(root_versions) - 1
    else:
        bit_index = int(root_bit_index)

    if bit_index < 0 or bit_index >= len(root_versions):
        raise RuntimeError(
            f"--root-bit-index out of range: {bit_index}, valid: 0..{len(root_versions) - 1}"
        )

    root_ver = str(root_versions[bit_index])
    root_id = int(root_ids[bit_index])
    return str(root_pkg), root_ver, bit_index, root_id, nbits


def collect_subgraph_nodes_for_bit(
    subgraph_coll: Any,
    bit_index: int,
    mask_field: str,
    batch_size: int,
) -> Set[int]:
    """Collect unique node_ids in the subgraph for the given root bit by streaming edges."""
    q = {mask_field: {"$bitsAllSet": [bit_index]}}
    proj = {"src_id": 1, "dst_id": 1}
    nodes: Set[int] = set()
    cur = subgraph_coll.find(q, proj, no_cursor_timeout=True).batch_size(batch_size)
    try:
        for e in tqdm(cur, desc=f"Stream subgraph edges (bit={bit_index})"):
            s = e.get("src_id")
            d = e.get("dst_id")
            if s is not None:
                nodes.add(int(s))
            if d is not None:
                nodes.add(int(d))
    finally:
        try:
            cur.close()
        except Exception:
            pass
    return nodes


def assign_frontiers(
    subgraph_coll: Any,
    root_id: int,
    nodes: Set[int],
    bit_index: int,
    mask_field: str,
    batch_size: int,
) -> Dict[int, int]:
    """
    Assign each node to a frontier using reverse BFS from root.

    Returns:
        Dict[int, int]: node_id -> frontier_number
        Frontier 0 = root, Frontier 1 = direct dependents, etc.
    """
    # Build reverse dependency graph: dst_id -> [src_ids that depend on dst]
    reverse_graph: Dict[int, List[int]] = defaultdict(list)

    q = {mask_field: {"$bitsAllSet": [bit_index]}}
    proj = {"src_id": 1, "dst_id": 1}
    cur = subgraph_coll.find(q, proj, no_cursor_timeout=True).batch_size(batch_size)

    try:
        for e in tqdm(cur, desc=f"Building reverse graph (bit={bit_index})"):
            src_id = e.get("src_id")
            dst_id = e.get("dst_id")
            if src_id is None or dst_id is None:
                continue
            src_id = int(src_id)
            dst_id = int(dst_id)
            if src_id in nodes and dst_id in nodes:
                # src depends on dst, so in reverse graph: dst -> src
                reverse_graph[dst_id].append(src_id)
    finally:
        try:
            cur.close()
        except Exception:
            pass

    # Reverse BFS from root
    if root_id not in nodes:
        # In practice the root should be in the subgraph, but be explicit.
        nodes = set(nodes)
        nodes.add(root_id)

    frontier: Dict[int, int] = {}
    frontier[root_id] = 0
    queue: deque[Tuple[int, int]] = deque([(root_id, 0)])

    while queue:
        node, fnum = queue.popleft()
        for dependent in reverse_graph.get(node, []):
            if dependent not in frontier:
                frontier[dependent] = fnum + 1
                queue.append((dependent, fnum + 1))

    # Any nodes not reached from root get frontier -1 (should be rare if subgraph is connected)
    for node_id in nodes:
        if node_id not in frontier:
            frontier[node_id] = -1

    return frontier


def group_nodes_by_frontier(
    nodes: Set[int],
    frontier_map: Dict[int, int],
) -> Dict[int, List[int]]:
    """
    Group nodes by frontier number.

    Returns:
        Dict[int, List[int]]: frontier_number -> sorted list of node_ids
    """
    frontiers: Dict[int, List[int]] = defaultdict(list)
    for node_id in nodes:
        frontier_num = frontier_map.get(node_id, -1)
        if frontier_num >= 0:
            frontiers[frontier_num].append(node_id)

    for frontier_num in frontiers:
        frontiers[frontier_num].sort()

    return dict(frontiers)


def run() -> None:
    args = parse_args().parse_args()
    if not _HAS_PYMONGO:
        raise RuntimeError("pymongo is required. Install with: pip install pymongo")

    client = MongoClient(args.mongo_uri)
    pypi_db = client[args.pypi_db]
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
    )
    name_to_id = {v: k for k, v in ctx.name_id_to_name.items()}
    root_name_id = name_to_id.get(root_pkg_canon)
    if root_name_id is None:
        raise RuntimeError(f"Root package {root_pkg_canon!r} not found in name_ids.")
    print(f"[root] root_name_id={root_name_id}")

    if root_id >= len(ctx.node_time) or ctx.node_time[root_id] is None:
        raise RuntimeError("Root node has no timestamp; cannot proceed.")
    root_time = int(ctx.node_time[root_id])

    print("[subgraph] Collecting nodes ...")
    nodes = collect_subgraph_nodes_for_bit(
        subgraph_coll, bit_index, args.mask_field, args.subgraph_batch_size
    )
    # Ensure root is included in nodes (for frontier 0)
    nodes.add(root_id)
    print(f"[subgraph] {len(nodes):,} nodes for bit {bit_index}")

    print("[frontiers] Assigning nodes to frontiers (reverse BFS) ...")
    frontier_map = assign_frontiers(
        subgraph_coll, root_id, nodes, bit_index, args.mask_field, args.subgraph_batch_size
    )
    frontiers = group_nodes_by_frontier(nodes, frontier_map)

    max_frontier = max(frontiers.keys()) if frontiers else -1
    print(f"[frontiers] Assigned nodes to {max_frontier + 1} frontiers:")
    for fnum in sorted(frontiers.keys()):
        print(f"  Frontier {fnum}: {len(frontiers[fnum]):,} nodes")

    os.makedirs(args.output_dir, exist_ok=True)
    if args.output_file:
        csv_name = args.output_file
    else:
        csv_name = f"{subgraph_name}_{bit_index}_frontiers.csv"
    csv_path = os.path.join(args.output_dir, csv_name)

    trees_dir: Optional[str] = None
    if args.debug:
        trees_dir = os.path.join(args.output_dir, f"{subgraph_name}_{bit_index}_resolved_trees_frontiers")
        os.makedirs(trees_dir, exist_ok=True)
        print(f"[debug] Resolved trees will be written to {trees_dir!r}")

    # Negative cache scope: only cache failures for nodes in this subgraph
    runner = ResolutionRunner(ctx, subgraph_nodes=nodes)

    num_resolved = 0
    num_resolved_reached = 0   # resolved and depth >= 0 (root in dep tree)
    num_resolved_not_reached = 0  # resolved and depth == -1
    num_not_resolved = 0

    from pipstyle.resolvelib.resolvers.exceptions import ResolverException

    total_node_count = 0  # Track across all frontiers

    with open(csv_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "node_id", "resolved", "depth",
            "failure_reason", "rounds", "conflicts", "cache_hits"
        ])

        # Process nodes frontier-by-frontier
        for frontier_num in sorted(frontiers.keys()):
            frontier_nodes = frontiers[frontier_num]
            print(f"[frontiers] Processing frontier {frontier_num} ({len(frontier_nodes):,} nodes) ...")

            for node_id in tqdm(frontier_nodes, desc=f"Frontier {frontier_num}"):
                total_node_count += 1
                
                # Manage caches every 20k nodes
                manage_caches(ctx, total_node_count, stats_interval=20000)
                nt = ctx.node_time[node_id] if node_id < len(ctx.node_time) else None
                if nt is None:
                    writer.writerow([
                        node_id, False, "",
                        "no_timestamp", 0, 0, 0
                    ])
                    f.flush()  # Flush to disk so CSV updates in real-time
                    num_not_resolved += 1
                    continue

                t_cutoff = max(int(nt), root_time)
                try:
                    resolved, depth, tree, stats = runner.resolve(
                        node_id=node_id,
                        root_node_id=root_id,
                        root_name_id=root_name_id,
                        time=t_cutoff,
                        debug=args.debug,
                        preference_strategy=args.preference_strategy,
                        max_rounds=args.max_rounds,
                    )
                except ResolverException:
                    # Handle resolver exceptions (InconsistentCandidate, etc.)
                    resolved = False
                    depth = -1
                    tree = None
                    stats = {
                        "failure_reason": "exception",
                        "rounds": 0,
                        "conflicts": 0,
                        "cache_hits": 0,
                    }

                writer.writerow([
                    node_id,
                    resolved,
                    depth if depth >= 0 else "",
                    stats.get("failure_reason", ""),
                    stats.get("rounds", 0),
                    stats.get("conflicts", 0),
                    stats.get("cache_hits", 0),
                ])
                f.flush()  # Flush to disk so CSV updates in real-time

                if resolved:
                    num_resolved += 1
                    if depth >= 0:
                        num_resolved_reached += 1
                    else:
                        num_resolved_not_reached += 1
                    if args.debug and tree is not None and trees_dir is not None:
                        tree_path = os.path.join(trees_dir, f"{node_id}.json")
                        with open(tree_path, "w") as tf:
                            json.dump(tree, tf, indent=0)
                else:
                    num_not_resolved += 1

    print(f"[output] Wrote {csv_path}")

    print("\n--- Final stats ---")
    total_nodes = sum(len(v) for v in frontiers.values())
    print(f"  Total nodes processed:     {total_nodes:,}")
    print(f"  Resolved:                  {num_resolved:,}")
    print(f"  Resolved + reached in dep tree (depth >= 0): {num_resolved_reached:,}")
    print(f"  Resolved + not reached in dep tree (depth -1): {num_resolved_not_reached:,}")
    print(f"  Not resolved:              {num_not_resolved:,}")


if __name__ == "__main__":
    run()

