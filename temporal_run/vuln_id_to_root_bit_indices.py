#!/usr/bin/env python3
"""
Map a PyPI package version list (from vuln_per_version for a given vuln_id) to
subgraph root bit indices using `<package>_subgraph__meta` (root_versions ordering).

Default stdout is only space-separated bit indices (for shell substitution), e.g.:
  other_script $(python temporal_run/vuln_id_to_root_bit_indices.py selenium PYSEC-2023-101)
Use --verbose for versions list, missing-from-meta, and nbits diagnostics.
"""

from __future__ import annotations

import argparse
import json
from typing import Any, Dict, List, Set

try:
    from pymongo import MongoClient
except ImportError:
    raise SystemExit("pymongo is required: pip install pymongo")


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=(
            "List root bit indices for a package whose versions in vuln_per_version "
            "include the given vuln_id, intersected with root_versions in subgraph meta. "
            "Default: stdout is space-separated indices only (use with $(...) for other scripts)."
        )
    )
    ap.add_argument(
        "package",
        help='Root package name as stored in vuln_per_version (e.g. "selenium").',
    )
    ap.add_argument("vuln_id", help='Vulnerability id (e.g. "PYSEC-2023-101").')
    ap.add_argument("--mongo-uri", default="mongodb://localhost:27017", help="MongoDB URI")
    ap.add_argument("--pypi-db", default="pypi_dump", help="Database with vuln_per_version")
    ap.add_argument("--subgraphs-db", default="subgraphs", help="Database with subgraph meta")
    ap.add_argument(
        "--vuln-collection",
        default="vuln_per_version",
        help="Collection name for per-version vulnerability rows",
    )
    ap.add_argument(
        "--meta-collection",
        default=None,
        help="Meta collection (default: <package>_subgraph__meta)",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        help="Print one JSON object with versions, bit_indices, and meta summary",
    )
    ap.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Print multi-line summary instead of space-separated indices only",
    )
    return ap.parse_args()


def versions_with_vuln(
    vuln_coll: Any,
    package: str,
    vuln_id: str,
) -> Set[str]:
    q: Dict[str, Any] = {
        "name": package,
        "vulnerabilities": {"$elemMatch": {"vuln_id": vuln_id}},
    }
    versions: Set[str] = set()
    for doc in vuln_coll.find(q, {"version": 1}):
        v = doc.get("version")
        if v is not None:
            versions.add(str(v))
    return versions


def load_meta(
    subgraphs_db: Any,
    meta_coll_name: str,
) -> Dict[str, Any]:
    doc = subgraphs_db[meta_coll_name].find_one({})
    if not doc:
        raise RuntimeError(f"Meta collection {meta_coll_name!r} is empty or missing.")
    return doc


def version_to_bit_index_map(root_versions: List[Any]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for i, rv in enumerate(root_versions):
        out[str(rv)] = i
    return out


def main() -> None:
    args = parse_args()
    meta_coll_name = args.meta_collection or f"{args.package}_subgraph__meta"

    client = MongoClient(args.mongo_uri)
    vuln_coll = client[args.pypi_db][args.vuln_collection]
    subgraphs_db = client[args.subgraphs_db]

    list_versions = sorted(versions_with_vuln(vuln_coll, args.package, args.vuln_id))

    meta = load_meta(subgraphs_db, meta_coll_name)
    root_versions = meta.get("root_versions") or []
    root_ids = meta.get("root_ids") or []
    nbits = int(meta.get("nbits", len(root_versions)))

    if len(root_versions) != len(root_ids):
        raise RuntimeError(
            f"Meta doc: root_versions length ({len(root_versions)}) != root_ids length ({len(root_ids)})."
        )
    vmap = version_to_bit_index_map(root_versions)
    bit_indices: List[int] = []
    missing_in_meta: List[str] = []
    for v in list_versions:
        if v in vmap:
            bit_indices.append(vmap[v])
        else:
            missing_in_meta.append(v)

    bit_indices_sorted = sorted(set(bit_indices))

    if args.json:
        print(
            json.dumps(
                {
                    "package": args.package,
                    "vuln_id": args.vuln_id,
                    "meta_collection": meta_coll_name,
                    "nbits": len(root_versions),
                    "versions_with_vuln": list_versions,
                    "versions_missing_from_root_versions": missing_in_meta,
                    "root_bit_indices": bit_indices_sorted,
                },
                indent=2,
            )
        )
    elif args.verbose:
        print(f"package={args.package} vuln_id={args.vuln_id}")
        print(f"meta={args.subgraphs_db}.{meta_coll_name} nbits={len(root_versions)}")
        if nbits != len(root_versions):
            print(
                f"Warning: nbits={nbits} != len(root_versions)={len(root_versions)}; using len(root_versions).",
            )
        print(f"versions_with_vuln ({len(list_versions)}): {list_versions}")
        if missing_in_meta:
            print(f"not_in_root_versions ({len(missing_in_meta)}): {missing_in_meta}")
        print(f"root_bit_indices (sorted): {bit_indices_sorted}")
    else:
        # stdout only: space-separated indices (clean for $(...) / backticks)
        print(" ".join(str(i) for i in bit_indices_sorted))


if __name__ == "__main__":
    main()
