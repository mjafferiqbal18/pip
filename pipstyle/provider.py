"""
DB-backed provider implementing resolvelib's AbstractProvider.
All candidate discovery, root pinning, time and Python filtering happen here.
"""

from __future__ import annotations

import bisect
import time
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union

from pipstyle.chunks import edge_exists_upto_t, iter_candidates_newest_first
from pipstyle.loader import ResolutionContext
from pipstyle.structures import Candidate, Requirement

# Import from our copied resolvelib (same package layout)
from pipstyle.resolvelib.providers import AbstractProvider
from pipstyle.resolvelib.structs import RequirementInformation


# Strategy constants for get_preference()
PREFERENCE_STRATEGY_ORIGINAL = "original"  # Return identifier only (vanilla)
PREFERENCE_STRATEGY_CANDIDATE_COUNT = "candidate_count"  # Prioritize by fewer candidates
PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT = "hops_candidate_count"  # Prioritize by hops, then candidate count

# Intersection strategies for multi-parent requirements
INTERSECTION_STRATEGY_SET = "set"
INTERSECTION_STRATEGY_LIST = "list"
# Variant: like SET but pre-filters the smallest structural set by incompatibilities
# and Python mask before intersecting, to shrink it early.
INTERSECTION_STRATEGY_SET_EARLY = "set_early"


def _in_sorted_list(lst: List[int], x: int) -> bool:
    """O(log n) membership in a list sorted in ascending order."""
    i = bisect.bisect_left(lst, x)
    return i < len(lst) and lst[i] == x


class DBProvider(AbstractProvider[Requirement, Candidate, int]):
    """
    Provider that uses ResolutionContext (in-memory + LRU chunks) for candidate
    discovery. Identifier KT = name_id (int). Root pinning and time/Python
    filtering are applied in find_matches.
    """

    def __init__(
        self,
        ctx: ResolutionContext,
        start_node_id: int,
        root_node_id: int,
        root_name_id: int,
        t: int,
        failure_cache: Optional[Dict[int, int]] = None,
        cache_hit_counter: Optional[Any] = None,
        preference_strategy: str = PREFERENCE_STRATEGY_ORIGINAL,
        timers: Optional[Any] = None,
        intersection_strategy: str = INTERSECTION_STRATEGY_SET,
        edge_struct_cache_cap: int = 20_000,
        cache_intersections: bool = False,
        identifier_struct_cache_cap: int = 20_000,
        forced_pins: Optional[Dict[int, int]] = None,
        trace_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ):
        self._ctx = ctx
        self._start_node_id = start_node_id
        self._root_node_id = root_node_id
        self._root_name_id = root_name_id
        self._t = t
        # Negative failure cache shared with ResolutionRunner (node_id -> failed_time)
        self._failure_cache: Optional[Dict[int, int]] = failure_cache
        # Cache hit counter for tracking negative cache hits during resolution
        self._cache_hit_counter: Optional[Any] = cache_hit_counter
        self._state_mapping: Optional[Dict[int, Candidate]] = None  # set via set_state
        # Cache for candidate counts (name_id -> count) for preference ordering
        self._candidate_count_cache: Dict[int, int] = {}
        # Depth map: name_id -> min_hops from root (for hops-based prioritization)
        self._depth_map: Dict[int, int] = {}
        # Root package is at depth 0 (only needed for hops-based strategies)
        if preference_strategy == PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT:
            self._depth_map[root_name_id] = 0
        # Preference strategy for get_preference()
        self._preference_strategy = preference_strategy
        # Optional pipeline-stage timers for profiling
        self._timers = timers
        # Intersection strategy for multi-parent requirements
        self._intersection_strategy = intersection_strategy
        # Per-edge structural cache: (src_id, dep_name_id) -> Set[int] or List[int] (sorted by node_id in list strategy)
        self._edge_struct_cache: Dict[Tuple[int, int], Union[Set[int], List[int]]] = {}
        self._edge_struct_cache_cap: int = max(0, int(edge_struct_cache_cap))
        # Optional per-identifier structural intersection cache:
        # (identifier, frozenset(parent_node_ids)) -> structural Allowed_struct
        self._cache_intersections: bool = cache_intersections
        self._identifier_struct_cache: Dict[Tuple[int, frozenset[int]], Union[Set[int], List[int]]] = {}
        self._identifier_struct_cache_cap: int = max(0, int(identifier_struct_cache_cap))
        # Optional: force exact node_id for given name_ids (cross-root reuse / S_common).
        self._forced_pins: Dict[int, int] = dict(forced_pins) if forced_pins else {}
        # Set True when find_matches is invoked for root_name_id with at least one requirement.
        self._root_name_id_seen: bool = False
        self._trace_callback = trace_callback

    def _emit_trace(self, event: str, payload: Dict[str, Any]) -> None:
        cb = self._trace_callback
        if cb is None:
            return
        try:
            cb(event, payload)
        except Exception:
            # Tracing must never affect resolution behavior.
            return

    def set_state(self, state: Any) -> None:
        """Optional hook: store current resolution state for Python mask filtering."""
        self._state_mapping = getattr(state, "mapping", None)

    def identify(self, requirement_or_candidate: Requirement | Candidate) -> int:
        if isinstance(requirement_or_candidate, Requirement):
            return requirement_or_candidate.name_id
        return requirement_or_candidate.name_id

    def _allowed_py_mask(self) -> int:
        """Intersection of py_mask over currently pinned candidates. 0 means no constraint."""
        if not self._state_mapping:
            return (1 << 26) - 1  # all bits
        mask = (1 << 26) - 1
        node_py_mask = self._ctx.node_py_mask
        for cand in self._state_mapping.values():
            if cand.node_id < len(node_py_mask):
                mask &= node_py_mask[cand.node_id]
            if mask == 0:
                break
        return mask

    def _get_edge_struct_set(self, src_id: int, name_id: int) -> Union[Set[int], List[int]]:
        """
        Return structural candidates for (src_id, name_id) up to time t.
        Set strategy: returns Set[int]. List strategy: returns List[int] sorted by node_id (for bisect).
        Uses / populates the per-edge cache.
        """
        key = (src_id, name_id)
        cached = self._edge_struct_cache.get(key)
        if cached is not None:
            return cached

        if self._intersection_strategy == INTERSECTION_STRATEGY_LIST:
            # List strategy: store sorted by node_id for O(log n) membership via bisect.
            lst: List[int] = sorted(
                iter_candidates_newest_first(
                    self._ctx,
                    src_id,
                    name_id,
                    self._t,
                    self._root_name_id,
                    self._root_node_id,
                )
            )
            if self._edge_struct_cache_cap > 0 and len(self._edge_struct_cache) < self._edge_struct_cache_cap:
                self._edge_struct_cache[key] = lst
            return lst
        else:
            # Set strategy: unordered set.
            s: Set[int] = set(
                iter_candidates_newest_first(
                    self._ctx,
                    src_id,
                    name_id,
                    self._t,
                    self._root_name_id,
                    self._root_node_id,
                )
            )
            if self._edge_struct_cache_cap > 0 and len(self._edge_struct_cache) < self._edge_struct_cache_cap:
                self._edge_struct_cache[key] = s
            return s

    def _intersect_sets_smallest_first(self, parent_node_ids: List[int], name_id: int) -> Set[int]:
        """
        Intersect structural sets S_edge(src_id, name_id) across parents, starting from the smallest set.
        """
        if not parent_node_ids:
            return set()

        # Build (src_id, size_estimate) pairs; use actual set sizes as estimates.
        sets: List[Tuple[int, Set[int]]] = []
        for src_id in parent_node_ids:
            s = self._get_edge_struct_set(src_id, name_id)
            sets.append((src_id, s))
        # Sort by actual size ascending.
        sets.sort(key=lambda pair: len(pair[1]))

        allowed: Optional[Set[int]] = None
        for _src_id, s in sets:
            if allowed is None:
                allowed = set(s)
            else:
                allowed &= s
            if not allowed:
                break
        return allowed or set()

    def _intersect_lists_k_way(self, parent_node_ids: List[int], name_id: int) -> List[int]:
        """
        K-way intersection over per-parent lists (sorted by node_id).
        Uses smallest list as base; for each nid in base, checks membership in others via bisect.
        Returns sorted list (by node_id).
        """
        if not parent_node_ids:
            return []
        if len(parent_node_ids) == 1:
            struct = self._get_edge_struct_set(parent_node_ids[0], name_id)
            return list(struct) if isinstance(struct, set) else struct

        lists: List[List[int]] = []
        for src_id in parent_node_ids:
            struct = self._get_edge_struct_set(src_id, name_id)
            lst = list(struct) if isinstance(struct, set) else struct
            lists.append(lst)
        lists.sort(key=len)

        base = lists[0]
        others = lists[1:]
        result: List[int] = []
        for nid in base:
            if all(_in_sorted_list(other, nid) for other in others):
                result.append(nid)
        return result

    def _get_identifier_struct_allowed(
        self,
        identifier: int,
        parent_node_ids: List[int],
    ) -> Optional[Union[Set[int], List[int]]]:
        """
        Retrieve structural Allowed_struct for (identifier, parents_set) from cache,
        or compute and store it if caching is enabled and cap allows.
        Returns None when caching is disabled.
        Set strategy: returns Set[int]. List strategy: returns List[int] (sorted by node_id).
        """
        if (
            not self._cache_intersections
            or self._identifier_struct_cache_cap <= 0
            or self._intersection_strategy == INTERSECTION_STRATEGY_SET_EARLY
        ):
            return None
        parents_set = frozenset(parent_node_ids)
        key = (identifier, parents_set)
        cached = self._identifier_struct_cache.get(key)
        if cached is not None:
            return cached

        if len(parent_node_ids) == 1:
            src_id = parent_node_ids[0]
            struct = self._get_edge_struct_set(src_id, identifier)
            if self._intersection_strategy == INTERSECTION_STRATEGY_LIST:
                allowed_struct = struct if isinstance(struct, list) else sorted(struct)
            else:
                allowed_struct = set(struct)
        else:
            if self._intersection_strategy == INTERSECTION_STRATEGY_LIST:
                allowed_struct = self._intersect_lists_k_way(parent_node_ids, identifier)
            else:
                allowed_struct = self._intersect_sets_smallest_first(parent_node_ids, identifier)

        if self._identifier_struct_cache_cap > 0 and len(self._identifier_struct_cache) < self._identifier_struct_cache_cap:
            self._identifier_struct_cache[key] = allowed_struct
        return allowed_struct

    def find_matches(
        self,
        identifier: int,
        requirements: Mapping[int, Iterator[Requirement]],
        incompatibilities: Mapping[int, Iterator[Candidate]],
    ):
        t0 = time.perf_counter() if self._timers else None
        def gen():
            try:
                yield from self._find_matches_impl(identifier, requirements, incompatibilities)
            finally:
                if t0 is not None and self._timers:
                    self._timers.add_find_matches(time.perf_counter() - t0)
        return gen()

    def _find_matches_impl(
        self,
        identifier: int,
        requirements: Mapping[int, Iterator[Requirement]],
        incompatibilities: Mapping[int, Iterator[Candidate]],
    ):
        name_id = identifier
        req_iter = requirements.get(name_id)
        if req_iter is None:
            return iter([])

        reqs = list(req_iter)
        if name_id == self._root_name_id and reqs:
            self._root_name_id_seen = True
        self._emit_trace(
            "requirement_queried",
            {
                "identifier": int(identifier),
                "name_id": int(name_id),
                "parent_node_ids": [
                    int(r.parent.node_id) for r in reqs if r.parent is not None
                ],
                "requirement_count": len(reqs),
            },
        )
        incompat_set: Set[int] = set()
        inc_iter = incompatibilities.get(name_id)
        if inc_iter is not None:
            for c in inc_iter:
                incompat_set.add(c.node_id)

        # Root requirement (parent is None) -> only start_node_id is allowed
        has_root_requirement = any(r.parent is None for r in reqs)
        applied_py_early = False
        if has_root_requirement:
            allowed = {self._start_node_id}
        elif name_id == self._root_name_id:
            # Root pinning: only root_node_id
            if self._root_node_id < len(self._ctx.node_time):
                tm = self._ctx.node_time[self._root_node_id]
                if tm is not None and tm <= self._t:
                    allowed = {self._root_node_id}
                else:
                    allowed = set()
            else:
                allowed = set()
        else:
            # Collect parent node_ids and intersect candidate sets
            parent_node_ids: List[int] = []
            for r in reqs:
                if r.parent is not None:
                    parent_node_ids.append(r.parent.node_id)
            if not parent_node_ids:
                allowed = set()
            else:
                # Try per-identifier structural intersection cache first (when enabled).
                allowed_struct: Optional[Union[Set[int], List[int]]] = self._get_identifier_struct_allowed(name_id, parent_node_ids)
                if allowed_struct is not None:
                    if self._intersection_strategy == INTERSECTION_STRATEGY_LIST and isinstance(allowed_struct, list):
                        allowed = list(allowed_struct)
                    else:
                        allowed = set(allowed_struct)
                else:
                    # No cached intersection; compute from per-edge structural data.
                    if len(parent_node_ids) == 1:
                        src_id = parent_node_ids[0]
                        struct = self._get_edge_struct_set(src_id, name_id)
                        if self._intersection_strategy == INTERSECTION_STRATEGY_LIST and isinstance(struct, list):
                            allowed = list(struct)
                        else:
                            allowed = set(struct)
                    else:
                        if self._intersection_strategy == INTERSECTION_STRATEGY_LIST:
                            allowed = self._intersect_lists_k_way(parent_node_ids, name_id)
                        elif self._intersection_strategy == INTERSECTION_STRATEGY_SET_EARLY:
                            # Early-shrinking set intersection:
                            #  - choose the smallest structural set,
                            #  - pre-filter it by incompatibilities and py_mask,
                            #  - then intersect with the remaining sets.
                            sets: List[Tuple[int, Set[int]]] = []
                            for src_id in parent_node_ids:
                                s = self._get_edge_struct_set(src_id, name_id)
                                sets.append((src_id, s if isinstance(s, set) else set(s)))
                            sets.sort(key=lambda pair: len(pair[1]))

                            node_py_mask = self._ctx.node_py_mask
                            allowed_py = self._allowed_py_mask()
                            node_time = self._ctx.node_time

                            # Start from smallest set, pre-filter by incompat (in one C-level op)
                            # and then by py_mask/time in Python.
                            _src_min, s_min = sets[0]
                            # C-optimized difference to drop incompatible nodes from the smallest set.
                            s_min_filtered = s_min - incompat_set if incompat_set else s_min

                            early_allowed: Set[int] = set()
                            for nid in s_min_filtered:
                                # if nid >= len(node_time) or node_time[nid] is None or node_time[nid] > self._t:
                                #     continue
                                if nid < len(node_py_mask) and (node_py_mask[nid] & allowed_py) == 0:
                                    continue
                                early_allowed.add(nid)

                            applied_py_early = True

                            # Intersect with remaining sets.
                            for _src_id, s in sets[1:]:
                                if not early_allowed:
                                    break
                                early_allowed &= s

                            allowed = early_allowed
                        else:
                            allowed = self._intersect_sets_smallest_first(parent_node_ids, name_id)

        # Apply incompatibility filter for non-early strategies;
        # for SET_EARLY we already applied it when building early_allowed.
        if self._intersection_strategy != INTERSECTION_STRATEGY_SET_EARLY:
            if isinstance(allowed, set):
                allowed -= incompat_set
            else:
                allowed = [nid for nid in allowed if nid not in incompat_set]

        allowed = self._apply_forced_pin(name_id, has_root_requirement, allowed)

        allowed_py = self._allowed_py_mask()
        node_py_mask = self._ctx.node_py_mask
        node_time = self._ctx.node_time
        node_name_id = self._ctx.node_name_id

        # Filter by Python mask and build list; sort by time descending (newest first)
        valid: List[int] = []
        for nid in allowed:
            # For SET_EARLY with multi-parent intersection, py_mask was already
            # applied when building early_allowed; we can skip re-checking here.
            if not (self._intersection_strategy == INTERSECTION_STRATEGY_SET_EARLY and applied_py_early):
                if nid < len(node_py_mask) and (node_py_mask[nid] & allowed_py) == 0:
                    continue

            # Early termination: skip candidates that are guaranteed to fail
            if self._failure_cache is not None:
                cached_failure_time = self._failure_cache.get(nid)
                if cached_failure_time is not None and self._t <= cached_failure_time:
                    # This candidate failed at a more lenient or equal time; it will fail now.
                    if self._cache_hit_counter is not None:
                        self._cache_hit_counter.increment()
                    continue

            valid.append(nid)

        valid.sort(key=lambda n: node_time[n] if n < len(node_time) and node_time[n] is not None else 0, reverse=True)
        self._emit_trace(
            "candidates_computed",
            {
                "identifier": int(identifier),
                "name_id": int(name_id),
                "candidate_count": len(valid),
                "candidate_node_ids": [int(nid) for nid in valid],
            },
        )
        
        if self._timers is not None:
            self._timers.record_find_matches_call(len(allowed), len(valid))
        
        # Cache candidate count for get_preference() to prioritize by fewer versions first
        # self._candidate_count_cache[name_id] = len(valid)
        
        for nid in valid:
            name_id_val = node_name_id[nid] if nid < len(node_name_id) else name_id
            yield Candidate(node_id=nid, name_id=name_id_val)

    def is_satisfied_by(self, requirement: Requirement, candidate: Candidate) -> bool:
        if candidate.name_id != requirement.name_id:
            return False
        if requirement.parent is None:
            return candidate.node_id == self._start_node_id
        src_id = requirement.parent.node_id
        if self._root_name_id == requirement.name_id:
            return candidate.node_id == self._root_node_id

        # Early termination: if candidate is known to fail at this time, reject immediately.
        if self._failure_cache is not None:
            cached_failure_time = self._failure_cache.get(candidate.node_id)
            if cached_failure_time is not None and self._t <= cached_failure_time:
                if self._cache_hit_counter is not None:
                    self._cache_hit_counter.increment()
                return False

        # Prefer structural per-edge cache for membership checks.
        if self._edge_struct_cache_cap > 0:
            struct = self._get_edge_struct_set(src_id, requirement.name_id)
            if isinstance(struct, set):
                return candidate.node_id in struct
            return _in_sorted_list(struct, candidate.node_id)

        return edge_exists_upto_t(self._ctx, src_id, requirement.name_id, candidate.node_id, self._t)

    def _apply_forced_pin(
        self,
        name_id: int,
        has_root_requirement: bool,
        allowed: Union[Set[int], List[int]],
    ) -> Union[Set[int], List[int]]:
        """Intersect allowed candidates with forced_pins[name_id] when applicable."""
        if has_root_requirement or name_id == self._root_name_id:
            return allowed
        if not self._forced_pins or name_id not in self._forced_pins:
            return allowed
        forced_nid = self._forced_pins[name_id]
        if isinstance(allowed, set):
            return {forced_nid} if forced_nid in allowed else set()
        return [forced_nid] if _in_sorted_list(allowed, forced_nid) else []

    def get_dependencies(self, candidate: Candidate) -> List[Requirement]:
        dep_name_ids = self._ctx.get_dep_name_ids(candidate.node_id)
        self._emit_trace(
            "deps_introduced",
            {
                "candidate_node_id": int(candidate.node_id),
                "candidate_name_id": int(candidate.name_id),
                "dep_name_ids": [int(dep_name_id) for dep_name_id in dep_name_ids],
            },
        )
        return [Requirement(name_id=dep_name_id, parent=candidate) for dep_name_id in dep_name_ids]

    def get_preference(
        self,
        identifier: int,
        resolutions: Mapping[int, Candidate],
        candidates: Mapping[int, Iterator[Candidate]],
        information: Mapping[int, Iterator[RequirementInformation[Requirement, Candidate]]],
        backtrack_causes: Sequence[RequirementInformation[Requirement, Candidate]],
    ):
        """
        Prefer name_ids based on selected strategy:
        
        1. ORIGINAL: Return identifier only (vanilla behavior)
        2. CANDIDATE_COUNT: Prioritize by fewer available candidates (most constrained first)
        3. HOPS_CANDIDATE_COUNT: Prioritize by hops from root, then candidate count
        
        Returns a sortable value where lower = higher preference.
        """
        t0 = time.perf_counter() if self._timers else None
        try:
            return self._get_preference_impl(
                identifier, resolutions, candidates, information, backtrack_causes
            )
        finally:
            if t0 is not None and self._timers:
                self._timers.add_get_preference(time.perf_counter() - t0)

    def _get_preference_impl(
        self,
        identifier: int,
        resolutions: Mapping[int, Candidate],
        candidates: Mapping[int, Iterator[Candidate]],
        information: Mapping[int, Iterator[RequirementInformation[Requirement, Candidate]]],
        backtrack_causes: Sequence[RequirementInformation[Requirement, Candidate]],
    ):
        if self._preference_strategy == PREFERENCE_STRATEGY_ORIGINAL:
            return identifier
        
        # Get candidate count (needed for both optimized strategies)
        cand_iter = candidates.get(identifier)
        if cand_iter is None:
            candidate_count = float('inf')
        elif hasattr(cand_iter, '_sequence'):
            # Already materialized in build_iter_view(), get length directly
            candidate_count = len(cand_iter._sequence)
        elif hasattr(cand_iter, '__len__'):
            # Has length method (e.g., list, tuple)
            candidate_count = len(cand_iter)
        else:
            # Fallback: use cached count if available, otherwise infinity
            # This handles _FactoryIterableView case where we can't get length
            candidate_count = self._candidate_count_cache.get(identifier, float('inf'))
        
        # Strategy 2: Candidate count only
        if self._preference_strategy == PREFERENCE_STRATEGY_CANDIDATE_COUNT:
            return (candidate_count, identifier)
        
        # Strategy 3: Hops + candidate count
        if self._preference_strategy == PREFERENCE_STRATEGY_HOPS_CANDIDATE_COUNT:
            # Compute minimum hops from requirement information
            req_info_iter = information.get(identifier, [])
            min_hops = float('inf')
            
            for req_info in req_info_iter:
                if req_info.requirement.parent is None:
                    # Root requirement: depth 0
                    min_hops = 0
                    break
                else:
                    # Get parent's depth from map
                    parent_name_id = req_info.requirement.parent.name_id
                    parent_depth = self._depth_map.get(parent_name_id, float('inf'))
                    if parent_depth != float('inf'):
                        # Compute depth as parent_depth + 1
                        min_hops = min(min_hops, parent_depth + 1)
            
            # Update depth map if we computed a valid depth
            if min_hops != float('inf'):
                current_depth = self._depth_map.get(identifier, float('inf'))
                if min_hops < current_depth:
                    # Store minimum depth found (may find shorter path later)
                    self._depth_map[identifier] = min_hops
            
            return (min_hops, candidate_count, identifier)
        
        # Fallback (should not reach here)
        return identifier

    def narrow_requirement_selection(
        self,
        identifiers: Iterable[int],
        resolutions: Mapping[int, Candidate],
        candidates: Mapping[int, Iterator[Candidate]],
        information: Mapping[int, Iterator[RequirementInformation[Requirement, Candidate]]],
        backtrack_causes: Sequence[RequirementInformation[Requirement, Candidate]],
    ) -> Iterable[int]:
        """Narrow requirement selection to prioritize backtrack causes.
        
        This matches pip's Tier 2 behavior: when there are backtrack causes (conflicts),
        prioritize resolving those packages first since they block progress. This is called
        O(1) per backtrack step, before get_preference() is called.
        
        Note: We skip Tier 1 (Requires-Python) because pipstyle handles Python compatibility
        via py_mask intersection in find_matches(), not via a special identifier.
        """
        if not backtrack_causes:
            # No conflicts, return all identifiers unchanged
            return identifiers
        
        # Collect name_ids involved in the current backtrack
        # This includes both the requirements that conflict and their parent candidates
        backtrack_name_ids = set()
        for info in backtrack_causes:
            # The requirement that's part of the conflict
            backtrack_name_ids.add(info.requirement.name_id)
            # The parent candidate that required it (if exists)
            if info.parent is not None:
                backtrack_name_ids.add(info.parent.name_id)
        
        # Filter to only identifiers that are part of the backtrack
        current_backtrack_causes = [
            name_id for name_id in identifiers 
            if name_id in backtrack_name_ids
        ]
        
        if current_backtrack_causes:
            # Return only backtrack causes - these must be resolved first
            # This matches pip's behavior: prioritize conflict resolution
            return current_backtrack_causes
        
        # Fallback: backtrack causes not in current identifiers (shouldn't happen in practice)
        return identifiers
