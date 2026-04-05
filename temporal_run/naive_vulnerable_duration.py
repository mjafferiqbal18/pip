#!/usr/bin/env python3
"""
From a naive run_temporal_union CSV, compute per-package vulnerable exposure windows.

Walk temporal tuples in time order (tie-break node_id), repeating:
- Advance to the next true_reached (skip anything that is not true_reached, including
  leading false_not_in_sub).
- From that exposure, scan forward for the next false_not_in_sub to close the window.
- After a close, continue after that tuple to find further exposure episodes.

The `package` column is the canonical package name (A). Each vulnerable_interval tuple
stores the exposure point (version, depth, time) from the true_reached row, then the
closer version/time if any (false_not_in_sub), then duration:
    [[version_start, depth_exposure, t_exposure, version_end|null, t_end|null, duration|null], ...]
  depth_exposure is only from the true_reached tuple (the exposure point).
  duration = t_end - t_exposure when closed, else null on the last tuple if still open.

If the timeline ends while exposed (no later false_not_in_sub), the last interval has
null end and null duration; scanning stops.

Packages with no true_reached are omitted from the output.

Version strings come from global_graph_node_ids.version in Mongo (batched by id).

Usage:
  python3 temporal_run/naive_vulnerable_duration.py \\
    --input-csv temporal_run/selenium_PYSEC-2023-206-naive.csv \\
    --output-csv temporal_run/selenium_PYSEC-2023-206_naive_vuln_duration.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    from pymongo import MongoClient

    _HAS_PYMONGO = True
except ImportError:
    _HAS_PYMONGO = False


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Naive temporal CSV -> vulnerable duration per package.")
    ap.add_argument("--input-csv", required=True, type=Path)
    ap.add_argument("--output-csv", required=True, type=Path)
    ap.add_argument("--mongo-uri", default="mongodb://localhost:27017")
    ap.add_argument("--pypi-db", default="pypi_dump")
    ap.add_argument("--node-id-batch-size", type=int, default=10_000)
    ap.add_argument(
        "--debug",
        action="store_true",
        help="Print per-package messages when multiple intervals are found.",
    )
    return ap.parse_args()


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
    """node_id -> PyPI version string from global_graph_node_ids.version."""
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


def compute_intervals(
    temporal: List[List[Any]],
    version_of: Dict[int, str],
) -> List[List[Any]]:
    """
    Returns a list of
      [version_start, depth_exposure, t_exp, version_end|None, t_end|None, dur|None].
    depth_exposure is taken only from the true_reached row.
    Empty if there was no true_reached at any point.
    """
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
        while j < len(items) and items[j][3] != "false_not_in_sub":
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

    args.output_csv.parent.mkdir(parents=True, exist_ok=True)
    with args.input_csv.open(newline="", encoding="utf-8") as fin, args.output_csv.open(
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

            intervals = compute_intervals(temporal, version_of)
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

    print(f"[done] Wrote {written:,} rows to {args.output_csv}")
    print(f"[summary] skipped (no true_reached / bad row): {skipped_no_exposure:,}")
    if args.debug:
        print(f"[summary] packages with 2+ intervals: {multi_interval_packages:,}")


if __name__ == "__main__":
    run()
