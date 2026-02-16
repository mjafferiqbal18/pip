# Resolution Throughput Optimization Plan

## Current Performance Baseline
- **Throughput**: ~25-26 nodes/second (from terminal output: 7691 nodes in ~5 minutes)
- **Bottleneck**: Per-node resolution is the main throughput constraint
- **Memory**: 32GB RAM available, currently using ~10GB for in-memory collections

## Optimization Strategies

### 0. Frontier-Based Node Processing (High Impact - Foundation)
**Concept**: Process nodes in reverse BFS order (by dependency distance from root) to maximize cache reuse.

**Implementation**:
- **Frontier 0**: Root node (already resolved, depth=0)
- **Frontier 1**: Direct dependents of root (nodes that directly depend on root)
- **Frontier 2**: Nodes that depend on frontier 1 nodes
- **Frontier N**: Nodes that depend on frontier N-1 nodes

**Algorithm**:
1. Stream subgraph edges to build reverse dependency graph
   - For each edge `(src_id, dst_id)` in subgraph, add `dst_id -> src_id` to reverse graph (dst depends on src)
2. Perform reverse BFS from root to assign nodes to frontiers:
   ```python
   frontier = {root_id: 0}
   queue = deque([root_id])
   while queue:
       node = queue.popleft()
       for dependent in reverse_graph.get(node, []):
           if dependent not in frontier:
               frontier[dependent] = frontier[node] + 1
               queue.append(dependent)
   ```
3. Group nodes by frontier: `frontiers = {0: [root], 1: [...], 2: [...], ...}`
4. Process nodes frontier-by-frontier (0, 1, 2, ...)
5. Within each frontier, process nodes in sorted order (for determinism)

**Benefits**:
- **Maximizes negative cache hits**: Nodes in frontier N will encounter nodes from frontier N-1, N-2, etc. during resolution, which are likely already in the failure cache
- **Natural dependency ordering**: Resolve dependencies before dependents
- **Better cache locality**: Similar nodes (same frontier) processed together

**Cache Key Simplification**:
- Since all nodes in a subgraph use the same `root_node_id` and `root_name_id`, we can simplify cache keys to `(node_id, time)` instead of `(node_id, root_node_id, root_name_id, time)`
- This reduces memory usage and improves cache hit rates

**Expected Impact**: 40-60% improvement in cache effectiveness, enabling better memoization strategies

**Implementation Details**:
- Modify `collect_subgraph_nodes_for_bit()` to also return frontier assignments
- Or add separate function `assign_frontiers(subgraph_edges, root_id)` that returns `Dict[int, int]` (node_id -> frontier)
- Update `run.py` to process nodes by frontier instead of sorted order
- Cache (failure/success) is shared across all resolutions, so frontier-based ordering naturally maximizes reuse

### 1. Memoization Strategies

#### 1.1 Negative Failure Memoization (High Impact)
**Concept**: Cache failed resolutions to avoid redundant work.

**Implementation**:
- **Cache Key**: `(node_id, time)` - simplified since all nodes in subgraph share same root
- **Cache Value**: `False` (resolution failed) or timestamp of failure
- **Reuse Logic**: 
  - If `resolve(node_id=x, time=t1)` → `False` (with root r)
  - And we encounter `node_id=x` as a candidate during resolution of `node_id=y` with `time=t2 <= t1`
  - Then we can immediately reject `x` because:
    - **Time constraint**: t2 <= t1 means constraints are more restrictive
    - **Monotonicity**: If x failed with more lenient constraints (t1), it will fail with stricter ones (t2)
    - **Root constraint**: Same root (r) applies to all nodes in subgraph
    - **Important**: This only works when t2 <= t1. If t2 > t1, we cannot reuse the result because new paths/versions may be available

**Cache Structure**:
```python
# In ResolutionRunner (shared across all resolutions in subgraph)
self._failure_cache: LRUCache[Tuple[int, int], bool] = LRUCache(cap=1_000_000)
# Key: (node_id, time)
# Value: True if cached (False means failed)
```

**Optimization Details**:
- Use LRU cache with configurable size (e.g., 1M entries)
- Check cache before creating provider/resolver in `resolve()`
- Check cache when evaluating candidates in `find_matches()` and `is_satisfied_by()`
- When checking cache, look for any entry with same `node_id` and `time <= current_time`
- Frontier-based processing naturally maximizes cache hits (frontier N nodes encounter frontier N-1 nodes)

**Cache Scope - What Nodes to Cache**:
- **Only cache results for nodes in the subgraph** (nodes we're explicitly processing)
- **Do NOT cache intermediate nodes** encountered during resolution that are not in our subgraph
- **Rationale**: 
  - When we process `node_id=x` (in subgraph), we start from x (least restrictive policy)
  - If x fails at time t1, we cache `(x, t1)` → `False`
  - During resolution of x, we may encounter intermediate node `b` (not in subgraph)
  - We should NOT cache `(b, t1)` because b was resolved under restrictive constraints (as part of x's resolution)
  - It's only safe to cache x because we started from x (least restrictive)
- **Implementation**: Only cache when `node_id` is in the set of nodes being processed (subgraph nodes)

**Cache Update Strategy**:
- **Monotonicity-based eviction**: If `(x, t1)` is cached and we process `(x, t2)` where `t2 > t1`:
  - If `(x, t2)` also fails, we can **evict `(x, t1)` and store `(x, t2)`**
  - **Rationale**: Due to monotonicity, if x fails at t2 (more lenient), it will fail at t1 (more restrictive)
  - The entry `(x, t2)` is more useful because it covers more cases (t <= t2 implies t <= t1)
- **Cache lookup**: When checking if x fails at time t, look for any cached entry `(x, t_cached)` where `t <= t_cached`
- **Data Structure for Time-Based Lookups**:
  - **Structure**: `Dict[int, List[Tuple[int, bool]]]` where:
    - Key: `node_id`
    - Value: Sorted list of `(time, result)` tuples (sorted by time descending for easy lookup)
  - **Lookup algorithm**:
    ```python
    def check_failure_cache(node_id: int, time: int) -> Optional[bool]:
        if node_id not in cache:
            return None
        times = cache[node_id]  # sorted list of (time, result) tuples
        # Find first entry where cached_time >= time (using bisect_left)
        idx = bisect.bisect_left(times, (time, False), key=lambda x: x[0])
        if idx < len(times):
            return times[idx][1]  # Return cached result
        return None
    ```
  - **Insertion**: Use `bisect.insort` to maintain sorted order
  - **Alternative**: Use `sortedcontainers.SortedDict` for O(log n) operations
  - **Memory**: Each node_id has at most O(number of distinct times) entries

**Expected Impact**: 40-60% reduction in failed resolution attempts (higher with frontier-based processing)

#### 1.2 Positive Success Memoization (Medium Impact)
**Concept**: Cache successful resolutions and reuse as "first attempt" with validation.

**Implementation**:
- **Cache Key**: `(node_id, time)` - simplified since all nodes share same root
- **Cache Value**: `(depth, dependency_mapping, final_pymask, dependency_tree)` where:
  - `depth`: Depth to root (must be >= 0 - see "Handling depth=-1 Results" below)
  - `dependency_mapping`: `name_id -> node_id` for resolved dependencies
  - `final_pymask`: Final Python mask intersection after resolution (needed for validation)
  - `dependency_tree`: Optional - full dependency tree structure (nodes and edges) for graph reconstruction
    - Can be stored as `{"nodes": [...], "edges": [(parent_node_id, child_node_id), ...]}`
    - Or just store enough info to reconstruct the graph (may be expensive)
    - Alternative: Reconstruct graph from `dependency_mapping` (simpler but may lose some structure)
- **Reuse Logic**:
  - If we've resolved `(x, t1)` successfully → cached result R1
  - And we encounter `x` during resolution of `(y, t2)` where `t2 >= t1`
  - **Incremental validation approach**:
    1. Use cached result R1 as the "first attempt"
    2. Validate compatibility:
       - Check if all dependencies in R1 are still valid at t2 (time check)
       - Check if R1's `final_pymask` is compatible with current resolution's Python constraints
       - Check if R1's dependencies don't conflict with already-pinned candidates in current resolution
    3. If validation passes: reuse R1 (fast path)
    4. If validation fails: fallback to full resolution of x (slow path)

**Why This Works**:
- **Time monotonicity**: If x resolved at t1, and t2 >= t1, more versions are available (not fewer), so the cached solution should still be valid
- **Python mask validation**: The `final_pymask` tells us what Python versions were compatible. If current resolution's constraints are more restrictive, we need to check compatibility
- **Conflict detection**: Need to ensure cached dependencies don't conflict with already-chosen candidates

**Cache Structure**:
```python
# In ResolutionRunner (shared across all resolutions in subgraph)
# Structure: Dict[node_id, List[Tuple[time, (depth, dependency_mapping, final_pymask, dependency_tree)]]]
# Sorted by time for efficient lookup
self._success_cache: Dict[int, List[Tuple[int, Tuple[int, Dict[int, int], int, Optional[Dict]]]]] = {}
# Key: node_id
# Value: Sorted list of (time, (depth, dependency_mapping, final_pymask, dependency_tree)) tuples
# Note: Only cache entries where depth >= 0 (see "Handling depth=-1 Results" below)
```

**Data Structure for Time-Based Lookups**:
- **Structure**: Similar to failure cache - `Dict[int, List[Tuple[int, Result]]]`
- **Lookup algorithm**:
  ```python
  def find_success_cache(node_id: int, time: int) -> Optional[Tuple[int, Dict, int, Optional[Dict]]]:
      if node_id not in cache:
          return None
      entries = cache[node_id]  # sorted list of (time, (depth, deps, pymask, tree))
      # Find entries where cached_time >= time (can reuse)
      # Use bisect_left to find first valid entry
      idx = bisect.bisect_left(entries, (time, None), key=lambda x: x[0])
      if idx < len(entries):
          # Return the most lenient (first) valid entry
          return entries[idx][1]  # (depth, dependency_mapping, final_pymask, dependency_tree)
      return None
  ```
- **Insertion**: Use `bisect.insort` to maintain sorted order by time
- **Multiple entries**: Keep multiple time entries per node_id (as per cache update strategy)

**Storage Considerations**:
- Storing full dependency mappings can be expensive
- Use size limits per node_id (e.g., keep at most 5 time entries per node_id, evict oldest)
- Consider compressing or using more efficient representations for large mappings
- Alternative: Use LRU at the node_id level (evict entire node_id entries when cache is full)

**Integration with Dependency Graph Building**:
- **Challenge**: When reusing a cached result, we need to build a dependency graph compatible with resolvelib's `Result` structure
- **Current flow**: `resolver.resolve()` returns `Result` with `mapping`, `graph`, `criteria`
- **Cached data**: We have `dependency_mapping: name_id -> node_id`
- **Solution**: Build a synthetic `Result` object from cached data:
  ```python
  # When reusing cached result R1 for (x, t2):
  cached_depth, cached_deps, cached_pymask, cached_tree = R1
  
  # Build synthetic mapping
  synthetic_mapping = {}
  synthetic_mapping[start_name_id] = Candidate(node_id=x, name_id=start_name_id)
  for name_id, dep_node_id in cached_deps.items():
      dep_name_id = ctx.node_name_id[dep_node_id]
      synthetic_mapping[name_id] = Candidate(node_id=dep_node_id, name_id=name_id)
  
  # Build synthetic graph (DirectedGraph)
  synthetic_graph = DirectedGraph()
  synthetic_graph.add(None, start_name_id)  # root requirement
  
  if cached_tree is not None:
      # Use cached dependency tree structure (more accurate)
      # cached_tree: {"nodes": [node_ids], "edges": [(parent_node_id, child_node_id), ...]}
      node_id_to_name_id = {x: ctx.node_name_id[x] for x in cached_tree["nodes"]}
      for parent_node_id, child_node_id in cached_tree["edges"]:
          parent_name_id = node_id_to_name_id.get(parent_node_id)
          child_name_id = node_id_to_name_id.get(child_node_id)
          if parent_name_id is not None and child_name_id is not None:
              synthetic_graph.add(parent_name_id, child_name_id)
  else:
      # Fallback: Reconstruct from dependency_mapping (simpler but less accurate)
      # Only direct dependencies (no transitive edges)
      for name_id, dep_node_id in cached_deps.items():
          synthetic_graph.add(start_name_id, name_id)  # start depends on dep
  
  # Build synthetic criteria (simplified - may need more detail)
  synthetic_criteria = {}
  
  # Create synthetic Result
  synthetic_result = Result(
      mapping=synthetic_mapping,
      graph=synthetic_graph,
      criteria=synthetic_criteria
  )
  
  # Compute depth from synthetic graph
  depth = _compute_depth(synthetic_mapping, synthetic_graph, x, root_id)
  ```
- **Alternative**: Store full `Result` structure in cache (larger memory footprint)
- **Validation**: After building synthetic result, validate:
  - All dependencies are still valid at t2 (time check)
  - Python mask compatibility
  - No conflicts with current resolution state
- **Fallback**: If validation fails or depth computation fails, do full resolution
- **When to store dependency_tree**:
  - **Option 1**: Always store (more memory, but accurate graph reconstruction)
  - **Option 2**: Only store when `debug=True` (saves memory, but may need to reconstruct)
  - **Option 3**: Store simplified version (just direct edges, not full transitive closure)
  - **Recommendation**: Start with Option 3 (simplified), measure impact, upgrade if needed

**Cache Update Strategy**:
- **Case 1: `t2 >= t1` (more lenient constraints)**: 
  - If `(x, t1)` is cached and we need to check `(x, t2)` where `t2 >= t1`:
    - Try cached result first (incremental validation approach)
    - If validation fails, do full resolution
    - **Do NOT evict `(x, t1)`** - keep both entries
    - **Rationale**: `(x, t1)` may be useful for cases where t3>= t1, but t3<=t2 (i.e. we cant try t2's result for t3 since t3 is more restrictive than t2, but we can try t1's result for t3 since t1 is more restrictive than t3.)
- **Case 2: `t2 < t1` (stricter constraints)**:
  - If `(x, t1)` is cached and we need to check `(x, t2)` where `t2 < t1`:
    - Cannot reuse `(x, t1)` directly (stricter constraints may fail even if lenient succeeded)
    - Do full resolution for `(x, t2)`
    - If `(x, t2)` succeeds,  store `(x, t2)` alongside `(x,t1)`
    - **Rationale**: We may encounter a t3 (t3>=t2 and t3< t1) and t4 (t4>=t1). While resolving for t3, its only valid to re-use t2's result, and while resolving for t4, its best to use t1's result, but we can also try t2's result.
    - If `(x, t2)` fails, keep `(x, t1)` because `(x,t1)` was valid, and we may encounter a t3 where t3>t1.
- **Implementation**: Use LRU with time-aware eviction, or maintain separate entries for different time ranges

**Cache Scope - What Nodes to Cache**:
- **Only cache results for nodes in the subgraph** (same as 1.1)
- **Do NOT cache intermediate nodes** encountered during resolution
- **Rationale**: Same as 1.1 - only safe to cache nodes we start from (least restrictive policy)

**Handling depth=-1 Results - Non-Determinism Issue**:
- **Critical correctness issue**: Reusing depth=-1 results can introduce non-determinism
- **Problem scenario**:
  - `(x, t1)` resolved with `depth=-1` (no path to root found)
  - We cache this result
  - Later, we need to resolve `(x, t2)` where `t2 >= t1` (more lenient constraints)
  - If we reuse `(x, t1)` with depth=-1, we skip the full resolution
  - But `(x, t2)` might actually have a path to root (more versions available at t2)
  - This breaks determinism: without cache, pip's resolver would try dependencies deterministically and might find a path to root
- **Why this breaks determinism**:
  - Without cache: Resolver tries dependencies in deterministic order (newest first), explores all possibilities, may find path to root
  - With cache: We short-circuit and return depth=-1 immediately, skipping the exploration
  - Result: Different outcomes for same input depending on cache state
- **Solution**: **Only cache positive results where `depth >= 0`**
  - **Rationale**: 
    - `depth >= 0` means a path to root was found - this is a complete, deterministic result
    - `depth = -1` means no path found, but this might be due to insufficient exploration or time constraints
    - By only caching `depth >= 0`, we ensure we always try to find the root path when reusing
- **Alternative approach** (if we want to cache depth=-1):
  - When reusing a depth=-1 result, still run a "lightweight" resolution to check if root path exists
  - Use cached dependencies as starting point, but verify root reachability
  - More complex, but allows caching of depth=-1 results
- **Recommendation**: **Only cache `depth >= 0` results** for simplicity and correctness
- **Impact**: Some successful resolutions (depth=-1) won't be cached, but this is acceptable for correctness

**Expected Impact**: 15-25% reduction for nodes that resolve successfully (higher for nodes encountered multiple times)

#### 1.3 Sub-resolution Memoization (Deprecated/Redundant)
**Concept**: Cache resolution results for intermediate nodes encountered during resolution.

**Analysis**:
- **Overhead**: Storing intermediate results adds memory overhead and complexity
- **Redundancy**: This is largely redundant with:
  - **1.1 Negative Failure Memoization**: Failed sub-resolutions are already cached
  - **1.2 Positive Success Memoization**: Successful sub-resolutions are already cached
  - **0. Frontier-Based Processing**: Natural ordering means dependencies are resolved before dependents, maximizing cache reuse
- **Conclusion**: With frontier-based processing + 1.1 + 1.2, explicit sub-resolution memoization provides minimal additional benefit and adds overhead

**Recommendation**: Skip this optimization. Focus on frontier-based processing + 1.1 + 1.2 instead.

#### 1.4 Candidate Rejection Memoization (Removed - Redundant)
**Concept**: Cache which candidates were rejected during resolution attempts.

**Analysis - Why This Is Problematic**:
- **Redundancy with 1.1**: If a candidate `node_id=x` fails during resolution, it's already captured by negative failure memoization (1.1)
- **Correctness Concerns**: A candidate rejected in one context may be valid in another:
  - Different parent constraints (different `src_id` in edge check)
  - Different Python mask intersection (different set of pinned candidates)
  - Different time constraints (though 1.1 handles this)
  - Different resolution state (different already-pinned candidates)
- **Safe Scenarios**: The only safe scenario is when:
  - Same `node_id` and `time <= cached_time` (same as 1.1)
  - Same root (already handled by 1.1)
  - But this is exactly what 1.1 already does!

**Conclusion**: This optimization is redundant with 1.1 Negative Failure Memoization. When evaluating candidates, we should check the failure cache (1.1) rather than maintaining a separate candidate rejection cache.

**Implementation Note**: When implementing 1.1, ensure it's checked during candidate evaluation in `find_matches()` and `is_satisfied_by()` to achieve the same benefit.

### 2. Algorithm Optimizations

#### 2.1 Early Termination for Impossible Cases (High Impact)
**Concept**: Detect impossible cases before starting full resolution.

**Implementation**:
- **Check 1**: If `node_time[node_id] > time`, immediately return `False`
- **Check 2**: If `node_py_mask[node_id] & root_py_mask == 0`, immediately return `False`
- **Check 3**: If `node_id` has no path to `root_node_id` in the dependency graph (precomputed reachability), return `False`
- **Check 4**: If `node_id` depends on `root_name_id` but no valid edge exists to `root_node_id` at `time`, return `False`

**Expected Impact**: 5-15% reduction in unnecessary resolution attempts

#### 2.2 Dependency Ordering Optimization (Medium Impact)
**Concept**: Process dependencies in an order that maximizes cache hits and early failures.

**Implementation**:
- Order dependencies by:
  1. Most constrained first (fewer candidates)
  2. Most likely to fail first (based on historical data)
  3. Most frequently encountered first (maximize cache reuse)

**Expected Impact**: 10-20% improvement in resolution speed

#### 2.3 Candidate Pruning in `find_matches()` (Medium Impact)
**Concept**: More aggressive filtering before yielding candidates.

**Implementation**:
- Pre-filter candidates by Python mask before intersection
- **Skip candidates that are known to fail**: Check negative failure cache (1.1) before yielding
  - For candidate `node_id=x` at `time=t`, check if `(x, t_failed)` exists in cache where `t_failed >= t`
  - If found, skip this candidate (it's guaranteed to fail)
- Use bloom filter or set membership for fast rejection
- Early exit if intersection becomes empty

**Expected Impact**: 20-30% reduction in candidate evaluation (combines with 1.1)

#### 2.4 Incremental Python Mask Intersection (Low-Medium Impact)
**Concept**: Compute Python mask intersection incrementally as candidates are evaluated.

**Current**: Computes full intersection in `_allowed_py_mask()`
**Optimization**: Track intersection incrementally, stop early if mask becomes 0

**Expected Impact**: 5-10% improvement in Python filtering

### 3. Data Access Optimizations

#### 3.1 Batch Header Queries (High Impact)
**Concept**: Instead of querying headers one-by-one, batch multiple queries.

**Implementation**:
- Collect all `(src_id, dep_name_id)` pairs needed during a resolution
- Batch query MongoDB: `find({"$or": [{"src_id": s, "dep_name_id": d}, ...]})`
- Populate cache with batch results

**Expected Impact**: 30-50% reduction in MongoDB round trips for headers

#### 3.2 Batch Chunk Queries (High Impact)
**Concept**: Similar to headers, batch chunk queries.

**Implementation**:
- Collect all `(src_id, dep_name_id, chunk)` tuples needed
- Batch query: `find({"$or": [{"src_id": s, "dep_name_id": d, "chunk": c}, ...]})`
- Populate LRU cache with batch results

**Expected Impact**: 40-60% reduction in MongoDB round trips for chunks

#### 3.3 Prefetching Strategy (Medium Impact)
**Concept**: Predict which data will be needed and fetch ahead.

**Implementation**:
- When resolving `node_id=x`, prefetch:
  - Headers for all `(x, dep_name_id)` pairs
  - Chunks for the first few chunks of each header
- Use background thread or async fetching

**Expected Impact**: 10-20% improvement for cache misses

#### 3.4 MongoDB Index Optimization (Medium Impact)
**Concept**: Ensure optimal indexes exist for query patterns.

**Required Indexes**:
- `global_graph_adj_headers`: `{src_id: 1, dep_name_id: 1}` (compound index)
- `global_graph_adj_chunks`: `{src_id: 1, dep_name_id: 1, chunk: 1}` (compound index)
- `global_graph_adj_deps`: `{_id: 1}` (already indexed)

**Expected Impact**: 20-30% improvement in query performance

#### 3.5 Connection Pooling and Session Management (Low-Medium Impact)
**Concept**: Optimize MongoDB connection handling.

**Implementation**:
- Use connection pooling with appropriate pool size
- Reuse sessions for batch operations
- Consider read preferences for better load distribution

**Expected Impact**: 5-15% improvement in query latency

### 4. Code-Level Optimizations

#### 4.1 Reduce Object Creation Overhead (Medium Impact)
**Concept**: Minimize allocations during hot paths.

**Optimizations**:
- Reuse `DBProvider` instances when possible (same root, different start_node_id)
- Reuse `Requirement` objects
- Use `__slots__` for data classes to reduce memory overhead
- Pre-allocate lists/sets where size is known

**Expected Impact**: 10-20% improvement in resolution speed

#### 4.2 Optimize Hot Paths (High Impact)
**Concept**: Profile and optimize the most frequently called functions.

**Hot Paths to Optimize**:
1. `get_header()` - called for every dependency evaluation
2. `get_chunk()` - called for every candidate enumeration
3. `edge_exists_upto_t()` - called for every candidate validation
4. `iter_candidates_newest_first()` - called for every dependency
5. `is_satisfied_by()` - called many times per resolution

**Optimization Techniques**:
- Inline small functions
- Use local variables instead of attribute access
- Cache frequently accessed values
- Use `functools.lru_cache` for pure functions

**Expected Impact**: 15-30% improvement in resolution speed

#### 4.3 Use More Efficient Data Structures (Low-Medium Impact)
**Concept**: Replace inefficient data structures with faster alternatives.

**Examples**:
- Use `frozenset` instead of `set` for immutable sets (can be cached)
- Use `array.array` instead of `list` for numeric arrays
- Use `collections.deque` for FIFO queues (already used)
- Consider `numpy` arrays for large numeric operations (if memory allows)

**Expected Impact**: 5-15% improvement

### 5. Parallel Processing

#### 5.1 Parallel Node Resolution (High Impact)
**Concept**: Process multiple nodes in parallel.

**Implementation**:
- Use `multiprocessing.Pool` or `concurrent.futures.ThreadPoolExecutor`
- Process nodes in batches (e.g., 100 nodes per batch)
- Each worker has its own `ResolutionRunner` instance
- Share read-only `ResolutionContext` (thread-safe for reads)

**Challenges**:
- MongoDB connection sharing (use connection pooling)
- Cache coordination (each worker has its own cache)
- Result aggregation

**Expected Impact**: 4-8x improvement with 4-8 cores

#### 5.2 Parallel Candidate Evaluation (Medium Impact)
**Concept**: Evaluate multiple candidates in parallel during resolution.

**Implementation**:
- When `find_matches()` yields multiple candidates, evaluate them in parallel
- Use `concurrent.futures` for parallel `is_satisfied_by()` checks
- Aggregate results

**Expected Impact**: 2-3x improvement for resolutions with many candidates

#### 5.3 Async I/O for MongoDB Queries (Medium Impact)
**Concept**: Use async MongoDB driver for non-blocking queries.

**Implementation**:
- Use `motor` (async MongoDB driver) instead of `pymongo`
- Use `asyncio` for concurrent queries
- Batch queries asynchronously

**Expected Impact**: 30-50% improvement in I/O-bound operations

### 6. Caching Strategy Improvements

#### 6.1 Multi-Level Caching (Medium Impact)
**Concept**: Use multiple cache levels with different eviction policies.

**Implementation**:
- **L1 Cache**: Small, fast, in-memory (e.g., 10K entries, no eviction)
- **L2 Cache**: Medium, LRU (current implementation, 500K entries)
- **L3 Cache**: Large, disk-backed (for persistence across runs)

**Expected Impact**: 20-40% improvement in cache hit rate

#### 6.2 Cache Warming (Low-Medium Impact)
**Concept**: Pre-populate cache with likely-to-be-needed data.

**Implementation**:
- Before processing nodes, warm cache with:
  - Headers for root_node_id's dependencies
  - Chunks for most common (src_id, dep_name_id) pairs
  - Common failure patterns

**Expected Impact**: 10-20% improvement in initial throughput

#### 6.3 Cache Persistence (Low Impact)
**Concept**: Save cache to disk and reload on startup.

**Implementation**:
- Serialize cache to disk (pickle or msgpack)
- Reload on startup
- Useful for repeated runs on same subgraph

**Expected Impact**: 5-10% improvement for repeated runs

### 7. Resolution Algorithm Improvements

#### 7.1 Incremental Resolution (High Impact)
**Concept**: Reuse partial results from previous resolutions.

**Implementation**:
- When resolving `node_id=y` after `node_id=x`:
  - If they share dependencies, reuse resolved sub-graphs
  - Only resolve the differences

**Expected Impact**: 30-50% improvement for similar nodes

#### 7.2 Dependency Graph Precomputation (Medium Impact)
**Concept**: Precompute reachability and common paths.

**Implementation**:
- Precompute: "Can node_id=x reach root_node_id?"
- Precompute: "What are the common dependencies between nodes?"
- Store in memory for fast lookups

**Expected Impact**: 15-25% improvement in early termination

#### 7.3 Smart Backtracking (Low-Medium Impact)
**Concept**: Guide backtracking based on failure patterns.

**Implementation**:
- Track which candidates fail most often
- Try less likely-to-fail candidates first
- Learn from previous failures

**Expected Impact**: 10-20% reduction in backtracking depth

### 8. Memory Optimizations

#### 8.1 Lazy Loading of Unused Data (Medium Impact)
**Concept**: Only load data that's actually needed.

**Implementation**:
- Currently: Load all `adj_deps` into memory
- Optimization: Load on-demand with caching (similar to headers)
- Only load deps for nodes that are actually encountered

**Expected Impact**: Reduce memory usage, potentially allow larger caches

#### 8.2 Memory-Mapped Files (Low Impact)
**Concept**: Use memory-mapped files for large read-only data.

**Implementation**:
- Export large arrays to memory-mapped files
- Access via `mmap` for efficient memory usage

**Expected Impact**: Better memory utilization, allow larger datasets

## Implementation Priority

### Phase 1: Quick Wins (1-2 weeks)
1. **Frontier-Based Node Processing** - High impact, moderate effort (foundation for other optimizations)
2. **Negative Failure Memoization** - High impact, relatively easy (simplified cache key)
3. **Early Termination Checks** - High impact, easy
4. **Batch Header/Chunk Queries** - High impact, moderate effort
5. **Hot Path Optimizations** - Medium-high impact, moderate effort

**Expected Improvement**: 3-4x throughput (75-100 nodes/second)

### Phase 2: Medium Effort (2-4 weeks)
1. **Positive Success Memoization** - Medium-high impact (with incremental validation)
2. **Parallel Node Resolution** - High impact, requires testing (can process frontiers in parallel)
3. **Dependency Ordering** - Medium impact
4. **Candidate Pruning with Failure Cache** - Medium impact (integration of 1.1 into find_matches)

**Expected Improvement**: Additional 2-3x (150-300 nodes/second)

### Phase 3: Advanced (4-8 weeks)
1. **Incremental Resolution** - High impact, very complex
2. **Async I/O** - Medium impact, requires refactoring
3. **Multi-level Caching** - Medium impact
4. **Dependency Graph Precomputation** - Medium impact

**Expected Improvement**: Additional 1.5-2x (225-600 nodes/second)

## Measurement and Validation

### Metrics to Track
1. **Throughput**: Nodes processed per second
2. **Cache Hit Rates**: Header cache, chunk cache, failure cache
3. **MongoDB Query Count**: Queries per resolution
4. **Memory Usage**: Peak and average
5. **Resolution Time Distribution**: P50, P95, P99

### Benchmarking
- Create benchmark suite with representative subgraphs
- Measure before/after for each optimization
- Track regressions

## Key Insights and Design Decisions

### Frontier-Based Processing as Foundation
- **Critical insight**: Processing nodes in reverse BFS order (by dependency distance from root) maximizes cache reuse
- **Why it works**: Nodes in frontier N naturally encounter nodes from earlier frontiers during resolution, which are likely already cached
- **Enables**: Simplified cache keys (no need for root_node_id/root_name_id since all nodes share same root)

### Memoization Strategy Refinements

#### Negative Failure Memoization (1.1)
- **Simplified cache key**: `(node_id, time)` instead of `(node_id, root_node_id, root_name_id, time)`
- **Correctness requirement**: Can only reuse when `t2 <= t1` (more restrictive constraints)
- **Why safe**: If node failed with lenient constraints, it will fail with stricter ones (monotonicity)

#### Positive Success Memoization (1.2)
- **Incremental validation approach**: Use cached result as "first attempt", validate compatibility, fallback if needed
- **Key data**: Must store `final_pymask` for Python compatibility validation
- **Why safe**: If node resolved at t1 and t2 >= t1, more versions available (not fewer), so cached solution should still be valid

#### Sub-resolution Memoization (1.3) - Removed
- **Reason**: Redundant with 1.1 + 1.2 + frontier-based processing
- **Overhead**: Storing intermediates adds complexity without significant benefit

#### Candidate Rejection Memoization (1.4) - Removed
- **Reason**: Redundant with 1.1 (negative failure cache)
- **Correctness concern**: Candidate rejection is context-dependent (parent, Python mask, resolution state), making it unsafe to cache separately

### Cache Key Simplification Benefits
- **Memory savings**: 2 fewer integers per cache entry (33% reduction for 4-tuple → 2-tuple)
- **Better hit rates**: Fewer unique keys means more cache hits
- **Simpler implementation**: Less complexity in cache management

## Implementation Details Summary

### Data Structures for Time-Based Cache Lookups

**Both failure and success caches use similar structures**:
```python
# Failure cache
failure_cache: Dict[int, List[Tuple[int, bool]]] = {}
# Key: node_id
# Value: Sorted list of (time, result) tuples, sorted by time descending

# Success cache  
success_cache: Dict[int, List[Tuple[int, Tuple[int, Dict, int, Optional[Dict]]]]] = {}
# Key: node_id
# Value: Sorted list of (time, (depth, deps, pymask, tree)) tuples, sorted by time descending
```

**Lookup operations**:
- Use `bisect.bisect_left()` to find first entry where `cached_time >= query_time`
- O(log n) lookup per node_id where n = number of cached time entries for that node_id
- Insertion: Use `bisect.insort()` to maintain sorted order (O(n) insertion)
- **Alternative**: Use `sortedcontainers.SortedDict` for O(log n) insertions and lookups (requires external dependency)

**Lookup algorithm example**:
```python
import bisect

def check_failure_cache(node_id: int, time: int) -> Optional[bool]:
    if node_id not in cache:
        return None
    entries = cache[node_id]  # sorted list of (time, result) tuples
    # Find first entry where cached_time >= time
    idx = bisect.bisect_left(entries, (time, False), key=lambda x: x[0])
    if idx < len(entries):
        return entries[idx][1]  # Return cached result
    return None
```

### Positive Cache Integration with Dependency Graph

**Key challenge**: Reconstruct resolvelib's `Result` structure from cached data

**Approach**:
1. Extract cached data: `(depth, dependency_mapping, final_pymask, dependency_tree)`
2. Build synthetic `mapping`: `name_id -> Candidate` from `dependency_mapping`
3. Build synthetic `graph`: `DirectedGraph` from `dependency_tree` (if available) or `dependency_mapping`
4. Build synthetic `criteria`: Simplified or empty (may need more detail for full compatibility)
5. Create `Result` object and compute depth
6. Validate: Check time, pymask, conflicts
7. Fallback: If validation fails, do full resolution

**Storage trade-off**: Storing full `dependency_tree` increases memory but enables accurate graph reconstruction

**When to store dependency_tree**:
- **Option 1**: Always store (more memory, but accurate graph reconstruction)
- **Option 2**: Only store when `debug=True` (saves memory, but may need to reconstruct)
- **Option 3**: Store simplified version (just direct edges, not full transitive closure)
- **Recommendation**: Start with Option 3 (simplified), measure impact, upgrade if needed

### Depth=-1 Non-Determinism Resolution

**Decision**: **Only cache positive results where `depth >= 0`**

**Rationale**:
- `depth >= 0`: Complete, deterministic result (path to root found)
- `depth = -1`: Incomplete result (no path found, but might exist with different exploration)
- Caching depth=-1 would skip exploration and break determinism

**Impact**:
- Some successful resolutions (depth=-1) won't be cached
- This is acceptable for correctness
- Still get benefits from caching depth>=0 results

**Alternative** (if we want to cache depth=-1):
- When reusing depth=-1 result, run lightweight verification to check root reachability
- More complex, but allows caching of more results
- Not recommended for initial implementation

## Notes

- **Trade-offs**: Some optimizations may increase memory usage (caching) or code complexity
- **Testing**: Each optimization should be tested independently to measure impact
- **Profiling**: Use `cProfile` or `py-spy` to identify actual bottlenecks
- **Incremental**: Implement optimizations incrementally and measure impact
- **Correctness**: All memoization strategies must respect monotonicity (time constraints) and root constraints