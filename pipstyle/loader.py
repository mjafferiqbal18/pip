"""
Load in-memory collections from MongoDB and provide LRU-backed chunk and header access.

Collections loaded into memory:
- global_graph_name_ids
- global_graph_node_ids
- global_graph_requires_python_with_timestamps
- global_graph_adj_deps

Collections queried on-demand with LRU caching:
- global_graph_adj_chunks
- global_graph_adj_headers
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Default timeout for point lookups (ms). Prevents hanging queries.
DEFAULT_QUERY_TIMEOUT_MS = 5000

# Optional: only needed when loading from MongoDB
try:
    from pymongo import MongoClient
    from pymongo.database import Database
    from pymongo.collection import Collection
    _HAS_PYMONGO = True
except ImportError:
    _HAS_PYMONGO = False
    MongoClient = None  # type: ignore
    Database = None  # type: ignore
    Collection = None  # type: ignore


def _epoch_from_dt(x: Any) -> Optional[int]:
    """Convert BSON datetime to epoch seconds. Return None if missing."""
    if x is None:
        return None
    try:
        return int(x.timestamp())
    except Exception:
        return None


class LRUCache:
    """Generic LRU cache supporting different key types with statistics tracking."""

    def __init__(self, cap: int):
        self.cap = max(0, int(cap))
        self._od: OrderedDict = OrderedDict()
        self.hits = 0
        self.misses = 0
        self.evictions = 0

    def get(self, k: Any) -> Any:
        if self.cap <= 0:
            return None
        if k in self._od:
            self._od.move_to_end(k)
            self.hits += 1
            return self._od[k]
        self.misses += 1
        return None

    def has_key(self, k: Any) -> bool:
        """Check if key exists in cache (even if value is None)."""
        if self.cap <= 0:
            return False
        return k in self._od

    def put(self, k: Any, v: Any) -> None:
        if self.cap <= 0:
            return
        if k in self._od:
            self._od.move_to_end(k)
            self._od[k] = v
            return
        self._od[k] = v
        while len(self._od) > self.cap:
            self._od.popitem(last=False)
            self.evictions += 1

    def clear_percentage(self, percentage: float = 0.7) -> int:
        """
        Clear the oldest `percentage` of entries.
        
        Args:
            percentage: Fraction of entries to clear (0.0 to 1.0)
        
        Returns:
            Number of entries cleared
        """
        if self.cap <= 0 or percentage <= 0.0:
            return 0
        target_size = int(len(self._od) * (1 - percentage))
        cleared = 0
        while len(self._od) > target_size:
            self._od.popitem(last=False)
            cleared += 1
        return cleared

    def get_stats(self) -> dict:
        """Return cache statistics."""
        total = self.hits + self.misses
        hit_rate = self.hits / total if total > 0 else 0.0
        return {
            "size": len(self._od),
            "capacity": self.cap,
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": hit_rate,
            "evictions": self.evictions,
        }

    def __len__(self) -> int:
        return len(self._od)


@dataclass
class ChunkInfo:
    chunk: int
    n: int
    min_t: Optional[int]
    max_t: Optional[int]


@dataclass
class DepHeader:
    src_id: int
    dep_name_id: int
    chunks: List[ChunkInfo]
    min_t: Optional[int]
    max_t: Optional[int]


@dataclass
class ResolutionContext:
    """
    In-memory context for resolution: arrays indexed by node_id and lookup maps.
    Chunks and headers are fetched on-demand and cached with LRU.
    """

    # Arrays indexed by node_id (length = max_node_id + 1)
    node_py_mask: List[int]
    node_time: List[Optional[int]]
    node_name_id: List[Optional[int]]

    # name_id -> name (and optionally name -> name_id)
    name_id_to_name: Dict[int, str] = field(default_factory=dict)

    # src_id -> list of dep_name_id (direct dependencies) - loaded in memory
    adj_deps: Dict[int, List[int]] = field(default_factory=dict)

    # LRU caches for on-demand loading
    # - chunk_lru: caches "small" chunks (existing behavior for chunk 0 up to a size threshold)
    # - chunk_lru_large: optional cache for all other chunks (including large chunk 0 and all chunk>0)
    chunk_lru: Optional[LRUCache] = None  # small-chunk cache
    header_lru: Optional[LRUCache] = None
    chunk_lru_large: Optional[LRUCache] = None

    # Small-chunk threshold: chunk 0 with len(dst_ids) < this goes to chunk_lru.
    # Everything else (including larger chunk 0 and all chunk>0) goes to chunk_lru_large
    # when that cache is enabled.
    chunk_cache_size_threshold: int = 200

    # For on-demand loading (when using MongoDB)
    chunks_coll: Any = None  # pymongo Collection or None if using preloaded data only
    adj_headers_coll: Any = None  # pymongo Collection or None if using preloaded data only
    client: Any = None  # MongoClient instance for session management

    # Optional pipeline-stage timers (set by runner when profile=True)
    _profile_timers: Any = field(default=None, repr=False, init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_profile_timers", None)

    def set_profile_timers(self, timers: Optional[Any]) -> None:
        """Set or clear the timers object used for profiling (chunk/header time)."""
        self._profile_timers = timers

    def get_chunk(self, src_id: int, dep_name_id: int, chunk: int) -> List[int]:
        """Return dst_ids for the given chunk (from cache or DB). No per-call session; uses shared client pool."""
        t0 = time.perf_counter() if getattr(self, "_profile_timers", None) else None
        try:
            key = (src_id, dep_name_id, chunk)
            # Check small and large chunk caches
            if self.chunk_lru is not None:
                cached = self.chunk_lru.get(key)
                if cached is not None:
                    if self._profile_timers is not None:
                        self._profile_timers.add_chunk_call(len(cached))
                    return cached
            if self.chunk_lru_large is not None:
                cached_large = self.chunk_lru_large.get(key)
                if cached_large is not None:
                    if self._profile_timers is not None:
                        self._profile_timers.add_chunk_call(len(cached_large))
                    return cached_large
            if self.chunks_coll is not None:
                try:
                    doc = self.chunks_coll.find_one(
                        {"src_id": src_id, "dep_name_id": dep_name_id, "chunk": chunk},
                        {"dst_ids": 1},
                        max_time_ms=DEFAULT_QUERY_TIMEOUT_MS,
                    )
                except Exception as e:
                    logger.warning(
                        "MongoDB get_chunk error (%s): %s",
                        type(e).__name__,
                        e,
                        exc_info=False,
                    )
                    dst_ids = []
                    # Apply same caching policy on error path (dst_ids will be empty, but that's fine).
                    if self.chunk_lru is not None and chunk == 0 and len(dst_ids) < self.chunk_cache_size_threshold:
                        self.chunk_lru.put(key, dst_ids)
                    elif self.chunk_lru_large is not None:
                        self.chunk_lru_large.put(key, dst_ids)
                    if self._profile_timers is not None:
                        self._profile_timers.add_chunk_call(len(dst_ids))
                    return dst_ids
                dst_ids = [int(x) for x in (doc.get("dst_ids") or [])] if doc else []
                # Small vs large chunk caching policy:
                # - If chunk 0 and "small" -> small cache
                # - Else (chunk != 0 OR large) -> large cache (if enabled)
                if chunk == 0 and self.chunk_lru is not None and len(dst_ids) < self.chunk_cache_size_threshold:
                    self.chunk_lru.put(key, dst_ids)
                elif self.chunk_lru_large is not None:
                    self.chunk_lru_large.put(key, dst_ids)
                if self._profile_timers is not None:
                    self._profile_timers.add_chunk_call(len(dst_ids))
                return dst_ids
            if self._profile_timers is not None:
                self._profile_timers.add_chunk_call(0)
            return []
        finally:
            if t0 is not None and getattr(self, "_profile_timers", None):
                self._profile_timers.add_chunk_header(time.perf_counter() - t0)

    def get_dep_name_ids(self, src_id: int) -> List[int]:
        """Return list of dep_name_id for src_id (from preloaded dict)."""
        return self.adj_deps.get(src_id, [])

    @contextmanager
    def get_session(self):
        """
        Get a MongoDB session with proper cleanup.
        
        Usage:
            with ctx.get_session() as session:
                doc = coll.find_one({}, session=session)
        """
        if self.client is None:
            yield None
            return
        session = self.client.start_session()
        try:
            yield session
        finally:
            session.end_session()

    def get_header(self, src_id: int, dep_name_id: int) -> Optional[DepHeader]:
        """Return DepHeader for (src_id, dep_name_id) (from cache or DB)."""
        t0 = time.perf_counter() if getattr(self, "_profile_timers", None) else None
        try:
            key = (src_id, dep_name_id)
            
            # Try cache first - check if key exists (even if value is None)
            if self.header_lru is not None and self.header_lru.has_key(key):
                cached = self.header_lru.get(key)
                return cached  # Could be None if we cached that header doesn't exist
            
            # Query from DB if collection is available. No per-call session; uses shared client pool.
            if self.adj_headers_coll is not None:
                try:
                    doc = self.adj_headers_coll.find_one(
                        {"src_id": src_id, "dep_name_id": dep_name_id},
                        {"src_id": 1, "dep_name_id": 1, "mi": 1, "ma": 1, "n": 1, "total": 1},
                        max_time_ms=DEFAULT_QUERY_TIMEOUT_MS,
                    )
                except Exception as e:
                    logger.warning(
                        "MongoDB get_header error (%s): %s",
                        type(e).__name__,
                        e,
                        exc_info=False,
                    )
                    if self.header_lru is not None:
                        self.header_lru.put(key, None)
                    return None

                if not doc:
                    if self.header_lru is not None:
                        self.header_lru.put(key, None)
                    return None

                mi = doc.get("mi") or []
                ma = doc.get("ma") or []
                nn = doc.get("n") or []
                if not (isinstance(mi, list) and isinstance(ma, list) and isinstance(nn, list)):
                    if self.header_lru is not None:
                        self.header_lru.put(key, None)
                    return None

                L = len(nn)
                if len(mi) != L or len(ma) != L:
                    if self.header_lru is not None:
                        self.header_lru.put(key, None)
                    return None

                chunks_list: List[ChunkInfo] = []
                overall_min = None
                overall_max = None
                for idx in range(L):
                    min_t = int(mi[idx]) if mi[idx] is not None else None
                    max_t = int(ma[idx]) if ma[idx] is not None else None
                    cnt = int(nn[idx]) if nn[idx] is not None else 0
                    chunks_list.append(ChunkInfo(chunk=idx, n=cnt, min_t=min_t, max_t=max_t))
                    if min_t is not None:
                        overall_min = min_t if overall_min is None else min(overall_min, min_t)
                    if max_t is not None:
                        overall_max = max_t if overall_max is None else max(overall_max, max_t)

                header = DepHeader(
                    src_id=int(doc["src_id"]),
                    dep_name_id=int(doc["dep_name_id"]),
                    chunks=chunks_list,
                    min_t=overall_min,
                    max_t=overall_max,
                )
                if self.header_lru is not None:
                    self.header_lru.put(key, header)
                return header

            return None
        finally:
            if t0 is not None and getattr(self, "_profile_timers", None):
                self._profile_timers.add_chunk_header(time.perf_counter() - t0)

    def get_chunks_bulk(self, src_id: int, dep_name_id: int, chunks: List[int]) -> Dict[int, List[int]]:
        """
        Best-effort bulk fetch of multiple chunks for a single edge.
        Returns a mapping chunk_index -> dst_ids. Falls back to per-chunk get_chunk
        when bulk fetch is not available.
        """
        result: Dict[int, List[int]] = {}
        if not chunks:
            return result

        # If we don't have a collection or bulk fetch is not possible, fall back to per-chunk get_chunk.
        if self.chunks_coll is None:
            for ch in chunks:
                result[ch] = self.get_chunk(src_id, dep_name_id, ch)
            return result

        t0 = time.perf_counter() if getattr(self, "_profile_timers", None) else None
        try:
            # First, try to satisfy as many chunks as possible from caches.
            missing: List[int] = []
            for ch in chunks:
                key = (src_id, dep_name_id, ch)
                cached: Optional[List[int]] = None
                if self.chunk_lru is not None:
                    cached = self.chunk_lru.get(key)
                if cached is None and self.chunk_lru_large is not None:
                    cached = self.chunk_lru_large.get(key)
                if cached is not None:
                    result[ch] = cached
                    if self._profile_timers is not None:
                        self._profile_timers.add_chunk_call(len(cached))
                else:
                    missing.append(ch)

            if not missing:
                return result

            # Bulk query for missing chunks.
            try:
                cursor = self.chunks_coll.find(
                    {
                        "src_id": src_id,
                        "dep_name_id": dep_name_id,
                        "chunk": {"$in": missing},
                    },
                    {"chunk": 1, "dst_ids": 1},
                    max_time_ms=DEFAULT_QUERY_TIMEOUT_MS,
                )
                found: Dict[int, List[int]] = {}
                for doc in cursor:
                    ch = int(doc.get("chunk"))
                    dst_ids = [int(x) for x in (doc.get("dst_ids") or [])]
                    found[ch] = dst_ids
            except Exception as e:
                logger.warning(
                    "MongoDB get_chunks_bulk error (%s): %s",
                    type(e).__name__,
                    e,
                    exc_info=False,
                )
                # Fallback to per-chunk get_chunk on error.
                for ch in missing:
                    result[ch] = self.get_chunk(src_id, dep_name_id, ch)
                return result

            for ch in missing:
                key = (src_id, dep_name_id, ch)
                dst_ids = found.get(ch, [])
                result[ch] = dst_ids
                # Cache according to small/large policy.
                if ch == 0 and self.chunk_lru is not None and len(dst_ids) < self.chunk_cache_size_threshold:
                    self.chunk_lru.put(key, dst_ids)
                elif self.chunk_lru_large is not None:
                    self.chunk_lru_large.put(key, dst_ids)
                if self._profile_timers is not None:
                    self._profile_timers.add_chunk_call(len(dst_ids))

            return result
        finally:
            if t0 is not None and getattr(self, "_profile_timers", None):
                # Treat bulk time as chunk_header time since it is dominated by Mongo I/O.
                self._profile_timers.add_chunk_header(time.perf_counter() - t0)


def load_context(
    mongo_uri: str = "mongodb://localhost:27017",
    pypi_db: str = "pypi_dump",
    chunk_cache_cap: int = 200_000,
    header_cache_cap: int = 500_000,
    chunk_cache_size_threshold: int = 200,
    chunk_large_cache_cap: int = 20_000,
) -> ResolutionContext:
    """
    Load in-memory collections from MongoDB and create resolution context.
    Requires pymongo. Chunks and headers are loaded on demand and cached.
    """
    if not _HAS_PYMONGO:
        raise RuntimeError("pymongo is required for load_context()")
    client = MongoClient(
        mongo_uri,
        maxPoolSize=50,
        minPoolSize=10,
        maxIdleTimeMS=30000,
        serverSelectionTimeoutMS=5000,
    )
    db = client[pypi_db]

    node_ids_coll = db["global_graph_node_ids"]
    name_ids_coll = db["global_graph_name_ids"]
    rp_coll = db["global_graph_requires_python_with_timestamps"]
    adj_deps_coll = db["global_graph_adj_deps"]
    adj_headers_coll = db["global_graph_adj_headers"]
    chunks_coll = db["global_graph_adj_chunks"]

    # 1) Build name_id <-> name
    print("[load] Loading global_graph_name_ids ...")
    name_id_to_name: Dict[int, str] = {}
    for d in name_ids_coll.find({}, {"name": 1, "id": 1}):
        n = d.get("name")
        i = d.get("id")
        if n is not None and i is not None:
            name_id_to_name[int(i)] = str(n)
    print(f"[load] Loaded {len(name_id_to_name):,} name_id mappings")

    # 2) Find max node_id and build node_id -> name_id from global_graph_node_ids
    print("[load] Loading global_graph_node_ids ...")
    max_id = 0
    for d in node_ids_coll.find({}, {"id": 1, "name": 1}).batch_size(50000):
        nid = d.get("id")
        if nid is not None:
            nid = int(nid)
            if nid > max_id:
                max_id = nid

    name_to_id = {v: k for k, v in name_id_to_name.items()}
    node_name_id: List[Optional[int]] = [None] * (max_id + 1)
    count = 0
    for d in node_ids_coll.find({}, {"id": 1, "name": 1}).batch_size(50000):
        nid = d.get("id")
        name = d.get("name")
        if nid is not None and name is not None:
            nid = int(nid)
            name_id = name_to_id.get(str(name))
            if 0 <= nid <= max_id and name_id is not None:
                node_name_id[nid] = name_id
                count += 1
    print(f"[load] Loaded {count:,} node_id -> name_id mappings (max_id={max_id:,})")

    # 3) requires_python_with_timestamps -> node_py_mask, node_time
    print("[load] Loading global_graph_requires_python_with_timestamps ...")
    all_mask = 0
    for d in rp_coll.find({}, {"_id": 1, "py_mask": 1}).batch_size(100000):
        nid = int(d["_id"])
        if nid > max_id:
            max_id = nid
        pm = d.get("py_mask")
        if pm is not None:
            all_mask |= int(pm)
    if all_mask == 0:
        all_mask = (1 << 26) - 1

    # Extend arrays if needed
    while len(node_name_id) <= max_id:
        node_name_id.append(None)

    node_py_mask = [all_mask] * (max_id + 1)
    node_time = [None] * (max_id + 1)
    count = 0
    for d in rp_coll.find({}, {"_id": 1, "py_mask": 1, "first_upload_time": 1}).batch_size(100000):
        nid = int(d["_id"])
        if nid <= max_id:
            pm = d.get("py_mask")
            if pm is not None:
                node_py_mask[nid] = int(pm)
            node_time[nid] = _epoch_from_dt(d.get("first_upload_time"))
            count += 1
    print(f"[load] Loaded {count:,} node py_mask/time entries (array size={len(node_py_mask):,})")

    # 4) adj_deps: src_id -> list of dep_name_id (load into memory)
    print("[load] Loading global_graph_adj_deps ...")
    adj_deps: Dict[int, List[int]] = {}
    count = 0
    for d in adj_deps_coll.find({}, {"_id": 1, "deps": 1}).batch_size(50000):
        src_id = d.get("_id")
        deps = d.get("deps") or []
        if src_id is not None:
            adj_deps[int(src_id)] = [int(x) for x in deps]
            count += 1
    print(f"[load] Loaded {count:,} adj_deps entries into memory")

    # 5) adj_headers: NOT loaded into memory, will be queried on-demand with LRU cache
    print(f"[load] Skipping global_graph_adj_headers (will query on-demand with LRU cache cap={header_cache_cap:,})")

    chunk_lru = LRUCache(chunk_cache_cap)
    chunk_lru_large = LRUCache(chunk_large_cache_cap)
    header_lru = LRUCache(header_cache_cap)
    print(
        "[load] Initialized LRU caches: "
        f"chunk_cap={chunk_cache_cap:,}, "
        f"chunk_large_cap={chunk_large_cache_cap:,}, "
        f"header_cap={header_cache_cap:,}, "
        f"chunk_cache_size_threshold={chunk_cache_size_threshold}"
    )
    print("[load] Context loading complete")
    
    return ResolutionContext(
        node_py_mask=node_py_mask,
        node_time=node_time,
        node_name_id=node_name_id,
        name_id_to_name=name_id_to_name,
        adj_deps=adj_deps,
        chunk_lru=chunk_lru,
        header_lru=header_lru,
        chunk_lru_large=chunk_lru_large,
        chunk_cache_size_threshold=chunk_cache_size_threshold,
        chunks_coll=chunks_coll,
        adj_headers_coll=adj_headers_coll,
        client=client,
    )
