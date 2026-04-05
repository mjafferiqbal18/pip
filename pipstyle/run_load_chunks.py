#!/usr/bin/env python3
"""
Load the same context as run_frontiers (name_ids, node_ids, requires_python, adj_deps)
and additionally load global_graph_adj_chunks into a single in-memory map.

Map: key = (node_id, name_id), value = list of dst_ids in DB order (chunk 0, then chunk 1, ...).
Uses compact representation to reduce memory: packed 64-bit key and array.array('I') for dst_ids.
"""

from __future__ import annotations

import argparse
import array
import sys
from typing import Any, Dict, List, Tuple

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

try:
    import psutil
    _HAS_PSUTIL = True
except ImportError:
    _HAS_PSUTIL = False

from pipstyle import load_context
from pipstyle.loader import ResolutionContext

# Pack (node_id, name_id) into one int. name_id in [0, 744916] -> 20 bits; node_id up to ~7.4e6 -> 24 bits.
NAME_ID_BITS = 20
NAME_ID_MASK = (1 << NAME_ID_BITS) - 1


def pack_key(node_id: int, name_id: int) -> int:
    return (node_id << NAME_ID_BITS) | (name_id & NAME_ID_MASK)


def unpack_key(key: int) -> Tuple[int, int]:
    return (key >> NAME_ID_BITS, key & NAME_ID_MASK)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Load resolution context + full chunks DB into memory (compact representation)."
    )
    ap.add_argument("--mongo-uri", default="mongodb://localhost:27017", help="MongoDB connection URI")
    ap.add_argument("--pypi-db", default="pypi_dump", help="Database name for PyPI collections")
    ap.add_argument("--chunk-cache-cap", type=int, default=0, help="LRU cap for load_context (0 = minimal, we load chunks ourselves)")
    ap.add_argument("--header-cache-cap", type=int, default=0, help="LRU cap for headers in load_context")
    ap.add_argument("--chunk-cache-size-threshold", type=int, default=200, help="Unused here, for load_context API")
    ap.add_argument("--chunk-large-cache-cap", type=int, default=0, help="LRU cap for large chunks in load_context")
    ap.add_argument("--batch-size", type=int, default=50_000, help="Cursor batch size when streaming chunks")
    ap.add_argument("--no-context", action="store_true", help="Skip loading resolution context (only load chunks)")
    return ap.parse_args()


def load_chunks_into_map(
    chunks_coll: Any,
    batch_size: int,
) -> Dict[int, array.array]:
    """
    Stream global_graph_adj_chunks and build map: packed_key -> array.array('I') of dst_ids.
    For each (src_id, dep_name_id), chunks are merged in chunk-index order (0, 1, 2, ...).
    """
    # Intermediate: packed_key -> list of (chunk_index, dst_ids) so we can sort by chunk then concatenate
    by_key: Dict[int, List[Tuple[int, List[int]]]] = {}

    proj = {"src_id": 1, "dep_name_id": 1, "chunk": 1, "dst_ids": 1}
    cursor = chunks_coll.find({}, proj, no_cursor_timeout=True).batch_size(batch_size)
    doc_count = 0
    try:
        for doc in tqdm(cursor, desc="Chunks"):
            doc_count += 1
            src_id = doc.get("src_id")
            dep_name_id = doc.get("dep_name_id")
            chunk = doc.get("chunk")
            dst_ids_raw = doc.get("dst_ids") or []
            if src_id is None or dep_name_id is None or chunk is None:
                continue
            src_id = int(src_id)
            dep_name_id = int(dep_name_id)
            chunk = int(chunk)
            dst_ids = [int(x) for x in dst_ids_raw]
            key = pack_key(src_id, dep_name_id)
            if key not in by_key:
                by_key[key] = []
            by_key[key].append((chunk, dst_ids))
    finally:
        try:
            cursor.close()
        except Exception:
            pass

    print(f"[chunks] Read {doc_count:,} chunk documents, {len(by_key):,} distinct (node_id, name_id) keys")

    # Build final map: packed_key -> array.array('I') with dst_ids in chunk order
    result: Dict[int, array.array] = {}
    total_dst = 0
    for key, chunk_list in tqdm(by_key.items(), desc="Merging chunks"):
        chunk_list.sort(key=lambda x: x[0])
        combined = array.array("I")
        for _chunk_idx, dsts in chunk_list:
            combined.extend(dsts)
            total_dst += len(dsts)
        result[key] = combined

    print(f"[chunks] Total dst_ids: {total_dst:,}")
    return result


def main() -> None:
    args = parse_args()
    if not _HAS_PYMONGO:
        print("pymongo is required. Install with: pip install pymongo", file=sys.stderr)
        sys.exit(1)

    client = MongoClient(
        args.mongo_uri,
        maxPoolSize=50,
        minPoolSize=10,
        maxIdleTimeMS=30000,
        serverSelectionTimeoutMS=5000,
    )
    db = client[args.pypi_db]
    chunks_coll = db["global_graph_adj_chunks"]

    ctx: ResolutionContext | None = None
    if not args.no_context:
        print("[load] Loading resolution context from MongoDB (same as run_frontiers) ...")
        ctx = load_context(
            mongo_uri=args.mongo_uri,
            pypi_db=args.pypi_db,
            chunk_cache_cap=args.chunk_cache_cap,
            header_cache_cap=args.header_cache_cap,
            chunk_cache_size_threshold=args.chunk_cache_size_threshold,
            chunk_large_cache_cap=args.chunk_large_cache_cap,
        )
        print("[load] Context loaded (name_ids, node_ids, requires_python, adj_deps).")

    print("[chunks] Loading global_graph_adj_chunks into map (compact: packed key, array.array('I') values) ...")
    chunks_map = load_chunks_into_map(chunks_coll, args.batch_size)

    # Rough memory estimate
    num_keys = len(chunks_map)
    num_dst = sum(len(arr) for arr in chunks_map.values())
    # Packed key: 8 bytes; array.array('I'): 4 bytes per dst_id + small array overhead
    bytes_keys = num_keys * 8
    bytes_arrays = num_keys * (4 * 8) + num_dst * 4  # ~32 bytes overhead per array + 4 bytes per int
    total_mb = (bytes_keys + bytes_arrays) / (1024 * 1024)
    print(f"[memory] Approximate: {num_keys:,} keys, {num_dst:,} dst_ids -> ~{total_mb:.1f} MiB")

    # Sample: first key
    if chunks_map:
        first_key = next(iter(chunks_map))
        node_id, name_id = unpack_key(first_key)
        arr = chunks_map[first_key]
        print(f"[sample] First key: node_id={node_id}, name_id={name_id} -> {len(arr):,} dst_ids")

    if _HAS_PSUTIL:
        proc = psutil.Process()
        rss_mb = proc.memory_info().rss / (1024 * 1024)
        print(f"[memory] Process RSS: {rss_mb:.1f} MiB")

    print("[chunks] Done.")
    return


if __name__ == "__main__":
    main()
