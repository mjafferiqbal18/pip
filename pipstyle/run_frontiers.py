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
import logging
import os
import time
from collections import defaultdict, deque
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    from pymongo import MongoClient

    _HAS_PYMONGO = True
except ImportError:
    _HAS_PYMONGO = False

try:
    import psutil
    _HAS_PSUTIL = True
except ImportError:
    _HAS_PSUTIL = False

try:
    from tqdm import tqdm
except ImportError:
    def tqdm(iterable, desc=None, **kwargs):
        return iterable


logger = logging.getLogger(__name__)
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

from packaging.utils import canonicalize_name

from pipstyle import load_context, ResolutionRunner
from pipstyle.loader import ResolutionContext
from pipstyle.provider import (
    PREFERENCE_STRATEGY_ORIGINAL,
    PREFERENCE_STRATEGY_CANDIDATE_COUNT,
    PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT,
    INTERSECTION_STRATEGY_SET,
    INTERSECTION_STRATEGY_LIST,
    INTERSECTION_STRATEGY_SET_EARLY,
)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=(
            "Run DB-backed resolution for all nodes in a subgraph (one root bit) "
            "using frontier-based processing."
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

    ap.add_argument("--subgraph", required=True, help="Subgraph collection name (e.g. urllib3_subgraph)")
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
        help=(
            "Frontiers collection name (default: <subgraph>_<root_bit_index>_frontiers). "
            "Lookup order is: frontiers DB -> pypi DB -> build from streamed edges."
        ),
    )
    ap.add_argument("--mask-field", default="roots_bits", help="Field used for bit filter on edges")
    ap.add_argument("--meta-coll", default=None, help="Meta collection name (default: <subgraph>__meta)")
    ap.add_argument("--subgraph-batch-size", type=int, default=100_000, help="Batch size when streaming subgraph edges")

    ap.add_argument("--output-dir", default="output", help="Output directory for CSV and optional tree subdir")
    ap.add_argument("--output-file", default=None, help="Output CSV filename (default: <subgraph>_<bit_index>_frontiers.csv). If provided, overrides auto-generated name.")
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
        help=f"Preference strategy for name_id selection: {PREFERENCE_STRATEGY_ORIGINAL} (vanilla), {PREFERENCE_STRATEGY_CANDIDATE_COUNT} (fewer candidates first), {PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT} (hops + candidate count)"
    )
    ap.add_argument(
        "--max-rounds",
        type=int,
        default=200_000,
        help="Maximum resolution rounds (resolvelib). Default: 200000 (matches pip's limit). ResolutionTooDeep is raised if exceeded."
    )
    ap.add_argument(
        "--intersection-strategy",
        type=str,
        default=INTERSECTION_STRATEGY_SET,
        choices=[INTERSECTION_STRATEGY_SET, INTERSECTION_STRATEGY_LIST, INTERSECTION_STRATEGY_SET_EARLY],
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
        help="Abort resolution when process RSS increases by more than this many GB (e.g. 6). Failure reason is recorded as too_large; script sleeps 1s then continues. Requires psutil.",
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
    ap.add_argument(
        "--group-by-name-id",
        action="store_true",
        help=(
            "When set, reorder nodes within each frontier by grouping them by name_id and "
            "sorting each group by effective time cutoff t_eff=max(root_time,node_time[node]) "
            "descending (grouped-order uses each group's max t_eff). Default: disabled."
        ),
    )
    ap.add_argument(
        "--disable-negative-cache",
        action="store_true",
        help="Disable negative failure cache. Default behavior keeps it enabled.",
    )

    return ap.parse_args()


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


def load_frontiers_from_mongodb(
    db: Any,
    collection_name: str,
    root_id: int,
) -> Tuple[Dict[int, int], Dict[int, List[int]]]:
    """
    Load frontiers from MongoDB collection.
    
    Returns:
        Tuple of (frontier_map, frontiers):
        - frontier_map: Dict[node_id -> frontier_number]
        - frontiers: Dict[frontier_number -> sorted list of node_ids]
    """
    coll = db[collection_name]
    
    # Verify collection exists
    count = coll.count_documents({})
    if count == 0:
        raise RuntimeError(f"Frontiers collection {collection_name} is empty or doesn't exist.")
    
    print(f"[frontiers] Loading frontiers from {collection_name} ({count:,} nodes) ...")
    
    # Verify root_id matches
    root_doc = coll.find_one({"_id": root_id})
    if not root_doc:
        raise RuntimeError(f"Root node {root_id} not found in frontiers collection.")
    
    saved_root_id = root_doc.get("root_id")
    if saved_root_id != root_id:
        raise RuntimeError(
            f"Root ID mismatch: collection has root_id={saved_root_id}, expected {root_id}"
        )
    
    # Load all frontiers
    frontier_map: Dict[int, int] = {}
    frontiers: Dict[int, List[int]] = defaultdict(list)
    
    for doc in tqdm(coll.find({}, {"_id": 1, "frontier": 1}), desc="Loading frontiers"):
        node_id = doc.get("_id")
        frontier_num = doc.get("frontier")
        if node_id is not None and frontier_num is not None:
            node_id = int(node_id)
            frontier_num = int(frontier_num)
            frontier_map[node_id] = frontier_num
            if frontier_num >= 0:
                frontiers[frontier_num].append(node_id)
    
    # Sort node lists in each frontier
    for frontier_num in frontiers:
        frontiers[frontier_num].sort()
    
    print(f"[frontiers] Loaded {len(frontier_map):,} nodes from {len(frontiers)} frontiers")
    return frontier_map, dict(frontiers)


def load_frontiers_with_fallback(
    frontiers_db: Any,
    pypi_db: Any,
    collection_name: str,
    root_id: int,
) -> Tuple[Dict[int, int], Dict[int, List[int]], str]:
    """
    Load frontiers with fallback order:
      1) frontiers DB
      2) pypi_dump DB

    Returns:
      (frontier_map, frontiers, source_db_name)
    """
    db_attempts = [("frontiers", frontiers_db), ("pypi_dump", pypi_db)]
    errors: List[str] = []
    for db_label, db in db_attempts:
        try:
            frontier_map, frontiers = load_frontiers_from_mongodb(
                db, collection_name, root_id
            )
            return frontier_map, frontiers, db_label
        except Exception as exc:
            errors.append(f"{db_label}: {exc}")

    raise RuntimeError(
        f"Unable to load frontiers collection {collection_name!r} from either DB. "
        + "; ".join(errors)
    )


def _should_clear_cache(
    stats: Dict[str, Any],
    usage_threshold: float = 0.95,
    min_hit_rate: float = 0.90,
    min_eviction_rate: float = 0.10,
) -> bool:
    """Decide whether to clear a cache based on multiple metrics."""
    capacity = stats.get("capacity") or 0
    size = stats.get("size") or 0
    if capacity <= 0:
        return False

    usage = size / float(capacity)
    hit_rate = float(stats.get("hit_rate", 0.0))
    hits = int(stats.get("hits", 0) or 0)
    misses = int(stats.get("misses", 0) or 0)
    evictions = int(stats.get("evictions", 0) or 0)
    total_accesses = hits + misses
    eviction_rate = (evictions / float(total_accesses)) if total_accesses > 0 else 0.0

    return (
        usage >= usage_threshold
        and hit_rate >= min_hit_rate
        and eviction_rate >= min_eviction_rate
    )


def _get_process_memory_stats() -> Dict[str, Any]:
    """Return process memory stats (RSS/VMS) if psutil is available."""
    if not _HAS_PSUTIL:
        return {}
    try:
        proc = psutil.Process()
        mem = proc.memory_info()
        return {"rss": mem.rss, "vms": mem.vms}
    except Exception:
        return {}


def _get_mongodb_memory_stats(ctx: ResolutionContext) -> Dict[str, Any]:
    """Return MongoDB server memory stats from serverStatus, if accessible."""
    client = getattr(ctx, "client", None)
    if client is None:
        return {}
    try:
        status = client.admin.command("serverStatus")
    except Exception:
        return {}
    mem = status.get("mem", {})
    return {
        "resident_mb": mem.get("resident"),
        "virtual_mb": mem.get("virtual"),
        "mapped_mb": mem.get("mapped"),
    }


def _monitor_memory(ctx: ResolutionContext, node_count: int, stats_interval: int) -> None:
    """
    Log memory stats periodically to help diagnose OOM / degradation.

    Called from manage_caches on the same cadence as cache stats.
    """
    proc_stats = _get_process_memory_stats()
    mongo_stats = _get_mongodb_memory_stats(ctx)
    if not proc_stats and not mongo_stats:
        return

    rss = proc_stats.get("rss")
    vms = proc_stats.get("vms")
    msg_parts = [f"[memory] Node {node_count:,}"]
    if rss is not None:
        msg_parts.append(f"proc_rss={rss / (1024**3):.2f} GiB")
    if vms is not None:
        msg_parts.append(f"proc_vms={vms / (1024**3):.2f} GiB")
    if mongo_stats:
        resident = mongo_stats.get("resident_mb")
        virtual = mongo_stats.get("virtual_mb")
        if resident is not None:
            msg_parts.append(f"mongo_resident={resident} MiB")
        if virtual is not None:
            msg_parts.append(f"mongo_virtual={virtual} MiB")

    print("  " + " ".join(msg_parts))

    # Simple threshold warnings (best-effort heuristics)
    try:
        if _HAS_PSUTIL and rss is not None:
            total = psutil.virtual_memory().total
            if total and rss > 0.85 * total:
                print("  [memory] WARNING: process RSS > 85% of system memory")
        resident_mb = mongo_stats.get("resident_mb")
        if resident_mb is not None and resident_mb > 0:
            # Warn if MongoDB resident exceeds 80% of system memory (approximate)
            if _HAS_PSUTIL:
                total_mb = psutil.virtual_memory().total / (1024**2)
                if resident_mb > 0.8 * total_mb:
                    print("  [memory] WARNING: MongoDB resident memory > 80% of system memory")
    except Exception:
        # Never let monitoring crash the main loop
        pass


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
            print(
                f"  Chunk cache: {chunk_stats['size']:,}/{chunk_stats['capacity']:,} entries, "
                f"{chunk_stats['hit_rate']:.2%} hit rate, "
                f"{chunk_stats['hits']:,} hits, {chunk_stats['misses']:,} misses, "
                f"{chunk_stats['evictions']:,} evictions"
            )
        if ctx.header_lru:
            print(
                f"  Header cache: {header_stats['size']:,}/{header_stats['capacity']:,} entries, "
                f"{header_stats['hit_rate']:.2%} hit rate, "
                f"{header_stats['hits']:,} hits, {header_stats['misses']:,} misses, "
                f"{header_stats['evictions']:,} evictions"
            )

        # Memory monitoring on the same cadence as cache stats
        _monitor_memory(ctx, node_count, stats_interval)

        # Multi-metric cache clearing: only clear when full AND effective AND evicting a lot
        if ctx.chunk_lru and _should_clear_cache(chunk_stats):
            cleared = ctx.chunk_lru.clear_percentage(0.25)
            print(f"  [cache] Cleared {cleared:,} chunk cache entries (25%)")

        if ctx.header_lru and _should_clear_cache(header_stats):
            cleared = ctx.header_lru.clear_percentage(0.25)
            print(f"  [cache] Cleared {cleared:,} header cache entries (25%)")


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

    # Determine frontiers collection name
    if args.frontiers_collection:
        frontiers_collection_name = args.frontiers_collection
    else:
        frontiers_collection_name = f"{subgraph_name}_{bit_index}_frontiers"
    
    # Try to load frontiers from MongoDB (frontiers DB, then pypi_dump), otherwise build from subgraph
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
        # Collection doesn't exist in either DB or error loading - build frontiers from subgraph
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
    runner = ResolutionRunner(
        ctx,
        subgraph_nodes=nodes,
        disable_cache=args.disable_negative_cache,
    )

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

        # Buffer for bulk writes to reduce I/O overhead
        row_buffer: List[List[Any]] = []
        batch_size = 500

        def flush_rows() -> None:
            if row_buffer:
                writer.writerows(row_buffer)
                f.flush()
                row_buffer.clear()

        # Process nodes frontier-by-frontier
        for frontier_num in sorted(frontiers.keys()):
            frontier_nodes = frontiers[frontier_num]
            print(f"[frontiers] Processing frontier {frontier_num} ({len(frontier_nodes):,} nodes) ...")

            if args.group_by_name_id:
                # Hybrid ordering:
                #   1) group by name_id
                #   2) sort inside each name_id group by t_eff desc
                #   3) process groups by descending their max t_eff
                name_to_nodes: Dict[int, List[int]] = defaultdict(list)
                for nid in frontier_nodes:
                    if nid < len(ctx.node_name_id):
                        name_id = int(ctx.node_name_id[nid])
                    else:
                        name_id = -1
                    name_to_nodes[name_id].append(nid)

                def t_eff(nid: int) -> int:
                    nt = ctx.node_time[nid] if nid < len(ctx.node_time) else None
                    if nt is None:
                        return -1
                    return max(int(nt), root_time)

                grouped: List[Tuple[int, int, List[int]]] = []
                for name_id, nodes in name_to_nodes.items():
                    nodes_sorted = sorted(nodes, key=t_eff, reverse=True)
                    group_max = t_eff(nodes_sorted[0]) if nodes_sorted else -1
                    grouped.append((group_max, name_id, nodes_sorted))

                # Highest t_eff first; tie-break by name_id for determinism.
                grouped.sort(key=lambda x: (-x[0], x[1]))
                frontier_nodes = []
                for _group_max, _name_id, nodes_sorted in grouped:
                    frontier_nodes.extend(nodes_sorted)

            for node_id in tqdm(frontier_nodes, desc=f"Frontier {frontier_num}"):
                total_node_count += 1
                
                # Manage caches every 20k nodes
                manage_caches(ctx, total_node_count, stats_interval=20000)
                nt = ctx.node_time[node_id] if node_id < len(ctx.node_time) else None
                if nt is None:
                    row_buffer.append([
                        node_id, False, "",
                        "no_timestamp", 0, 0, 0
                    ])
                    num_not_resolved += 1
                else:
                    t_cutoff = max(int(nt), root_time)
                    try:
                        max_rss_delta = None
                        if args.max_rss_delta_gb is not None:
                            max_rss_delta = int(args.max_rss_delta_gb * (1024 ** 3))
                        resolved, depth, tree, stats = runner.resolve(
                            node_id=node_id,
                            root_node_id=root_id,
                            root_name_id=root_name_id,
                            time=t_cutoff,
                            debug=args.debug,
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
                        # resolvelib's _has_route_to_root can hit recursion limit on deep/cyclic criteria graph
                        resolved = False
                        depth = -1
                        tree = None
                        stats = {
                            "failure_reason": "too_deep",
                            "rounds": 0,
                            "conflicts": 0,
                            "cache_hits": 0,
                        }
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

                    depth_out: Any = ""
                    if resolved:
                        depth_out = depth if depth >= 0 else -1

                    row_buffer.append([
                        node_id,
                        resolved,
                        depth_out,
                        stats.get("failure_reason", ""),
                        stats.get("rounds", 0),
                        stats.get("conflicts", 0),
                        stats.get("cache_hits", 0),
                    ])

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

                    if stats.get("failure_reason") == "too_large":
                        time.sleep(1)

                # Flush batch when buffer is full
                if len(row_buffer) >= batch_size:
                    flush_rows()

        # Flush any remaining rows
        flush_rows()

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

