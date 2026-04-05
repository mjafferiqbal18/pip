"""
Pipeline-stage timers, resolution metrics, and memory profiling.

When --profile is used with run_frontiers_debug, we accumulate:
- Wall-clock time per stage (find_matches, get_preference, chunk/header, round_loop, build_result)
- Resolution metrics: find_matches call counts and candidate sizes, chunk/edge fanout, criteria/mapping sizes
- Memory: RSS before/after, chunk and header cache sizes before/after
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ResolutionProfile:
    """
    Full profile for one resolution: timers, resolution metrics, and memory.
    Used when --profile is passed to run_frontiers_debug.
    """

    # --- Pipeline-stage timers (seconds) ---
    find_matches_sec: float = 0.0
    get_preference_sec: float = 0.0
    chunk_header_sec: float = 0.0
    round_loop_sec: float = 0.0
    build_result_sec: float = 0.0

    # --- find_matches metrics ---
    find_matches_calls: int = 0
    find_matches_total_allowed: int = 0
    find_matches_total_valid: int = 0
    find_matches_max_valid: int = 0

    # --- Chunk/edge volume (fanout) ---
    get_chunk_calls: int = 0
    get_chunk_total_dst_ids: int = 0

    # --- Resolvelib state size (max and final) ---
    criteria_max: int = 0
    criteria_final: int = 0
    mapping_max: int = 0
    mapping_final: int = 0

    # --- Memory (RSS in bytes; None if psutil not available) ---
    rss_before_bytes: int | None = None
    rss_after_bytes: int | None = None
    chunk_cache_before: int | None = None
    chunk_cache_after: int | None = None
    header_cache_before: int | None = None
    header_cache_after: int | None = None

    # --- Timer methods (used by provider, loader, resolvelib) ---
    def add_find_matches(self, dt: float) -> None:
        self.find_matches_sec += dt

    def add_get_preference(self, dt: float) -> None:
        self.get_preference_sec += dt

    def add_chunk_header(self, dt: float) -> None:
        self.chunk_header_sec += dt

    def add_round_loop(self, dt: float) -> None:
        self.round_loop_sec += dt

    def add_build_result(self, dt: float) -> None:
        self.build_result_sec += dt

    def record_find_matches_call(self, allowed_size: int, valid_size: int) -> None:
        """Called once per find_matches call with sizes after intersection and filtering."""
        self.find_matches_calls += 1
        self.find_matches_total_allowed += allowed_size
        self.find_matches_total_valid += valid_size
        if valid_size > self.find_matches_max_valid:
            self.find_matches_max_valid = valid_size

    def add_chunk_call(self, n_dst_ids: int) -> None:
        """Called per get_chunk return with len(dst_ids) (edge fanout for that call)."""
        self.get_chunk_calls += 1
        self.get_chunk_total_dst_ids += n_dst_ids

    def record_criteria_mapping(self, n_criteria: int, n_mapping: int) -> None:
        """Called at end of each round (and on success). Tracks max and final."""
        if n_criteria > self.criteria_max:
            self.criteria_max = n_criteria
        if n_mapping > self.mapping_max:
            self.mapping_max = n_mapping
        self.criteria_final = n_criteria
        self.mapping_final = n_mapping

    def set_memory_before(
        self,
        rss_bytes: int | None = None,
        chunk_cache_len: int | None = None,
        header_cache_len: int | None = None,
    ) -> None:
        self.rss_before_bytes = rss_bytes
        self.chunk_cache_before = chunk_cache_len
        self.header_cache_before = header_cache_len

    def set_memory_after(
        self,
        rss_bytes: int | None = None,
        chunk_cache_len: int | None = None,
        header_cache_len: int | None = None,
    ) -> None:
        self.rss_after_bytes = rss_bytes
        self.chunk_cache_after = chunk_cache_len
        self.header_cache_after = header_cache_len

    def total_sec(self) -> float:
        return (
            self.find_matches_sec
            + self.get_preference_sec
            + self.chunk_header_sec
            + self.round_loop_sec
            + self.build_result_sec
        )

    def format_for_stdout(self) -> str:
        """Multi-line summary for stdout: timing, metrics, memory."""
        lines: list[str] = []

        # Line 1: pipeline-stage timers
        total = self.total_sec()
        if total > 0:
            parts = [
                f"find_matches={self.find_matches_sec:.3f}s",
                f"get_pref={self.get_preference_sec:.3f}s",
                f"chunk_header={self.chunk_header_sec:.3f}s",
                f"round_loop={self.round_loop_sec:.3f}s",
                f"build_result={self.build_result_sec:.3f}s",
            ]
            lines.append("  profile: " + " | ".join(parts) + f" (sum={total:.3f}s)")
        else:
            lines.append("  profile: (no resolution)")

        # Line 2: resolution metrics (fanout, candidates, criteria/mapping)
        metrics_parts: list[str] = []
        if self.find_matches_calls > 0:
            metrics_parts.append(
                f"find_matches_calls={self.find_matches_calls} "
                f"total_valid={self.find_matches_total_valid} max_valid={self.find_matches_max_valid}"
            )
        if self.get_chunk_calls > 0:
            metrics_parts.append(
                f"get_chunk_calls={self.get_chunk_calls} fanout={self.get_chunk_total_dst_ids}"
            )
        if self.criteria_final > 0 or self.mapping_final > 0:
            metrics_parts.append(
                f"criteria(max/final)={self.criteria_max}/{self.criteria_final} "
                f"mapping(max/final)={self.mapping_max}/{self.mapping_final}"
            )
        if metrics_parts:
            lines.append("  metrics: " + " | ".join(metrics_parts))

        # Line 3: memory (RSS delta, cache sizes)
        mem_parts: list[str] = []
        if self.rss_before_bytes is not None and self.rss_after_bytes is not None:
            delta = self.rss_after_bytes - self.rss_before_bytes
            rss_before_mb = self.rss_before_bytes / (1024 * 1024)
            rss_after_mb = self.rss_after_bytes / (1024 * 1024)
            delta_mb = delta / (1024 * 1024)
            mem_parts.append(f"RSS {rss_before_mb:.1f}MB -> {rss_after_mb:.1f}MB (delta={delta_mb:+.1f}MB)")
        else:
            mem_parts.append("RSS N/A (install psutil for memory profiling)")
        if self.chunk_cache_before is not None and self.chunk_cache_after is not None:
            mem_parts.append(f"chunk_cache {self.chunk_cache_before} -> {self.chunk_cache_after}")
        if self.header_cache_before is not None and self.header_cache_after is not None:
            mem_parts.append(f"header_cache {self.header_cache_before} -> {self.header_cache_after}")
        if mem_parts:
            lines.append("  memory: " + " | ".join(mem_parts))

        return "\n".join(lines)


# Backward compatibility: ResolutionTimers is an alias for ResolutionProfile
# so existing code using add_* and format_for_stdout() still works.
ResolutionTimers = ResolutionProfile
