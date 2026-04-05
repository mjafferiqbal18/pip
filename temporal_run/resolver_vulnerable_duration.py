#!/usr/bin/env python3
"""
Non-naive temporal union CSV -> vulnerable exposure windows per package.

Expects temporal rows like run_temporal_union + postprocess (true_reached, not_exposed,
false_not_in_sub). Same interval schema as naive_vulnerable_duration.py:

  [[version_start, depth_exposure, t_exposure, version_end|null, t_end|null, duration|null], ...]

Strategy 1 (default): after true_reached, close on first not_exposed OR false_not_in_sub.
Strategy 2 (--strategy 2): before true_reached, skip not_exposed and false_not_in_sub
  (same as skipping any non-exposure); after true_reached, close only on false_not_in_sub.

Output path: if --output-csv is path/to/name.csv, writes path/to/name_1.csv or name_2.csv.

Usage:
  python3 temporal_run/resolver_vulnerable_duration.py \\
    --input-csv temporal_run/selenium_PYSEC-2023-206_not_exposed.csv \\
    --output-csv temporal_run/selenium_PYSEC-2023-206_resolver_vuln_duration.csv

  python3 temporal_run/resolver_vulnerable_duration.py --strategy 2 ...  # -> *_2.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    from pymongo import MongoClient

    _HAS_PYMONGO = True
except ImportError:
    _HAS_PYMONGO = False

CLOSERS_STRATEGY_1: Set[str] = {"not_exposed", "false_not_in_sub"}


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Postprocessed resolver temporal CSV -> vulnerable duration per package.",
    )
    ap.add_argument("--input-csv", required=True, type=Path)
    ap.add_argument(
        "--output-csv",
        required=True,
        type=Path,
        help="Base path; written as <stem>_<strategy>.<suffix> (e.g. out.csv -> out_1.csv).",
    )
    ap.add_argument(
        "--strategy",
        type=int,
        choices=[1, 2],
        default=1,
        help=(
            "1: close interval on first not_exposed or false_not_in_sub. "
            "2: close only on false_not_in_sub (skip not_exposed while seeking close)."
        ),
    )
    ap.add_argument("--mongo-uri", default="mongodb://localhost:27017")
    ap.add_argument("--pypi-db", default="pypi_dump")
    ap.add_argument("--node-id-batch-size", type=int, default=10_000)
    ap.add_argument(
        "--debug",
        action="store_true",
        help="Print per-package messages when multiple intervals are found.",
    )
    return ap.parse_args()


def output_path_for_strategy(base: Path, strategy: int) -> Path:
    return base.parent / f"{base.stem}_{strategy}{base.suffix}"


def collect_node_ids_from_csv(path: Path) -> Set[int]:
    ids: Set[int] = set()
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            raw = row.get("temporal", "[]")
            try:
                temporal = json.loads(raw)
            except json.JSONDecodeError:
                continue
            for item in temporal:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    try:
                        ids.add(int(item[1]))
                    except (TypeError, ValueError):
                        pass
    return ids


def load_node_id_to_version(
    *,
    client: Any,
    pypi_db: str,
    node_ids: Set[int],
    batch_size: int,
) -> Dict[int, str]:
    if not node_ids:
        return {}
    coll = client[pypi_db]["global_graph_node_ids"]
    out: Dict[int, str] = {}
    buf: List[int] = []

    def flush() -> None:
        nonlocal buf
        if not buf:
            return
        for doc in coll.find({"id": {"$in": buf}}, {"id": 1, "version": 1}):
            nid = doc.get("id")
            if nid is None:
                continue
            nid_i = int(nid)
            ver = doc.get("version")
            out[nid_i] = str(ver) if ver is not None else str(nid_i)
        buf = []

    for nid in sorted(node_ids):
        buf.append(nid)
        if len(buf) >= batch_size:
            flush()
    flush()
    return out


def sort_key_tuple(item: List[Any]) -> Tuple[int, int]:
    t = int(item[0]) if item[0] is not None else 0
    v = int(item[1]) if item[1] is not None else 0
    return t, v


def _depth_from_item(item: List[Any]) -> int:
    d = item[2] if len(item) > 2 else None
    if d is None or d == "":
        return -1
    try:
        return int(d)
    except (TypeError, ValueError):
        return -1


def _is_closer(outcome: Any, strategy: int) -> bool:
    o = str(outcome) if outcome is not None else ""
    if strategy == 1:
        return o in CLOSERS_STRATEGY_1
    return o == "false_not_in_sub"


def compute_intervals(
    temporal: List[List[Any]],
    version_of: Dict[int, str],
    strategy: int,
) -> List[List[Any]]:
    items: List[List[Any]] = []
    for it in temporal:
        if isinstance(it, (list, tuple)) and len(it) >= 4:
            items.append([it[0], it[1], it[2], it[3]])
    items.sort(key=sort_key_tuple)

    intervals: List[List[Any]] = []
    i = 0
    while i < len(items):
        while i < len(items) and items[i][3] != "true_reached":
            i += 1
        if i >= len(items):
            break

        t_exp = int(items[i][0])
        v_exp = int(items[i][1])
        depth_exposure = _depth_from_item(items[i])
        ver_start = version_of.get(v_exp, str(v_exp))

        j = i + 1
        while j < len(items) and not _is_closer(items[j][3], strategy):
            j += 1

        if j >= len(items):
            intervals.append([ver_start, depth_exposure, t_exp, None, None, None])
            break

        t_end = int(items[j][0])
        v_end = int(items[j][1])
        ver_end = version_of.get(v_end, str(v_end))
        intervals.append([ver_start, depth_exposure, t_exp, ver_end, t_end, t_end - t_exp])
        i = j + 1

    return intervals


def run() -> None:
    args = parse_args()
    if not _HAS_PYMONGO:
        print("pymongo is required.", file=sys.stderr)
        sys.exit(1)

    out_path = output_path_for_strategy(args.output_csv, args.strategy)
    print(f"[config] strategy={args.strategy} -> {out_path}")

    node_ids = collect_node_ids_from_csv(args.input_csv)
    client = MongoClient(args.mongo_uri)
    version_of = load_node_id_to_version(
        client=client,
        pypi_db=args.pypi_db,
        node_ids=node_ids,
        batch_size=args.node_id_batch_size,
    )

    written = 0
    skipped_no_exposure = 0
    multi_interval_packages = 0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with args.input_csv.open(newline="", encoding="utf-8") as fin, out_path.open(
        "w", newline="", encoding="utf-8"
    ) as fout:
        reader = csv.DictReader(fin)
        writer = csv.DictWriter(
            fout,
            fieldnames=["package", "vulnerable_interval"],
        )
        writer.writeheader()

        for row in reader:
            pkg = (row.get("package") or "").strip()
            raw = row.get("temporal", "[]")
            try:
                temporal = json.loads(raw)
            except json.JSONDecodeError:
                skipped_no_exposure += 1
                continue
            if not isinstance(temporal, list):
                skipped_no_exposure += 1
                continue

            intervals = compute_intervals(temporal, version_of, args.strategy)
            if not intervals:
                skipped_no_exposure += 1
                continue

            if len(intervals) > 1:
                multi_interval_packages += 1
                if args.debug:
                    print(
                        f"[debug] multiple intervals ({len(intervals)}): package={pkg!r}",
                        flush=True,
                    )

            writer.writerow(
                {
                    "package": pkg,
                    "vulnerable_interval": json.dumps(intervals, separators=(",", ":")),
                }
            )
            written += 1

    print(f"[done] Wrote {written:,} rows to {out_path}")
    print(f"[summary] skipped (no true_reached / bad row): {skipped_no_exposure:,}")
    if args.debug:
        print(f"[summary] packages with 2+ intervals: {multi_interval_packages:,}")


if __name__ == "__main__":
    run()
