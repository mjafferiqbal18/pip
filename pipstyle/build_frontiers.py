#!/usr/bin/env python3
"""
Build frontiers for a subgraph and save to MongoDB collection.

This script precomputes frontiers (reverse BFS from root) and saves them to MongoDB
so they can be reused without rebuilding during testing.

Usage:
  python -m pipstyle.build_frontiers --subgraph idna_subgraph --root-bit-index 18
"""

from __future__ import annotations

import argparse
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


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Build frontiers for a subgraph and save to MongoDB."
    )
    ap.add_argument("--mongo-uri", default="mongodb://localhost:27017", help="MongoDB connection URI")
    ap.add_argument("--pypi-db", default="pypi_dump", help="Database name for PyPI collections")
    ap.add_argument(
        "--frontiers-db",
        default="frontiers",
        help="Database name where frontier collections are stored",
    )
    ap.add_argument("--subgraphs-db", default="subgraphs", help="Database name for subgraph collections")

    ap.add_argument("--subgraph", required=True, help="Subgraph collection name (e.g. idna_subgraph)")
    ap.add_argument(
        "--root-bit-index",
        type=int,
        default=None,
        help="Root version bit index (0..nbits-1). Default: latest (nbits-1).",
    )
    ap.add_argument("--mask-field", default="roots_bits", help="Field used for bit filter on edges")
    ap.add_argument("--meta-coll", default=None, help="Meta collection name (default: <subgraph>__meta)")
    ap.add_argument("--subgraph-batch-size", type=int, default=100_000, help="Batch size when streaming subgraph edges")
    ap.add_argument("--overwrite", action="store_true", help="Overwrite existing frontiers collection if it exists")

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


def save_frontiers_to_mongodb(
    frontiers_db: Any,
    collection_name: str,
    frontier_map: Dict[int, int],
    root_id: int,
    overwrite: bool = False,
) -> None:
    """
    Save frontiers to MongoDB collection.
    
    Collection format:
    - _id: node_id
    - frontier: frontier_number
    - root_id: root node_id (for verification)
    """
    coll = frontiers_db[collection_name]
    
    # Check if collection exists
    if coll.count_documents({}) > 0:
        if not overwrite:
            raise RuntimeError(
                f"Collection {collection_name} already exists with {coll.count_documents({})} documents. "
                "Use --overwrite to replace it."
            )
        print(f"[frontiers] Dropping existing collection {collection_name} ...")
        coll.drop()
    
    # Create index on frontier for efficient queries
    print(f"[frontiers] Creating index on frontier ...")
    coll.create_index("frontier")
    coll.create_index("_id")  # _id is already indexed, but explicit
    
    # Insert documents in batches
    print(f"[frontiers] Saving {len(frontier_map):,} nodes to {collection_name} ...")
    batch_size = 10000
    batch = []
    
    for node_id, frontier_num in tqdm(frontier_map.items(), desc="Saving frontiers"):
        batch.append({
            "_id": node_id,
            "frontier": frontier_num,
            "root_id": root_id,
        })
        
        if len(batch) >= batch_size:
            coll.insert_many(batch)
            batch = []
    
    # Insert remaining
    if batch:
        coll.insert_many(batch)
    
    print(f"[frontiers] Saved {len(frontier_map):,} nodes to {collection_name}")
    
    # Print statistics
    frontier_counts: Dict[int, int] = defaultdict(int)
    for frontier_num in frontier_map.values():
        frontier_counts[frontier_num] += 1
    
    print(f"[frontiers] Frontier distribution:")
    for fnum in sorted(frontier_counts.keys()):
        if fnum >= 0:
            print(f"  Frontier {fnum}: {frontier_counts[fnum]:,} nodes")
    if -1 in frontier_counts:
        print(f"  Frontier -1 (unreachable): {frontier_counts[-1]:,} nodes")


def run() -> None:
    args = parse_args()
    if not _HAS_PYMONGO:
        raise RuntimeError("pymongo is required. Install with: pip install pymongo")

    client = MongoClient(args.mongo_uri)
    frontiers_db = client[args.frontiers_db]
    sub_db = client[args.subgraphs_db]

    subgraph_name = args.subgraph
    meta_name = args.meta_coll or f"{subgraph_name}__meta"
    meta_coll = sub_db[meta_name]
    subgraph_coll = sub_db[subgraph_name]

    root_pkg, root_ver, bit_index, root_id, nbits = load_root_from_meta(
        meta_coll, subgraph_name, args.root_bit_index
    )
    print(f"[root] pkg={root_pkg} ver={root_ver} bit_index={bit_index} root_id={root_id} nbits={nbits}")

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

    # Collection name: <subgraphname>_<root_bit_idx>_frontiers
    collection_name = f"{subgraph_name}_{bit_index}_frontiers"
    
    print(f"[frontiers] Saving frontiers to collection: {collection_name}")
    save_frontiers_to_mongodb(
        frontiers_db, collection_name, frontier_map, root_id, overwrite=args.overwrite
    )

    print(f"[frontiers] Done! Frontiers saved to {args.frontiers_db}.{collection_name}")


if __name__ == "__main__":
    run()
