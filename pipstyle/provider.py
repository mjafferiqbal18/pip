"""
DB-backed provider implementing resolvelib's AbstractProvider.
All candidate discovery, root pinning, time and Python filtering happen here.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Set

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

    def find_matches(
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
        incompat_set: Set[int] = set()
        inc_iter = incompatibilities.get(name_id)
        if inc_iter is not None:
            for c in inc_iter:
                incompat_set.add(c.node_id)

        # Root requirement (parent is None) -> only start_node_id is allowed
        has_root_requirement = any(r.parent is None for r in reqs)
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
                allowed = None
                for src_id in parent_node_ids:
                    cands = set(
                        iter_candidates_newest_first(
                            self._ctx,
                            src_id,
                            name_id,
                            self._t,
                            self._root_name_id,
                            self._root_node_id,
                        )
                    )
                    if allowed is None:
                        allowed = cands
                    else:
                        allowed &= cands
                if allowed is None:
                    allowed = set()

        allowed -= incompat_set
        allowed_py = self._allowed_py_mask()
        node_py_mask = self._ctx.node_py_mask
        node_time = self._ctx.node_time
        node_name_id = self._ctx.node_name_id

        # Filter by Python mask and build list; sort by time descending (newest first)
        valid: List[int] = []
        for nid in allowed:
            if nid >= len(node_time) or node_time[nid] is None or node_time[nid] > self._t:
                continue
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

        return edge_exists_upto_t(self._ctx, src_id, requirement.name_id, candidate.node_id, self._t)

    def get_dependencies(self, candidate: Candidate) -> List[Requirement]:
        dep_name_ids = self._ctx.get_dep_name_ids(candidate.node_id)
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
        # Strategy 1: Original (vanilla)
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
