#!/usr/bin/env python3
"""
Post-process a run_temporal_union CSV: collapse non-true_reached outcomes to not_exposed
and set time to min t_val over candidate (bit) tuples, matching run_temporal_union.

Requires the same Mongo/subgraph/root-bit-indices as the original run so node_to_bits
and root times match.

Usage:
  python3 temporal_run/postprocess_temporal_union_not_exposed.py \\
    --input-csv temporal_run/selenium_PYSEC-2023-206_.csv \\
    --output-csv temporal_run/selenium_PYSEC-2023-206_not_exposed.csv \\
    --subgraph selenium_subgraph \\
    --root-bit-indices $(python3 temporal_run/vuln_id_to_root_bit_indices.py selenium PYSEC-2023-206)
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

# Allow `python3 temporal_run/postprocess_....py` from repo root (local `pipstyle` package).
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    from pymongo import MongoClient

    _HAS_PYMONGO = True
except ImportError:
    _HAS_PYMONGO = False

from pipstyle import load_context
from pipstyle.run_frontiers import collect_subgraph_nodes_for_bit, load_root_from_meta
from pipstyle.run_temporal_union import _load_nodes_from_frontiers_silent


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=(
            "Relabel true_not_reached and false_* to not_exposed; "
            "set time to min(max(node_time, root_time(bit))) over bits containing the node."
        )
    )
    ap.add_argument("--input-csv", required=True, type=Path, help="Input temporal union CSV")
    ap.add_argument("--output-csv", required=True, type=Path, help="Output CSV path")
    ap.add_argument("--mongo-uri", default="mongodb://localhost:27017")
    ap.add_argument("--pypi-db", default="pypi_dump")
    ap.add_argument("--frontiers-db", default="frontiers")
    ap.add_argument("--subgraphs-db", default="subgraphs")
    ap.add_argument("--subgraph", required=True)
    ap.add_argument("--root-bit-indices", type=int, nargs="+", required=True)
    ap.add_argument("--mask-field", default="roots_bits")
    ap.add_argument("--meta-coll", default=None)
    ap.add_argument("--subgraph-batch-size", type=int, default=100_000)
    ap.add_argument("--frontiers-collection", type=str, default=None)
    ap.add_argument("--chunk-cache-cap", type=int, default=200_000)
    ap.add_argument("--chunk-large-cache-cap", type=int, default=20_000)
    ap.add_argument("--header-cache-cap", type=int, default=500_000)
    ap.add_argument("--chunk-cache-size-threshold", type=int, default=200)
    return ap.parse_args()


def build_node_to_bits_and_bit_root_info(
    *,
    client: Any,
    args: argparse.Namespace,
) -> Tuple[Dict[int, Set[int]], Dict[int, Tuple[int, int]], Any]:
    """Same bit-loading loop as run_temporal_union (no resolution)."""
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

    print("[load] Loading resolution context from MongoDB ...")
    ctx = load_context(
        mongo_uri=args.mongo_uri,
        pypi_db=args.pypi_db,
        chunk_cache_cap=args.chunk_cache_cap,
        header_cache_cap=args.header_cache_cap,
        chunk_cache_size_threshold=args.chunk_cache_size_threshold,
        chunk_large_cache_cap=args.chunk_large_cache_cap,
    )

    root_pkg, _v0, _b0, _rid0, _nbits = load_root_from_meta(meta_coll, subgraph_name, bits[0])

    bit_root_info: Dict[int, Tuple[int, int]] = {}
    node_to_bits: Dict[int, Set[int]] = defaultdict(set)

    for bit in bits:
        root_pkg_b, _rv, bit_index_b, root_id_b, _nb = load_root_from_meta(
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
        try:
            nodes_b, _frontier_map, _src = _load_nodes_from_frontiers_silent(
                frontiers_db=frontiers_db,
                pypi_db=pypi_db,
                collection_name=coll_name,
                root_id=root_id_b,
            )
            nodes_b.add(root_id_b)
        except Exception:
            nodes_b = collect_subgraph_nodes_for_bit(
                subgraph_coll=subgraph_coll,
                bit_index=bit_index_b,
                mask_field=args.mask_field,
                batch_size=args.subgraph_batch_size,
            )
            nodes_b.add(root_id_b)

        for nid in nodes_b:
            node_to_bits[nid].add(bit)

    return dict(node_to_bits), bit_root_info, ctx


def min_t_val_for_node(
    node_id: int,
    node_time_arr: List[Optional[int]],
    node_to_bits: Dict[int, Set[int]],
    bit_root_info: Dict[int, Tuple[int, int]],
) -> Optional[int]:
    """
    min over bits containing node_id of max(version_time, root_time(bit)).
    If node has no bits (e.g. false_not_in_sub), returns None.
    """
    if node_id < 0 or node_id >= len(node_time_arr):
        return None
    nt = node_time_arr[node_id]
    if nt is None:
        return None
    version_time = int(nt)
    bits = node_to_bits.get(node_id, set())
    if not bits:
        return None
    t_vals: List[int] = []
    for bit in bits:
        _rid, root_time = bit_root_info[bit]
        t_vals.append(max(version_time, root_time))
    return min(t_vals)


def run() -> None:
    args = parse_args()
    if not _HAS_PYMONGO:
        print("pymongo is required.", file=sys.stderr)
        sys.exit(1)

    client = MongoClient(args.mongo_uri)
    node_to_bits, bit_root_info, ctx = build_node_to_bits_and_bit_root_info(
        client=client, args=args
    )

    relabeled = Counter()
    kept = Counter()

    with args.input_csv.open(newline="", encoding="utf-8") as fin, args.output_csv.open(
        "w", newline="", encoding="utf-8"
    ) as fout:
        reader = csv.DictReader(fin)
        if reader.fieldnames != ["package", "temporal"]:
            print(
                f"Warning: expected columns package,temporal; got {reader.fieldnames}",
                file=sys.stderr,
            )
        writer = csv.DictWriter(fout, fieldnames=["package", "temporal"])
        writer.writeheader()

        for row in reader:
            pkg = row.get("package", "")
            raw = row.get("temporal", "[]")
            try:
                temporal = json.loads(raw)
            except json.JSONDecodeError as e:
                raise RuntimeError(f"Invalid JSON for package {pkg!r}: {e}") from e

            new_temporal: List[List[Any]] = []
            for item in temporal:
                if not isinstance(item, (list, tuple)) or len(item) < 4:
                    continue
                t_old, vid, depth, outcome = item[0], item[1], item[2], item[3]
                vid = int(vid)

                if outcome == "true_reached":
                    new_temporal.append([int(t_old), vid, int(depth), "true_reached"])
                    kept["true_reached"] += 1
                    continue

                # Keep false_not_in_sub unchanged.
                if outcome == "false_not_in_sub":
                    new_temporal.append([int(t_old), vid, -1, "false_not_in_sub"])
                    kept["false_not_in_sub"] += 1
                    continue

                # not_exposed: relabel + min t_val when node appears in selected bits
                min_t = min_t_val_for_node(
                    vid, ctx.node_time, node_to_bits, bit_root_info
                )
                if min_t is None:
                    # false_not_in_sub or missing timestamp / no bits: keep original time
                    t_use = int(t_old) if t_old is not None else -1
                else:
                    t_use = min_t

                new_temporal.append([t_use, vid, -1, "not_exposed"])
                relabeled[str(outcome)] += 1

            new_temporal.sort(key=lambda x: (int(x[0]), int(x[1])))
            writer.writerow({"package": pkg, "temporal": json.dumps(new_temporal, separators=(",", ":"))})

    print(f"[done] Wrote {args.output_csv}")
    print("[summary] kept true_reached:", dict(kept))
    print("[summary] relabeled by original outcome:", dict(relabeled))


if __name__ == "__main__":
    run()
