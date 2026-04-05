#!/usr/bin/env python3
"""
Run DB-backed resolution for every node in a subgraph **across multiple root bits**
using Strategy 1 (latest-subgraph first, resolve node across bits then move on).

Compared to pipstyle.run_frontiers:
- We accept a list of root bit indices.
- For each node, we resolve it for all bits whose subgraph contains it, starting
  from the latest bit and going down.
- We reuse the same ResolutionContext (chunk/header/edge-struct caches) across
  all bits.
- By default the **negative cache is disabled** (like pipstyle.run), but can be
  optionally enabled per bit via a flag.

Usage (example):
  python -m pipstyle.run_across_subgraphs \\
      --subgraph opencv-python-headless_subgraph \\
      --root-bit-indices 26 25 24 23 22 21 \\
      --output-dir output_across
"""

from __future__ import annotations

import argparse
import copy
import csv
import json
import logging
import os
from collections import Counter, defaultdict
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

from pipstyle.cross_root_reuse import (
    build_s_common_forced_pins,
    reuse_outcome_label_when_root_unseen,
    should_try_s_common_pin,
)
from pipstyle.run_frontiers import (
    load_root_from_meta,
    collect_subgraph_nodes_for_bit,
    assign_frontiers,
    group_nodes_by_frontier,
    load_frontiers_with_fallback,
)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=(
            "Run DB-backed resolution for all nodes in a subgraph across "
            "multiple root bits using Strategy 1 "
            "(latest-subgraph first, resolve node across bits then move on)."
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
        "--root-bit-indices",
        type=int,
        nargs="+",
        required=True,
        help="Root version bit indices (0..nbits-1). Processed in descending order.",
    )
    ap.add_argument(
        "--frontiers-collection",
        type=str,
        default=None,
        help=(
            "Frontiers collection name (base). If provided, per-bit collections are assumed to be "
            "<frontiers-collection>_<bit>. If omitted, we build frontiers from the subgraph."
        ),
    )
    ap.add_argument("--mask-field", default="roots_bits", help="Field used for bit filter on edges")
    ap.add_argument("--meta-coll", default=None, help="Meta collection name (default: <subgraph>__meta)")
    ap.add_argument("--subgraph-batch-size", type=int, default=100_000, help="Batch size when streaming subgraph edges")

    ap.add_argument("--output-dir", default="output_across", help="Output directory for CSVs")
    ap.add_argument(
        "--output-file",
        default=None,
        help=(
            "Output CSV filename or prefix. "
            "If a single bit is provided, this is the exact filename. "
            "If multiple bits are provided, this is treated as a prefix, "
            "and per-bit CSVs are named '<prefix>_bit<idx>.csv'. "
            "If omitted, default is '<subgraph>_<bit_index>_<csv-suffix>.csv'."
        ),
    )
    ap.add_argument(
        "--csv-suffix",
        default="across",
        help="Suffix used in default CSV names when --output-file is omitted: '<subgraph>_<bit>_<suffix>.csv'. Default: across. Use 'cross' for _cross.csv.",
    )
    ap.add_argument(
        "--enable-negative-cache",
        action="store_true",
        help=(
            "Enable the per-bit negative failure cache inside ResolutionRunner. "
            "By default, the negative cache is disabled for cross-subgraph runs."
        ),
    )
    ap.add_argument(
        "--enable-cross-root-reuse",
        action="store_true",
        help=(
            "Apply R2->R1 reuse (outcome copy when root never constrained; S_common pins when "
            "True+reached). See experimenting_cross_frontier/cross_subgraph_reuse_plan.md. Default: off."
        ),
    )
    ap.add_argument(
        "--verbose-cross-root-reuse",
        action="store_true",
        help=(
            "Log each cross-root reuse at INFO (per node). Default: off; counts are printed in "
            "[cross-root-reuse summary] at the end."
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
    ap.add_argument("--debug", action="store_true", help="Store resolved dependency trees per node")
    ap.add_argument(
        "--preference-strategy",
        type=str,
        default=PREFERENCE_STRATEGY_ORIGINAL,
        choices=[
            PREFERENCE_STRATEGY_ORIGINAL,
            PREFERENCE_STRATEGY_CANDIDATE_COUNT,
            PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT,
        ],
        help=(
            "Preference strategy for name_id selection: "
            f"{PREFERENCE_STRATEGY_ORIGINAL} (vanilla), "
            f"{PREFERENCE_STRATEGY_CANDIDATE_COUNT} (fewer candidates first), "
            f"{PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT} (hops + candidate count)"
        ),
    )
    ap.add_argument(
        "--max-rounds",
        type=int,
        default=200_000,
        help="Maximum resolution rounds (resolvelib). Default: 200000 (matches pip's limit). "
        "ResolutionTooDeep is raised if exceeded.",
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
        help=(
            "Max number of identifier+parents combinations to cache in structural "
            "intersection cache (default 20000, 0 disables)."
        ),
    )
    ap.add_argument(
        "--max-rss-delta-gb",
        type=float,
        default=None,
        metavar="GB",
        help=(
            "Abort resolution when process RSS increases by more than this many GB (e.g. 6). "
            "Failure reason is recorded as too_large; script sleeps 1s then continues. "
            "Requires psutil."
        ),
    )
    ap.add_argument(
        "--memory-grace-seconds",
        type=float,
        default=120.0,
        help=(
            "When --max-rss-delta-gb is set: do not check memory for this many seconds "
            "after each resolution start. Default: 120."
        ),
    )
    ap.add_argument(
        "--memory-poll-interval-seconds",
        type=float,
        default=3.0,
        help=(
            "When --max-rss-delta-gb is set: poll RSS at most this often (seconds) "
            "after the grace period. Default: 3."
        ),
    )

    return ap.parse_args()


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
            if _HAS_PSUTIL:
                total_mb = psutil.virtual_memory().total / (1024**2)
                if resident_mb > 0.8 * total_mb:
                    print("  [memory] WARNING: MongoDB resident memory > 80% of system memory")
    except Exception:
        # Never let monitoring crash the main loop
        pass


def manage_caches(ctx: ResolutionContext, node_count: int, stats_interval: int = 20000) -> None:
    """
    Manage caches: print stats and log memory periodically.
    """
    if node_count % stats_interval != 0:
        return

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

    _monitor_memory(ctx, node_count, stats_interval)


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

    # Normalize and sort bits in descending order
    bits: List[int] = sorted(set(args.root_bit_indices), reverse=True)
    if not bits:
        raise RuntimeError("--root-bit-indices must contain at least one bit index")

    # Load root package name once (it is shared across bits)
    root_pkg, _root_ver0, _bit0, _root_id0, _nbits = load_root_from_meta(
        meta_coll, subgraph_name, bits[0]
    )
    root_pkg_canon = canonicalize_name(root_pkg)

    print(f"[root] pkg={root_pkg} bits={bits}")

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

    # For each bit, load root_id/root_time and the set of nodes in the subgraph,
    # plus frontiers (frontier -> [node_ids]) for frontier-ordered processing.
    bit_root_info: Dict[int, Tuple[int, int, str]] = {}
    bit_nodes: Dict[int, Set[int]] = {}
    bit_frontiers: Dict[int, Dict[int, List[int]]] = {}
    node_to_bits: Dict[int, Set[int]] = defaultdict(set)

    for bit in bits:
        root_pkg_b, root_ver_b, bit_index_b, root_id_b, _nbits_b = load_root_from_meta(
            meta_coll, subgraph_name, bit
        )
        if root_pkg_b != root_pkg:
            raise RuntimeError(
                f"Root package mismatch across bits: {root_pkg_b!r} vs {root_pkg!r}"
            )
        if root_id_b >= len(ctx.node_time) or ctx.node_time[root_id_b] is None:
            raise RuntimeError(f"Root node (bit={bit}) has no timestamp; cannot proceed.")
        root_time_b = int(ctx.node_time[root_id_b])
        bit_root_info[bit] = (root_id_b, root_time_b, root_ver_b)

        # Load or build frontiers for this bit, and derive nodes from them.
        frontier_map: Dict[int, int] = {}
        frontiers: Dict[int, List[int]] = {}

        # Mimic run_frontiers behavior:
        #   - If --frontiers-collection is provided, use "<frontiers-collection>_<bit>".
        #   - Otherwise, use the default "<subgraph>_<bit>_frontiers".
        coll_name = (
            f"{args.frontiers_collection}_{bit}"
            if args.frontiers_collection
            else f"{subgraph_name}_{bit}_frontiers"
        )
        try:
            frontier_map, frontiers, source_db = load_frontiers_with_fallback(
                frontiers_db=frontiers_db,
                pypi_db=pypi_db,
                collection_name=coll_name,
                root_id=root_id_b,
            )
            print(
                f"[frontiers] Loaded {len(frontier_map):,} nodes from {coll_name} "
                f"for bit {bit} (DB {source_db})"
            )
        except (RuntimeError, Exception) as e:
            print(f"[frontiers] Could not load {coll_name} from frontiers/pypi_dump DBs: {e}")

        if not frontiers:
            # Fallback: build frontiers from the subgraph edges for this bit.
            print(f"[frontiers] Building frontiers from subgraph for bit {bit} ...")
            print(f"[subgraph] Collecting nodes for bit {bit} ...")
            nodes_b = collect_subgraph_nodes_for_bit(
                subgraph_coll=subgraph_coll,
                bit_index=bit_index_b,
                mask_field=args.mask_field,
                batch_size=args.subgraph_batch_size,
            )
            nodes_b.add(root_id_b)
            print(f"[subgraph] bit {bit}: {len(nodes_b):,} nodes")
            print("[frontiers] Assigning nodes to frontiers (reverse BFS) ...")
            frontier_map = assign_frontiers(
                subgraph_coll=subgraph_coll,
                root_id=root_id_b,
                nodes=nodes_b,
                bit_index=bit_index_b,
                mask_field=args.mask_field,
                batch_size=args.subgraph_batch_size,
            )
            frontiers = group_nodes_by_frontier(nodes_b, frontier_map)
        else:
            # Derive nodes from frontier_map when loaded.
            nodes_b = set(frontier_map.keys())

        bit_nodes[bit] = nodes_b
        bit_frontiers[bit] = frontiers

        for nid in nodes_b:
            node_to_bits[nid].add(bit)

    # Prepare per-bit runners, CSV writers, and stats.
    runners: Dict[int, ResolutionRunner] = {}
    csv_files: Dict[int, Any] = {}
    csv_writers: Dict[int, csv.writer] = {}
    row_buffers: Dict[int, List[List[Any]]] = {}
    trees_dirs: Dict[int, Optional[str]] = {}

    os.makedirs(args.output_dir, exist_ok=True)

    def make_csv_name(bit: int) -> str:
        if args.output_file:
            if len(bits) == 1:
                return args.output_file
            base = args.output_file
            return f"{base}_bit{bit}.csv"
        return f"{subgraph_name}_{bit}_{args.csv_suffix}.csv"

    for bit in bits:
        nodes_b = bit_nodes[bit]
        root_id_b, _root_time_b, root_ver_b = bit_root_info[bit]
        print(f"[bit {bit}] root_ver={root_ver_b} root_id={root_id_b} nodes={len(nodes_b):,}")

        runners[bit] = ResolutionRunner(
            ctx,
            subgraph_nodes=nodes_b,
            disable_cache=not args.enable_negative_cache,
        )

        csv_name = make_csv_name(bit)
        csv_path = os.path.join(args.output_dir, csv_name)
        f = open(csv_path, "w", newline="")
        csv_files[bit] = f
        writer = csv.writer(f)
        csv_writers[bit] = writer
        writer.writerow(
            [
                "node_id",
                "resolved",
                "depth",
                "failure_reason",
                "rounds",
                "conflicts",
                "cache_hits",
                "cross_root_reuse",
                "reuse_source_bit",
            ]
        )
        row_buffers[bit] = []

        trees_dir: Optional[str] = None
        if args.debug:
            trees_dir = os.path.join(
                args.output_dir,
                f"{subgraph_name}_{bit}_resolved_trees_across",
            )
            os.makedirs(trees_dir, exist_ok=True)
            print(f"[debug] Resolved trees for bit {bit} will be written to {trees_dir!r}")
        trees_dirs[bit] = trees_dir

    from pipstyle.resolvelib.resolvers.exceptions import ResolverException

    # Per-bit stats
    num_resolved: Dict[int, int] = {bit: 0 for bit in bits}
    num_resolved_reached: Dict[int, int] = {bit: 0 for bit in bits}
    num_resolved_not_reached: Dict[int, int] = {bit: 0 for bit in bits}
    num_not_resolved: Dict[int, int] = {bit: 0 for bit in bits}

    # Track which (bit, node) pairs have been processed.
    processed: Set[Tuple[int, int]] = set()
    # Per node_id: last resolution state for cross-root reuse (newer bit -> older bit).
    cross_prev: Dict[int, Dict[str, Any]] = {}
    reuse_label_counts: Dict[int, Counter[str]] = {bit: Counter() for bit in bits}

    total_node_count = 0  # for cache/memory monitoring

    try:
        # Strategy 1 main loop:
        #   - Iterate primary bit in descending order (latest first).
        #   - For each node in that subgraph, resolve it for all bits that contain it,
        #     in descending bit order, skipping already-processed pairs.
        for primary_bit in bits:
            frontiers = bit_frontiers[primary_bit]
            total_nodes_primary = sum(len(v) for v in frontiers.values())
            print(
                f"[strategy1] Primary bit {primary_bit}: processing {total_nodes_primary:,} nodes "
                f"(frontier-by-frontier; will also resolve them for older bits when present)."
            )

            for frontier_num in sorted(frontiers.keys()):
                frontier_nodes = frontiers[frontier_num]
                print(
                    f"[strategy1] bit {primary_bit} frontier {frontier_num}: "
                    f"{len(frontier_nodes):,} nodes"
                )
                for node_id in tqdm(frontier_nodes, desc=f"bit {primary_bit} frontier {frontier_num}"):
                    bits_for_node = sorted(node_to_bits[node_id], reverse=True)
                    for bit in bits_for_node:
                        key = (bit, node_id)
                        if key in processed:
                            continue

                        processed.add(key)
                        total_node_count += 1
                        manage_caches(ctx, total_node_count, stats_interval=20000)

                        root_id_b, root_time_b, _root_ver_b = bit_root_info[bit]

                        nt = ctx.node_time[node_id] if node_id < len(ctx.node_time) else None
                        if nt is None:
                            row_buffers[bit].append(
                                [
                                    node_id,
                                    False,
                                    "",
                                    "no_timestamp",
                                    0,
                                    0,
                                    0,
                                    "",
                                    "",
                                ]
                            )
                            num_not_resolved[bit] += 1
                            continue

                        t_cutoff = max(int(nt), root_time_b)
                        runner = runners[bit]
                        trees_dir = trees_dirs[bit]

                        max_rss_delta = None
                        if args.max_rss_delta_gb is not None:
                            max_rss_delta = int(args.max_rss_delta_gb * (1024 ** 3))

                        bit_idx = bits_for_node.index(bit)
                        need_capture = (
                            args.enable_cross_root_reuse
                            and bit_idx < len(bits_for_node) - 1
                        )
                        prev = cross_prev.get(node_id)
                        cross_root_reuse = ""
                        reuse_source_bit = ""
                        reuse_done = False

                        def resolve_call(
                            forced_pins: Optional[Dict[int, int]] = None,
                            capture_reuse_snapshot: bool = False,
                        ) -> Tuple[bool, int, Optional[Dict[str, Any]], Dict[str, Any]]:
                            return runner.resolve(
                                node_id=node_id,
                                root_node_id=root_id_b,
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
                                forced_pins=forced_pins,
                                capture_reuse_snapshot=capture_reuse_snapshot,
                            )

                        # Reuse R2→R1 only when the resolution cutoff matches the prior run (same t_eff
                        # in max(node_time, root_time); see cross_subgraph_reuse_plan.md).
                        prev_t_ok = prev is None or prev.get("t_cutoff") == t_cutoff
                        if (
                            args.enable_cross_root_reuse
                            and prev is not None
                            and prev["bit"] > bit
                            and prev_t_ok
                        ):
                            prev_stats = prev["stats"]
                            prev_root_seen = prev_stats.get("root_name_id_seen", True)
                            if not prev_root_seen:
                                label = reuse_outcome_label_when_root_unseen(
                                    prev["resolved"],
                                    prev["depth"],
                                    prev_stats.get("failure_reason"),
                                )
                                if label is not None:
                                    stats = copy.deepcopy(prev_stats)
                                    resolved = prev["resolved"]
                                    depth = prev["depth"]
                                    tree = None
                                    cross_root_reuse = label
                                    reuse_source_bit = str(prev["bit"])
                                    reuse_done = True
                                    if args.verbose_cross_root_reuse:
                                        logger.info(
                                            "[cross-root-reuse] node=%s bit=%s <- bit=%s path=%s",
                                            node_id,
                                            bit,
                                            prev["bit"],
                                            label,
                                        )
                            elif should_try_s_common_pin(
                                prev["resolved"],
                                prev["depth"],
                                prev_root_seen,
                                prev.get("reuse_snapshot"),
                            ):
                                snaps = prev["reuse_snapshot"]
                                assert snaps is not None
                                pins = build_s_common_forced_pins(
                                    snaps["mapping_name_to_node"],
                                    snaps["forwards_name"],
                                    root_name_id,
                                )
                                if pins:
                                    try:
                                        resolved, depth, tree, stats = resolve_call(
                                            forced_pins=pins,
                                            capture_reuse_snapshot=need_capture,
                                        )
                                    except RecursionError:
                                        resolved = False
                                        depth = -1
                                        tree = None
                                        stats = {
                                            "failure_reason": "too_deep",
                                            "rounds": 0,
                                            "conflicts": 0,
                                            "cache_hits": 0,
                                            "root_name_id_seen": False,
                                        }
                                    except ResolverException:
                                        resolved = False
                                        depth = -1
                                        tree = None
                                        stats = {
                                            "failure_reason": "exception",
                                            "rounds": 0,
                                            "conflicts": 0,
                                            "cache_hits": 0,
                                            "root_name_id_seen": False,
                                        }
                                    if resolved:
                                        cross_root_reuse = "pin_s_common"
                                        reuse_source_bit = str(prev["bit"])
                                        reuse_done = True
                                        if args.verbose_cross_root_reuse:
                                            logger.info(
                                                "[cross-root-reuse] node=%s bit=%s pin_s_common from bit=%s",
                                                node_id,
                                                bit,
                                                prev["bit"],
                                            )
                                    else:
                                        try:
                                            resolved, depth, tree, stats = resolve_call(
                                                forced_pins=None,
                                                capture_reuse_snapshot=need_capture,
                                            )
                                        except RecursionError:
                                            resolved = False
                                            depth = -1
                                            tree = None
                                            stats = {
                                                "failure_reason": "too_deep",
                                                "rounds": 0,
                                                "conflicts": 0,
                                                "cache_hits": 0,
                                                "root_name_id_seen": False,
                                            }
                                        except ResolverException:
                                            resolved = False
                                            depth = -1
                                            tree = None
                                            stats = {
                                                "failure_reason": "exception",
                                                "rounds": 0,
                                                "conflicts": 0,
                                                "cache_hits": 0,
                                                "root_name_id_seen": False,
                                            }
                                        cross_root_reuse = "full_after_pin_fail"
                                        reuse_source_bit = str(prev["bit"])
                                        reuse_done = True
                                        if args.verbose_cross_root_reuse:
                                            logger.info(
                                                "[cross-root-reuse] node=%s bit=%s fallback full after pin fail (from bit=%s)",
                                                node_id,
                                                bit,
                                                prev["bit"],
                                            )

                        if not reuse_done:
                            try:
                                resolved, depth, tree, stats = resolve_call(
                                    forced_pins=None,
                                    capture_reuse_snapshot=need_capture,
                                )
                            except RecursionError:
                                resolved = False
                                depth = -1
                                tree = None
                                stats = {
                                    "failure_reason": "too_deep",
                                    "rounds": 0,
                                    "conflicts": 0,
                                    "cache_hits": 0,
                                    "root_name_id_seen": False,
                                }
                            except ResolverException:
                                resolved = False
                                depth = -1
                                tree = None
                                stats = {
                                    "failure_reason": "exception",
                                    "rounds": 0,
                                    "conflicts": 0,
                                    "cache_hits": 0,
                                    "root_name_id_seen": False,
                                }

                        if args.enable_cross_root_reuse:
                            st_store = dict(stats)
                            rs_snap = st_store.pop("reuse_snapshot", None)
                            cross_prev[node_id] = {
                                "bit": bit,
                                "t_cutoff": t_cutoff,
                                "resolved": resolved,
                                "depth": depth,
                                "stats": st_store,
                                "reuse_snapshot": rs_snap,
                            }

                        row_buffers[bit].append(
                            [
                                node_id,
                                resolved,
                                depth if depth >= 0 else "",
                                stats.get("failure_reason", ""),
                                stats.get("rounds", 0),
                                stats.get("conflicts", 0),
                                stats.get("cache_hits", 0),
                                cross_root_reuse,
                                reuse_source_bit,
                            ]
                        )
                        if cross_root_reuse:
                            reuse_label_counts[bit][cross_root_reuse] += 1

                        if resolved:
                            num_resolved[bit] += 1
                            if depth >= 0:
                                num_resolved_reached[bit] += 1
                            else:
                                num_resolved_not_reached[bit] += 1
                            if args.debug and tree is not None and trees_dir is not None:
                                tree_path = os.path.join(trees_dir, f"{node_id}.json")
                                with open(tree_path, "w") as tf:
                                    json.dump(tree, tf, indent=0)
                        else:
                            num_not_resolved[bit] += 1

            # Flush per-bit rows for the primary bit at the end of its pass.
            buf = row_buffers[primary_bit]
            if buf:
                csv_writers[primary_bit].writerows(buf)
                csv_files[primary_bit].flush()
                buf.clear()

        # Final flush for all bits
        for bit in bits:
            buf = row_buffers[bit]
            if buf:
                csv_writers[bit].writerows(buf)
                csv_files[bit].flush()
                buf.clear()
    finally:
        for f in csv_files.values():
            try:
                f.close()
            except Exception:
                pass

    # Print per-bit summary
    for bit in bits:
        n_res = num_resolved[bit]
        n_res_reached = num_resolved_reached[bit]
        n_res_not_reached = num_resolved_not_reached[bit]
        n_not = num_not_resolved[bit]
        total = n_res + n_not

        print(f"\n[summary bit={bit}]")
        print(f"  total_nodes           = {total:,}")
        print(f"  resolved              = {n_res:,}")
        print(f"    resolved_reached    = {n_res_reached:,}")
        print(f"    resolved_not_reached= {n_res_not_reached:,}")
        print(f"  not_resolved          = {n_not:,}")

    if args.enable_cross_root_reuse:
        grand: Counter[str] = Counter()
        for bit in bits:
            grand.update(reuse_label_counts[bit])
        if grand:
            print("\n[cross-root-reuse summary]")
            for bit in bits:
                if not reuse_label_counts[bit]:
                    continue
                print(f"  bit {bit}:")
                for label, n in sorted(reuse_label_counts[bit].items()):
                    print(f"    {label}: {n:,}")
            if len(bits) > 1:
                print("  all_bits:")
                for label, n in sorted(grand.items()):
                    print(f"    {label}: {n:,}")
            print(f"  rows_with_reuse_total: {sum(grand.values()):,}")


if __name__ == "__main__":
    run()

