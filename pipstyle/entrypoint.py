"""
Entrypoint: initialize once (load DB context), then resolve(node_id, root_node_id, root_name_id, time).
Uses resolvelib's Resolver and Resolution; computes depth and optional dependency tree from Result.
"""

from __future__ import annotations

import time as _time_module
from collections import deque
from typing import Any, Callable, Collection, Dict, List, Optional, Set, Tuple

from pipstyle.loader import ResolutionContext, load_context
from pipstyle.profiling import ResolutionProfile
from pipstyle.provider import DBProvider
from pipstyle.structures import Candidate, Requirement
from pipstyle.resolvelib.reporters import BaseReporter
from pipstyle.resolvelib.resolvers import (
    ResolutionAborted,
    ResolutionImpossible,
    ResolutionTooDeep,
    Resolver,
)


def _compute_depth(
    result_mapping: Dict[int, Candidate],
    result_graph: Any,
    start_node_id: int,
    root_node_id: int,
) -> int:
    """
    BFS from start_node_id to root_node_id in the dependency graph.
    Graph vertices are name_ids (KT); we need to find path from start's name_id to root's name_id,
    then we can report hops. Actually depth is "min hops from node_id to root_node_id" in the
    *dependency* tree - i.e. edges are (parent, child) where parent depends on child. So we need
    to find path from start (as a vertex) to root (as a vertex). The graph in Result has vertices
    = name_id (identifier), and edges from parent to child (parent depends on child). So we need
    start_name_id and root_name_id. Then BFS from start_name_id to root_name_id in result_graph.
    Return number of edges (hops), or -1 if not reachable.
    """
    start_name_id = None
    root_name_id = None
    for name_id, cand in result_mapping.items():
        if cand.node_id == start_node_id:
            start_name_id = name_id
        if cand.node_id == root_node_id:
            root_name_id = name_id
    if start_name_id is None or root_name_id is None:
        return -1
    if start_name_id == root_name_id:
        return 0

    # result_graph: DirectedGraph with _forwards (parent -> set of children)
    # So we need to go from start_name_id to root_name_id following _forwards (dependency direction)
    # "depth" = min hops from node_id to root_node_id: that means we start at start and follow
    # "who depends on whom" - actually in the graph, edge A -> B means A depends on B. So from
    # start we follow outgoing edges (start's dependencies). To reach root we need a path
    # start -> ... -> root. So BFS from start_name_id using _forwards.
    seen = {start_name_id}
    q: deque[Tuple[int, int]] = deque([(start_name_id, 0)])
    forwards = result_graph._forwards
    while q:
        v, d = q.popleft()
        if v == root_name_id:
            return d
        for w in forwards.get(v, ()):
            if w not in seen:
                seen.add(w)
                q.append((w, d + 1))
    return -1


def _build_dependency_tree(
    result_mapping: Dict[int, Candidate],
    result_graph: Any,
) -> Dict[str, Any]:
    """Build a simple dependency tree structure: nodes and edges by node_id."""
    nodes = {c.node_id for c in result_mapping.values()}
    # Edges: (parent_node_id, child_node_id) for each dependency
    # result_graph has vertices = name_id, edges name_id -> name_id (parent depends on child)
    edges: List[Tuple[int, int]] = []
    name_id_to_node = {name_id: c.node_id for name_id, c in result_mapping.items()}
    for parent_name_id, children in result_graph._forwards.items():
        parent_node = name_id_to_node.get(parent_name_id)
        if parent_node is None:
            continue
        for child_name_id in children:
            child_node = name_id_to_node.get(child_name_id)
            if child_node is not None:
                edges.append((parent_node, child_node))
    return {"nodes": list(nodes), "edges": edges, "mapping": {k: v.node_id for k, v in result_mapping.items()}}


class CacheHitCounter:
    """Simple counter for tracking cache hits during resolution."""

    def __init__(self) -> None:
        self.count: int = 0

    def increment(self) -> None:
        self.count += 1


class ProfilingReporter(BaseReporter[Requirement, Candidate, int]):
    """Reporter that tracks resolution statistics and optional profile (criteria/mapping sizes)."""

    def __init__(
        self,
        profile: Optional[Any] = None,
        trace_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ) -> None:
        self.rounds: int = 0
        self.conflicts: int = 0
        self._profile = profile
        self._trace_callback = trace_callback

    def _emit_trace(self, event: str, payload: Dict[str, Any]) -> None:
        cb = self._trace_callback
        if cb is None:
            return
        try:
            cb(event, payload)
        except Exception:
            return

    def starting_round(self, index: int) -> None:
        """Track number of rounds."""
        self.rounds = index + 1  # index is 0-based, rounds is 1-based
        self._emit_trace("starting_round", {"index": int(index), "round": int(self.rounds)})

    def ending_round(self, index: int, state: Any) -> None:
        """Track criteria/mapping sizes when profiling."""
        if self._profile is not None:
            n_criteria = len(getattr(state, "criteria", {}))
            n_mapping = len(getattr(state, "mapping", {}))
            self._profile.record_criteria_mapping(n_criteria, n_mapping)

    def ending(self, state: Any) -> None:
        """Record final criteria/mapping when resolution succeeds."""
        if self._profile is not None:
            n_criteria = len(getattr(state, "criteria", {}))
            n_mapping = len(getattr(state, "mapping", {}))
            self._profile.record_criteria_mapping(n_criteria, n_mapping)

    def resolving_conflicts(
        self, causes: Collection[Any]
    ) -> None:
        """Track number of conflict resolution attempts."""
        self.conflicts += 1
        self._emit_trace("resolving_conflicts", {"count": int(self.conflicts)})


class ResolutionRunner:
    """
    Holds loaded ResolutionContext. Call resolve() with (node_id, root_node_id, root_name_id, time)
    to run resolution and get (resolved, depth, dependency_tree).
    """

    def __init__(self, ctx: ResolutionContext, subgraph_nodes: Optional[Set[int]] = None, disable_cache: bool = False):
        self._ctx = ctx
        # Negative failure cache: node_id -> most lenient time at which resolution failed
        # Set to None if disabled to avoid any cache operations
        self._failure_cache: Optional[Dict[int, int]] = {} if not disable_cache else None
        # Scope of nodes we are allowed to cache (typically the subgraph nodes)
        self._subgraph_nodes: Optional[Set[int]] = subgraph_nodes

    def _check_failure_cache(
        self, node_id: int, time: int, cache_hit_counter: Optional[CacheHitCounter] = None
    ) -> Optional[bool]:
        """
        Check if node_id is known to fail at the given time.

        Returns:
            True  -> node_id is guaranteed to fail (cached_failure_time >= query time)
            None  -> no usable cached information
        """
        if self._failure_cache is None:
            return None
        cached_failure_time = self._failure_cache.get(node_id)
        if cached_failure_time is None:
            return None
        # If it failed at cached_failure_time with more lenient constraints,
        # it will also fail at any time <= cached_failure_time.
        if time <= cached_failure_time:
            if cache_hit_counter is not None:
                cache_hit_counter.increment()
            return True
        # time > cached_failure_time: cannot safely reuse
        return None

    def _update_failure_cache(self, node_id: int, time: int) -> None:
        """
        Update failure cache when node_id fails at the given time.

        Only updates if:
          1. Cache is enabled (_failure_cache is not None)
          2. node_id is in subgraph (if _subgraph_nodes is set)
          3. time > current cached failure time (if exists), or node_id not in cache
        """
        if self._failure_cache is None:
            return
        if self._subgraph_nodes is not None and node_id not in self._subgraph_nodes:
            # Do not cache intermediate nodes outside our subgraph
            return

        current_cached_time = self._failure_cache.get(node_id)
        if current_cached_time is None or time > current_cached_time:
            # New failure time is more lenient (covers more cases) or first failure
            self._failure_cache[node_id] = time

    def resolve(
        self,
        node_id: int,
        root_node_id: int,
        root_name_id: int,
        time: Optional[int] = None,
        debug: bool = False,
        max_rounds: int = 200_000,
        preference_strategy: str = "original",
        profile: bool = False,
        intersection_strategy: str = "set",
        edge_struct_cache_cap: int = 20_000,
        cache_intersections: bool = False,
        identifier_struct_cache_cap: int = 20_000,
        max_rss_delta: Optional[int] = None,
        memory_grace_seconds: float = 120.0,
        memory_poll_interval_seconds: float = 3.0,
        forced_pins: Optional[Dict[int, int]] = None,
        capture_reuse_snapshot: bool = False,
        trace_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ) -> Tuple[bool, int, Optional[Dict[str, Any]], Dict[str, Any]]:
        """
        Run dependency resolution for node_id with root_node_id pinned.

        :param node_id: The (package, version) to resolve.
        :param root_node_id: The root (package, version) to pin.
        :param root_name_id: Name id of the root package; only root_node_id is allowed for that name.
        :param time: Cutoff time (epoch). If None, uses max(node_time[node_id], node_time[root_node_id]).
        :param debug: If True and resolved, return dependency_tree in the third element.
        :param max_rounds: Max resolution rounds (resolvelib). Default: 200000 (matches pip's limit).
        :param preference_strategy: Strategy for name_id selection in get_preference().
        :param profile: If True, record pipeline-stage timers and include them in stats["profile_timers"].
        :param identifier_struct_cache_cap: Cap for per-identifier structural intersection cache.
        :param max_rss_delta: If set (bytes), abort resolution when process RSS increases by more than this (raises ResolutionAborted). Enables "too_large" failure_reason.
        :param memory_grace_seconds: When max_rss_delta is set, do not check memory for this many seconds after resolution start. Default 120.
        :param memory_poll_interval_seconds: When max_rss_delta is set, sample RSS at most this often (seconds) after the grace period. Default 3.
        :param forced_pins: Optional name_id -> node_id pins (e.g. S_common from a prior root); root_name_id is never forced here.
        :param capture_reuse_snapshot: If True and resolution succeeds, stats include reuse_snapshot (mapping + graph forwards for S_common).
        :return: (resolved, depth, dependency_tree or None, stats_dict).
                 stats_dict contains: failure_reason, rounds, conflicts, cache_hits[, profile_timers]
        """
        cache_hit_counter = CacheHitCounter()
        stats: Dict[str, Any] = {
            "failure_reason": None,
            "rounds": 0,
            "conflicts": 0,
            "cache_hits": 0,
            "root_name_id_seen": False,
        }
        if trace_callback is not None:
            try:
                trace_callback(
                    "resolve_start",
                    {
                        "node_id": int(node_id),
                        "root_node_id": int(root_node_id),
                        "root_name_id": int(root_name_id),
                        "time": int(time) if time is not None else None,
                    },
                )
            except Exception:
                pass

        ctx = self._ctx
        if time is None:
            tn = ctx.node_time[node_id] if node_id < len(ctx.node_time) else None
            tr = ctx.node_time[root_node_id] if root_node_id < len(ctx.node_time) else None
            if tn is None or tr is None:
                stats["failure_reason"] = "no_timestamp"
                stats["root_name_id_seen"] = False
                return False, -1, None, stats
            time = max(tn, tr)

        # Early termination: check negative failure cache before starting resolution
        cache_result = self._check_failure_cache(node_id, time, cache_hit_counter)
        if cache_result is True:
            stats["failure_reason"] = "cache_hit"
            stats["cache_hits"] = cache_hit_counter.count
            stats["root_name_id_seen"] = False
            return False, -1, None, stats

        start_name_id = ctx.node_name_id[node_id] if node_id < len(ctx.node_name_id) else None
        if start_name_id is None:
            stats["failure_reason"] = "no_name_id"
            stats["cache_hits"] = cache_hit_counter.count
            stats["root_name_id_seen"] = False
            return False, -1, None, stats

        profile: Optional[ResolutionProfile] = ResolutionProfile() if profile else None
        _rss_bytes: Optional[int] = None
        if max_rss_delta is not None:
            try:
                import psutil
                _rss_bytes = psutil.Process().memory_info().rss
            except Exception:
                pass
        if profile is not None:
            ctx.set_profile_timers(profile)
            # Record memory and cache sizes before resolution
            if _rss_bytes is None:
                try:
                    import psutil
                    _rss_bytes = psutil.Process().memory_info().rss
                except Exception:
                    pass
            _chunk_len = len(ctx.chunk_lru) if ctx.chunk_lru is not None else None
            _header_len = len(ctx.header_lru) if ctx.header_lru is not None else None
            profile.set_memory_before(rss_bytes=_rss_bytes, chunk_cache_len=_chunk_len, header_cache_len=_header_len)

        def _check_abort() -> None:
            if max_rss_delta is None or _rss_bytes is None:
                return
            start = _resolution_start_time
            if start is None:
                return
            now = _time_module.time()
            if now - start < memory_grace_seconds:
                return
            if now - _last_memory_check_time[0] < memory_poll_interval_seconds:
                return
            _last_memory_check_time[0] = now
            try:
                import psutil
                current = psutil.Process().memory_info().rss
                if current - _rss_bytes > max_rss_delta:
                    raise ResolutionAborted()
            except ResolutionAborted:
                raise
            except Exception:
                pass

        _resolution_start_time: Optional[float] = None
        _last_memory_check_time: List[float] = [0.0]

        timers: Optional[ResolutionProfile] = profile

        provider = DBProvider(
            ctx=ctx,
            start_node_id=node_id,
            root_node_id=root_node_id,
            root_name_id=root_name_id,
            t=time,
            failure_cache=self._failure_cache,  # Will be None if cache is disabled
            cache_hit_counter=cache_hit_counter,
            preference_strategy=preference_strategy,
            timers=profile,
            intersection_strategy=intersection_strategy,
            edge_struct_cache_cap=edge_struct_cache_cap,
            cache_intersections=cache_intersections,
            identifier_struct_cache_cap=identifier_struct_cache_cap,
            forced_pins=forced_pins,
            trace_callback=trace_callback,
        )
        reporter = ProfilingReporter(profile=profile, trace_callback=trace_callback)
        resolver = Resolver(provider, reporter, timers=profile)
        root_requirement = Requirement(name_id=start_name_id, parent=None)

        try:
            try:
                _resolution_start_time = _time_module.time()
                check_abort_cb = _check_abort if max_rss_delta is not None else None
                result = resolver.resolve(
                    requirements=[root_requirement],
                    max_rounds=max_rounds,
                    check_abort=check_abort_cb,
                )
                stats["rounds"] = reporter.rounds
                stats["conflicts"] = reporter.conflicts
                stats["cache_hits"] = cache_hit_counter.count
                stats["failure_reason"] = "success"
                if trace_callback is not None:
                    trace_callback("resolve_success", {"rounds": int(reporter.rounds), "conflicts": int(reporter.conflicts)})
            except ResolutionImpossible:
                stats["rounds"] = reporter.rounds
                stats["conflicts"] = reporter.conflicts
                stats["cache_hits"] = cache_hit_counter.count
                stats["failure_reason"] = "impossible"
                stats["root_name_id_seen"] = provider._root_name_id_seen
                # Resolution failed – update negative cache and report failure
                self._update_failure_cache(node_id, time)
                if timers is not None:
                    stats["profile_timers"] = timers
                if trace_callback is not None:
                    trace_callback("resolve_failure", {"failure_reason": "impossible"})
                return False, -1, None, stats
            except ResolutionTooDeep:
                stats["rounds"] = reporter.rounds
                stats["conflicts"] = reporter.conflicts
                stats["cache_hits"] = cache_hit_counter.count
                stats["failure_reason"] = "too_deep"
                stats["root_name_id_seen"] = provider._root_name_id_seen
                # Resolution failed – update negative cache and report failure
                self._update_failure_cache(node_id, time)
                if timers is not None:
                    stats["profile_timers"] = timers
                if trace_callback is not None:
                    trace_callback("resolve_failure", {"failure_reason": "too_deep"})
                return False, -1, None, stats
            except ResolutionAborted:
                stats["rounds"] = reporter.rounds
                stats["conflicts"] = reporter.conflicts
                stats["cache_hits"] = cache_hit_counter.count
                stats["failure_reason"] = "too_large"
                stats["root_name_id_seen"] = provider._root_name_id_seen
                if timers is not None:
                    # Sample memory and cache sizes at abort time so profile reflects the actual delta.
                    try:
                        import psutil
                        rss_after = psutil.Process().memory_info().rss
                    except Exception:
                        rss_after = None
                    chunk_len = len(ctx.chunk_lru) if ctx.chunk_lru is not None else None
                    header_len = len(ctx.header_lru) if ctx.header_lru is not None else None
                    timers.set_memory_after(rss_bytes=rss_after, chunk_cache_len=chunk_len, header_cache_len=header_len)
                    stats["profile_timers"] = timers
                if trace_callback is not None:
                    trace_callback("resolve_failure", {"failure_reason": "too_large"})
                return False, -1, None, stats

            mapping = result.mapping
            graph = result.graph
            pinned_root = mapping.get(root_name_id)
            if pinned_root is None or pinned_root.node_id != root_node_id:
                # Root is not pinned in the final mapping, so it is not reachable from start.
                depth = -1
            else:
                depth = _compute_depth(mapping, graph, node_id, root_node_id)
            tree = _build_dependency_tree(mapping, graph) if debug else None
            stats["cache_hits"] = cache_hit_counter.count
            stats["root_name_id_seen"] = provider._root_name_id_seen
            if capture_reuse_snapshot:
                stats["reuse_snapshot"] = {
                    "mapping_name_to_node": {k: v.node_id for k, v in mapping.items()},
                    "forwards_name": {k: list(v) for k, v in graph._forwards.items()},
                }
            if timers is not None:
                stats["profile_timers"] = timers
            if trace_callback is not None:
                trace_callback(
                    "resolve_end",
                    {
                        "resolved": True,
                        "depth": int(depth),
                        "failure_reason": str(stats.get("failure_reason", "")),
                        "root_name_id_seen": bool(stats.get("root_name_id_seen", False)),
                    },
                )
            return True, depth, tree, stats
        finally:
            if timers is not None and stats.get("failure_reason") != "too_large":
                ctx.set_profile_timers(None)
                # Record memory and cache sizes after resolution
                try:
                    import psutil
                    rss_after = psutil.Process().memory_info().rss
                except Exception:
                    rss_after = None
                chunk_len = len(ctx.chunk_lru) if ctx.chunk_lru is not None else None
                header_len = len(ctx.header_lru) if ctx.header_lru is not None else None
                timers.set_memory_after(rss_bytes=rss_after, chunk_cache_len=chunk_len, header_cache_len=header_len)


def resolve_one(
    ctx: ResolutionContext,
    node_id: int,
    root_node_id: int,
    root_name_id: int,
    time: Optional[int] = None,
    debug: bool = False,
    subgraph_nodes: Optional[Set[int]] = None,
) -> Tuple[bool, int, Optional[Dict[str, Any]], Dict[str, Any]]:
    """
    One-shot resolve using an existing context.
    """
    runner = ResolutionRunner(ctx, subgraph_nodes=subgraph_nodes)
    return runner.resolve(node_id, root_node_id, root_name_id, time=time, debug=debug)
