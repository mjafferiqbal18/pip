#!/usr/bin/env python3
"""
Run frontier-based resolution for all sampled subgraphs from a CSV.

This follows run_frontiers behavior per subgraph/bit, with one key difference:
- After each subgraph finishes, subgraph-specific caches are cleared
  (negative cache via a fresh runner, plus header/chunk LRUs on the shared context).
- Subgraph-agnostic in-memory data loaded by load_context() is reused across runs.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import time
from collections import defaultdict
from pathlib import Path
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
    INTERSECTION_STRATEGY_SET,
    INTERSECTION_STRATEGY_LIST,
    INTERSECTION_STRATEGY_SET_EARLY,
)
from pipstyle.run_frontiers import (
    load_root_from_meta,
    collect_subgraph_nodes_for_bit,
    assign_frontiers,
    group_nodes_by_frontier,
    load_frontiers_with_fallback,
    manage_caches,
)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=(
            "Run run_frontiers logic for each sampled subgraph from CSV, "
            "reusing global context and clearing subgraph-specific caches between runs."
        )
    )
    ap.add_argument("--mongo-uri", default="mongodb://localhost:27017", help="MongoDB connection URI")
    ap.add_argument("--pypi-db", default="pypi_dump", help="Database name for PyPI collections")
    ap.add_argument("--frontiers-db", default="frontiers", help="Database name for precomputed frontiers collections")
    ap.add_argument("--subgraphs-db", default="subgraphs", help="Database name for subgraph collections")
    ap.add_argument(
        "--sampled-csv",
        default="sampleOutput/sampled_subgraphs_info.csv",
        help="CSV with sampled subgraphs (expects columns: pkg,bit_index)",
    )
    ap.add_argument("--output-dir", default="sampleOutput/output", help="Output directory for per-subgraph CSVs")

    ap.add_argument("--mask-field", default="roots_bits", help="Field used for bit filter on edges")
    ap.add_argument("--meta-coll", default=None, help="Meta collection name (default: <subgraph>__meta)")
    ap.add_argument("--subgraph-batch-size", type=int, default=100_000, help="Batch size when streaming subgraph edges")
    ap.add_argument(
        "--frontiers-collection",
        type=str,
        default=None,
        help=(
            "Optional fixed frontiers collection override. If unset, uses <subgraph>_<bit>_frontiers "
            "for each sampled row."
        ),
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
    ap.add_argument(
        "--group-by-name-id",
        action="store_true",
        help="Reorder nodes within each frontier by grouped name_id and effective time.",
    )
    ap.add_argument(
        "--disable-negative-cache",
        action="store_true",
        help="Disable negative failure cache. Default behavior keeps it enabled.",
    )
    ap.add_argument(
        "--continue-on-error",
        action="store_true",
        help="Continue with the next sampled subgraph if one run fails.",
    )
    return ap.parse_args()


def _load_sampled_jobs(csv_path: Path) -> List[Tuple[str, int]]:
    jobs: List[Tuple[str, int]] = []
    with csv_path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        required = {"pkg", "bit_index"}
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise RuntimeError(f"Sampled CSV missing required columns: {sorted(missing)}")
        for line_no, row in enumerate(reader, start=2):
            pkg = (row.get("pkg") or "").strip()
            bit_raw = (row.get("bit_index") or "").strip()
            if not pkg or not bit_raw:
                print(f"[sample] skip line {line_no}: missing pkg or bit_index")
                continue
            try:
                bit_index = int(bit_raw)
            except ValueError:
                print(f"[sample] skip line {line_no}: invalid bit_index={bit_raw!r}")
                continue
            jobs.append((pkg, bit_index))
    return jobs


def _clear_subgraph_specific_caches(ctx: ResolutionContext) -> None:
    """Clear caches that should not be carried across subgraphs."""
    if ctx.header_lru is not None:
        ctx.header_lru.clear_percentage(1.0)
    if ctx.chunk_lru is not None:
        ctx.chunk_lru.clear_percentage(1.0)
    if ctx.chunk_lru_large is not None:
        ctx.chunk_lru_large.clear_percentage(1.0)
    ctx.set_profile_timers(None)


def _run_one_subgraph(
    *,
    args: argparse.Namespace,
    ctx: ResolutionContext,
    client: Any,
    pkg: str,
    bit_index: int,
) -> str:
    subgraph_start_ts = time.perf_counter()
    subgraph_name = f"{pkg}_subgraph"
    pypi_db = client[args.pypi_db]
    frontiers_db = client[args.frontiers_db]
    sub_db = client[args.subgraphs_db]

    meta_name = args.meta_coll or f"{subgraph_name}__meta"
    meta_coll = sub_db[meta_name]
    subgraph_coll = sub_db[subgraph_name]

    root_pkg, root_ver, resolved_bit_index, root_id, nbits = load_root_from_meta(
        meta_coll, subgraph_name, bit_index
    )
    root_pkg_canon = canonicalize_name(root_pkg)
    print(
        f"\n[subgraph] {subgraph_name} bit={resolved_bit_index} "
        f"root_pkg={root_pkg} root_ver={root_ver} root_id={root_id} nbits={nbits}"
    )

    name_to_id = {v: k for k, v in ctx.name_id_to_name.items()}
    root_name_id = name_to_id.get(root_pkg_canon)
    if root_name_id is None:
        raise RuntimeError(f"Root package {root_pkg_canon!r} not found in name_ids.")
    if root_id >= len(ctx.node_time) or ctx.node_time[root_id] is None:
        raise RuntimeError("Root node has no timestamp; cannot proceed.")
    root_time = int(ctx.node_time[root_id])

    frontiers_collection_name = (
        args.frontiers_collection
        if args.frontiers_collection
        else f"{subgraph_name}_{resolved_bit_index}_frontiers"
    )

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
        print(f"[frontiers] Loaded {len(nodes):,} nodes from {source_db}.{frontiers_collection_name}")
    except Exception as e:
        print(f"[frontiers] Could not load from DBs ({frontiers_collection_name}): {e}")
        print("[frontiers] Building frontiers from scratch ...")
        nodes = collect_subgraph_nodes_for_bit(
            subgraph_coll, resolved_bit_index, args.mask_field, args.subgraph_batch_size
        )
        nodes.add(root_id)
        frontier_map = assign_frontiers(
            subgraph_coll, root_id, nodes, resolved_bit_index, args.mask_field, args.subgraph_batch_size
        )
        frontiers = group_nodes_by_frontier(nodes, frontier_map)

    os.makedirs(args.output_dir, exist_ok=True)
    csv_name = f"{subgraph_name}_{resolved_bit_index}_frontiers.csv"
    csv_path = os.path.join(args.output_dir, csv_name)

    trees_dir: Optional[str] = None
    if args.debug:
        trees_dir = os.path.join(args.output_dir, f"{subgraph_name}_{resolved_bit_index}_resolved_trees_frontiers")
        os.makedirs(trees_dir, exist_ok=True)

    # New runner per subgraph => fresh negative cache for this subgraph only.
    runner = ResolutionRunner(
        ctx,
        subgraph_nodes=nodes,
        disable_cache=args.disable_negative_cache,
    )

    num_resolved = 0
    num_resolved_reached = 0
    num_resolved_not_reached = 0
    num_not_resolved = 0
    total_node_count = 0

    from pipstyle.resolvelib.resolvers.exceptions import ResolverException

    with open(csv_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "node_id", "resolved", "depth",
            "failure_reason", "rounds", "conflicts", "cache_hits",
        ])

        row_buffer: List[List[Any]] = []
        flush_batch_size = 500

        def flush_rows() -> None:
            if row_buffer:
                writer.writerows(row_buffer)
                f.flush()
                row_buffer.clear()

        for frontier_num in sorted(frontiers.keys()):
            frontier_nodes = frontiers[frontier_num]
            print(f"[frontiers] Processing frontier {frontier_num} ({len(frontier_nodes):,} nodes) ...")

            if args.group_by_name_id:
                name_to_nodes: Dict[int, List[int]] = defaultdict(list)
                for nid in frontier_nodes:
                    name_id = int(ctx.node_name_id[nid]) if nid < len(ctx.node_name_id) and ctx.node_name_id[nid] is not None else -1
                    name_to_nodes[name_id].append(nid)

                def t_eff(nid: int) -> int:
                    nt = ctx.node_time[nid] if nid < len(ctx.node_time) else None
                    return max(int(nt), root_time) if nt is not None else -1

                grouped: List[Tuple[int, int, List[int]]] = []
                for name_id, grouped_nodes in name_to_nodes.items():
                    nodes_sorted = sorted(grouped_nodes, key=t_eff, reverse=True)
                    group_max = t_eff(nodes_sorted[0]) if nodes_sorted else -1
                    grouped.append((group_max, name_id, nodes_sorted))
                grouped.sort(key=lambda x: (-x[0], x[1]))
                frontier_nodes = []
                for _group_max, _name_id, nodes_sorted in grouped:
                    frontier_nodes.extend(nodes_sorted)

            for node_id in tqdm(frontier_nodes, desc=f"{subgraph_name} frontier {frontier_num}"):
                total_node_count += 1
                manage_caches(ctx, total_node_count, stats_interval=20000)

                nt = ctx.node_time[node_id] if node_id < len(ctx.node_time) else None
                if nt is None:
                    row_buffer.append([node_id, False, "", "no_timestamp", 0, 0, 0])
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
                    except (RecursionError, ResolverException):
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

                if len(row_buffer) >= flush_batch_size:
                    flush_rows()

        flush_rows()

    total_nodes = sum(len(v) for v in frontiers.values())
    elapsed_seconds = time.perf_counter() - subgraph_start_ts
    print(
        f"[summary] {subgraph_name} bit={resolved_bit_index} "
        f"elapsed={elapsed_seconds:.2f}s "
        f"total={total_nodes:,} resolved={num_resolved:,} "
        f"reached={num_resolved_reached:,} not_reached={num_resolved_not_reached:,} "
        f"not_resolved={num_not_resolved:,}"
    )
    return csv_path


def run() -> None:
    args = parse_args()
    if not _HAS_PYMONGO:
        raise RuntimeError("pymongo is required. Install with: pip install pymongo")

    sampled_csv = Path(args.sampled_csv).resolve()
    jobs = _load_sampled_jobs(sampled_csv)
    if not jobs:
        raise RuntimeError(f"No valid sampled rows found in {sampled_csv}")
    print(f"[sample] Loaded {len(jobs):,} sampled subgraph jobs from {sampled_csv}")

    client = MongoClient(args.mongo_uri)
    print("[load] Loading shared resolution context once ...")
    ctx = load_context(
        mongo_uri=args.mongo_uri,
        pypi_db=args.pypi_db,
        chunk_cache_cap=args.chunk_cache_cap,
        header_cache_cap=args.header_cache_cap,
        chunk_cache_size_threshold=args.chunk_cache_size_threshold,
        chunk_large_cache_cap=args.chunk_large_cache_cap,
    )

    os.makedirs(args.output_dir, exist_ok=True)
    generated_csvs: List[str] = []
    failures = 0

    for idx, (pkg, bit_index) in enumerate(jobs, start=1):
        print(f"\n=== [{idx}/{len(jobs)}] pkg={pkg} bit_index={bit_index} ===")
        try:
            csv_path = _run_one_subgraph(
                args=args,
                ctx=ctx,
                client=client,
                pkg=pkg,
                bit_index=bit_index,
            )
            generated_csvs.append(csv_path)
        except Exception as e:
            failures += 1
            print(f"[error] Failed {pkg} bit={bit_index}: {e}")
            if not args.continue_on_error:
                raise
        finally:
            # Clear subgraph-specific caches before moving to the next subgraph.
            _clear_subgraph_specific_caches(ctx)

    print(f"\n[done] Generated {len(generated_csvs):,} CSV files in {args.output_dir}")
    if failures:
        raise RuntimeError(f"Completed with {failures} failed subgraph runs.")


if __name__ == "__main__":
    run()

