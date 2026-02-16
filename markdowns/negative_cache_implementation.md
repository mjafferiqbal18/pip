# Negative Cache Implementation Plan (1.1)

## Overview

Implement negative failure memoization to cache failed resolutions and avoid redundant work. This cache stores the most lenient time at which each node_id failed, allowing us to quickly reject nodes that are guaranteed to fail under more restrictive constraints.

## Cache Design

### Data Structure

```python
# In ResolutionRunner
self._failure_cache: Dict[int, int] = {}
# Key: node_id (int)
# Value: time (int) - the most lenient time at which this node_id failed
# If node_id is not in cache, it means we haven't seen it fail yet (or it succeeded)
```

### Cache Semantics

- **Storage**: O(nodes) - one entry per node_id that has failed
- **Value meaning**: `failure_cache[node_id] = t` means node_id failed at time t (or any time <= t)
- **Monotonicity**: If node_id fails at t1, it will fail at any t2 <= t1 (more restrictive constraints)

### Cache Update Logic

**Case (i): t2 > t1 (more lenient constraints)**
- Cannot reuse cached result from (x, t1)
- Run full resolution for (x, t2)
- **If (x, t2) fails**: Update `failure_cache[x] = t2` (evict t1, store t2)
- **If (x, t2) succeeds**: Do NOT update cache (keep t1 if exists, or don't add entry)

**Case (ii): t0 <= t1 (more restrictive constraints)**
- Can reuse cached result: return `False` immediately
- Do NOT update cache (t1 >= t0, so t1 is more useful)

## Integration Points

### 1. ResolutionRunner Class (`pipstyle/entrypoint.py`)

#### 1.1 Add Cache to ResolutionRunner

**File**: `pipstyle/entrypoint.py`

**Changes**:
- Add `_failure_cache` attribute to `ResolutionRunner.__init__()`
- Add `_subgraph_nodes` set to track which nodes are in subgraph (for cache scope)

```python
class ResolutionRunner:
    def __init__(self, ctx: ResolutionContext, subgraph_nodes: Optional[Set[int]] = None):
        self._ctx = ctx
        self._failure_cache: Dict[int, int] = {}  # node_id -> failed_time
        self._subgraph_nodes: Optional[Set[int]] = subgraph_nodes  # None = cache all, Set = cache only these
```

#### 1.2 Add Cache Check Method

**File**: `pipstyle/entrypoint.py`

**Add method**:
```python
def _check_failure_cache(self, node_id: int, time: int) -> Optional[bool]:
    """
    Check if node_id is known to fail at the given time.
    
    Returns:
        True if node_id is guaranteed to fail (cached failure time >= query time)
        False if node_id succeeded or we don't have cached failure
        None if not in cache
    """
    if node_id not in self._failure_cache:
        return None
    
    cached_failure_time = self._failure_cache[node_id]
    if time <= cached_failure_time:
        # Query time is more restrictive than cached failure time
        # If it failed with lenient constraints, it will fail with stricter ones
        return True  # Guaranteed to fail
    
    # time > cached_failure_time: cannot reuse (more lenient constraints)
    return None
```

#### 1.3 Integrate Cache Check in resolve()

**File**: `pipstyle/entrypoint.py`

**Modify `ResolutionRunner.resolve()` method**:

```python
def resolve(
    self,
    node_id: int,
    root_node_id: int,
    root_name_id: int,
    time: Optional[int] = None,
    debug: bool = False,
    max_rounds: int = 100,
) -> Tuple[bool, int, Optional[Dict[str, Any]]]:
    ctx = self._ctx
    if time is None:
        tn = ctx.node_time[node_id] if node_id < len(ctx.node_time) else None
        tr = ctx.node_time[root_node_id] if root_node_id < len(ctx.node_time) else None
        if tn is None or tr is None:
            return False, -1, None
        time = max(tn, tr)

    # EARLY TERMINATION: Check negative cache before starting resolution
    cache_result = self._check_failure_cache(node_id, time)
    if cache_result is True:
        # Guaranteed to fail based on cached result
        return False, -1, None

    start_name_id = ctx.node_name_id[node_id] if node_id < len(ctx.node_name_id) else None
    if start_name_id is None:
        return False, -1, None

    provider = DBProvider(
        ctx=ctx,
        start_node_id=node_id,
        root_node_id=root_node_id,
        root_name_id=root_name_id,
        t=time,
    )
    reporter = BaseReporter()
    resolver = Resolver(provider, reporter)
    root_requirement = Requirement(name_id=start_name_id, parent=None)

    try:
        result = resolver.resolve(requirements=[root_requirement], max_rounds=max_rounds)
    except (ResolutionImpossible, ResolutionTooDeep):
        # Resolution failed - update cache
        self._update_failure_cache(node_id, time)
        return False, -1, None

    mapping = result.mapping
    graph = result.graph
    depth = _compute_depth(mapping, graph, node_id, root_node_id)
    
    # Resolution succeeded - do NOT update cache
    # (success means it didn't fail, so we don't cache anything)
    
    tree = _build_dependency_tree(mapping, graph) if debug else None
    return True, depth, tree
```

#### 1.4 Add Cache Update Method

**File**: `pipstyle/entrypoint.py`

**Add method**:
```python
def _update_failure_cache(self, node_id: int, time: int) -> None:
    """
    Update failure cache when node_id fails at time.
    
    Only updates if:
    1. node_id is in subgraph (if _subgraph_nodes is set)
    2. time > current cached failure time (if exists)
       OR node_id not in cache yet
    """
    # Check cache scope: only cache nodes in subgraph
    if self._subgraph_nodes is not None and node_id not in self._subgraph_nodes:
        return  # Don't cache intermediate nodes
    
    current_cached_time = self._failure_cache.get(node_id)
    
    if current_cached_time is None:
        # First failure for this node_id - store it
        self._failure_cache[node_id] = time
    elif time > current_cached_time:
        # New failure time is more lenient than cached one
        # Update to more lenient time (covers more cases)
        self._failure_cache[node_id] = time
    # else: time <= current_cached_time, don't update (current is more useful)
```

#### 1.5 Update ResolutionRunner Initialization

**File**: `pipstyle/entrypoint.py`

**Modify `resolve_one()` function** (if needed, or update callers):
```python
def resolve_one(
    ctx: ResolutionContext,
    node_id: int,
    root_node_id: int,
    root_name_id: int,
    time: Optional[int] = None,
    debug: bool = False,
    subgraph_nodes: Optional[Set[int]] = None,
) -> Tuple[bool, int, Optional[Dict[str, Any]]]:
    """
    One-shot resolve using an existing context.
    """
    runner = ResolutionRunner(ctx, subgraph_nodes=subgraph_nodes)
    return runner.resolve(node_id, root_node_id, root_name_id, time=time, debug=debug)
```

### 2. DBProvider Class (`pipstyle/provider.py`)

#### 2.1 Add Cache Reference to DBProvider

**File**: `pipstyle/provider.py`

**Modify `DBProvider.__init__()`**:
```python
def __init__(
    self,
    ctx: ResolutionContext,
    start_node_id: int,
    root_node_id: int,
    root_name_id: int,
    t: int,
    failure_cache: Optional[Dict[int, int]] = None,  # NEW: reference to failure cache
):
    self._ctx = ctx
    self._start_node_id = start_node_id
    self._root_node_id = root_node_id
    self._root_name_id = root_name_id
    self._t = t
    self._failure_cache: Optional[Dict[int, int]] = failure_cache  # NEW
    self._state_mapping: Optional[Dict[int, Candidate]] = None
```

#### 2.2 Integrate Cache Check in find_matches()

**File**: `pipstyle/provider.py`

**Modify `DBProvider.find_matches()` method** - add cache check before yielding candidates:

```python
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

    # ... existing code for root requirement and root pinning ...

    # ... existing code for collecting candidates ...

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
        
        # EARLY TERMINATION: Check negative cache for this candidate
        if self._failure_cache is not None:
            cached_failure_time = self._failure_cache.get(nid)
            if cached_failure_time is not None and self._t <= cached_failure_time:
                # This candidate is guaranteed to fail - skip it
                continue
        
        valid.append(nid)

    valid.sort(key=lambda n: node_time[n] if n < len(node_time) and node_time[n] is not None else 0, reverse=True)
    for nid in valid:
        name_id_val = node_name_id[nid] if nid < len(node_name_id) else name_id
        yield Candidate(node_id=nid, name_id=name_id_val)
```

#### 2.3 Integrate Cache Check in is_satisfied_by()

**File**: `pipstyle/provider.py`

**Modify `DBProvider.is_satisfied_by()` method** - add cache check:

```python
def is_satisfied_by(self, requirement: Requirement, candidate: Candidate) -> bool:
    if candidate.name_id != requirement.name_id:
        return False
    if requirement.parent is None:
        return candidate.node_id == self._start_node_id
    src_id = requirement.parent.node_id
    if self._root_name_id == requirement.name_id:
        return candidate.node_id == self._root_node_id
    
    # EARLY TERMINATION: Check negative cache before edge check
    if self._failure_cache is not None:
        cached_failure_time = self._failure_cache.get(candidate.node_id)
        if cached_failure_time is not None and self._t <= cached_failure_time:
            # This candidate is guaranteed to fail - reject immediately
            return False
    
    return edge_exists_upto_t(self._ctx, src_id, requirement.name_id, candidate.node_id, self._t)
```

### 3. Update ResolutionRunner to Pass Cache to DBProvider

**File**: `pipstyle/entrypoint.py`

**Modify `ResolutionRunner.resolve()`** - pass cache to provider:

```python
provider = DBProvider(
    ctx=ctx,
    start_node_id=node_id,
    root_node_id=root_node_id,
    root_name_id=root_name_id,
    t=time,
    failure_cache=self._failure_cache,  # NEW: pass cache reference
)
```

### 4. Update run.py to Pass Subgraph Nodes

**File**: `pipstyle/run.py`

**Modify `run()` function** - pass subgraph nodes to ResolutionRunner:

```python
def run() -> None:
    # ... existing code ...
    
    print("[subgraph] Collecting nodes ...")
    nodes = collect_subgraph_nodes_for_bit(
        subgraph_coll, bit_index, args.mask_field, args.subgraph_batch_size
    )
    node_list = sorted(nodes)
    print(f"[subgraph] {len(node_list):,} nodes for bit {bit_index}")

    # ... existing code ...

    runner = ResolutionRunner(ctx, subgraph_nodes=nodes)  # NEW: pass subgraph nodes

    # ... rest of the code ...
```

### 5. Frontier-Based Node Processing (Prerequisite for Maximum Cache Hits)

**Why Frontier-Based Processing is Critical**:
- To maximize negative cache hits, we need to process nodes in reverse BFS order (by dependency distance from root)
- Nodes in frontier N will encounter nodes from frontier N-1, N-2, etc. during resolution
- These earlier frontier nodes are likely already in the failure cache, enabling early termination
- **Without frontier-based processing, cache hits will be minimal** because nodes are processed in arbitrary order

**Frontier Structure**:
- **Frontier 0**: Root node (already resolved, depth=0)
- **Frontier 1**: Direct dependents of root (nodes that directly depend on root)
- **Frontier 2**: Nodes that depend on frontier 1 nodes
- **Frontier N**: Nodes that depend on frontier N-1 nodes

**Implementation Options**:

#### Option A: Create New File `run_frontiers.py` (Recommended)
- **Pros**: 
  - Keeps `run.py` unchanged (backward compatibility)
  - Clean separation of concerns
  - Easier to test and maintain
- **Cons**: Code duplication (can be minimized by extracting shared logic)

#### Option B: Modify `run.py` to Support Both Modes
- **Pros**: Single entry point
- **Cons**: More complex code, potential for bugs

**Recommended Approach**: Create `run_frontiers.py` that implements frontier-based processing.

#### 5.1 Add Frontier Assignment Function

**File**: `pipstyle/run.py` (or new `pipstyle/run_frontiers.py`)

**Add function**:
```python
from collections import deque, defaultdict
from typing import Dict, List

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
    # In the subgraph, edge (src_id, dst_id) means src depends on dst
    # For reverse BFS, we want: which nodes depend on node X?
    reverse_graph: Dict[int, List[int]] = defaultdict(list)
    
    q = {mask_field: {"$bitsAllSet": [bit_index]}}
    proj = {"src_id": 1, "dst_id": 1}
    cur = subgraph_coll.find(q, proj, no_cursor_timeout=True).batch_size(batch_size)
    
    try:
        for e in tqdm(cur, desc=f"Building reverse graph (bit={bit_index})"):
            src_id = e.get("src_id")
            dst_id = e.get("dst_id")
            if src_id is not None and dst_id is not None:
                src_id = int(src_id)
                dst_id = int(dst_id)
                # src depends on dst, so in reverse graph: dst -> src
                if src_id in nodes and dst_id in nodes:
                    reverse_graph[dst_id].append(src_id)
    finally:
        try:
            cur.close()
        except Exception:
            pass
    
    # Perform reverse BFS from root
    frontier: Dict[int, int] = {}
    if root_id not in nodes:
        raise RuntimeError(f"Root node {root_id} not in subgraph nodes")
    
    frontier[root_id] = 0
    queue = deque([root_id])
    
    while queue:
        node = queue.popleft()
        current_frontier = frontier[node]
        # Find all nodes that depend on this node
        for dependent in reverse_graph.get(node, []):
            if dependent not in frontier:
                frontier[dependent] = current_frontier + 1
                queue.append(dependent)
    
    # Assign frontier -1 to nodes not reachable from root (shouldn't happen in connected subgraph)
    for node_id in nodes:
        if node_id not in frontier:
            frontier[node_id] = -1  # Or raise error if subgraph should be connected
    
    return frontier
```

#### 5.2 Group Nodes by Frontier

**File**: `pipstyle/run.py` (or new `pipstyle/run_frontiers.py`)

**Add function**:
```python
def group_nodes_by_frontier(
    nodes: Set[int],
    frontier_map: Dict[int, int],
) -> Dict[int, List[int]]:
    """
    Group nodes by frontier number.
    
    Returns:
        Dict[int, List[int]]: frontier_number -> sorted list of node_ids
    """
    frontiers: Dict[int, List[int]] = defaultdict(list)
    for node_id in nodes:
        frontier_num = frontier_map.get(node_id, -1)
        if frontier_num >= 0:  # Only include nodes reachable from root
            frontiers[frontier_num].append(node_id)
    
    # Sort nodes within each frontier for determinism
    for frontier_num in frontiers:
        frontiers[frontier_num].sort()
    
    return dict(frontiers)
```

#### 5.3 Modify Processing Loop to Use Frontiers

**File**: `pipstyle/run_frontiers.py` (new file, or modify `run.py`)

**Modify processing loop**:
```python
def run() -> None:
    args = parse_args()
    # ... existing setup code (load context, get root info, etc.) ...
    
    print("[subgraph] Collecting nodes ...")
    nodes = collect_subgraph_nodes_for_bit(
        subgraph_coll, bit_index, args.mask_field, args.subgraph_batch_size
    )
    print(f"[subgraph] {len(nodes):,} nodes for bit {bit_index}")
    
    # NEW: Assign frontiers using reverse BFS
    print("[frontiers] Assigning nodes to frontiers (reverse BFS) ...")
    frontier_map = assign_frontiers(
        subgraph_coll, root_id, nodes, bit_index, args.mask_field, args.subgraph_batch_size
    )
    frontiers = group_nodes_by_frontier(nodes, frontier_map)
    
    # Print frontier statistics
    max_frontier = max(frontiers.keys()) if frontiers else -1
    print(f"[frontiers] Assigned nodes to {max_frontier + 1} frontiers:")
    for fnum in sorted(frontiers.keys()):
        print(f"  Frontier {fnum}: {len(frontiers[fnum]):,} nodes")
    
    # ... existing code for output setup ...
    
    runner = ResolutionRunner(ctx, subgraph_nodes=nodes)  # Pass subgraph nodes for cache scope
    
    num_resolved = 0
    num_resolved_reached = 0
    num_resolved_not_reached = 0
    num_not_resolved = 0
    
    with open(csv_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["node_id", "resolved", "depth"])
        
        # NEW: Process nodes frontier by frontier
        for frontier_num in sorted(frontiers.keys()):
            frontier_nodes = frontiers[frontier_num]
            print(f"[frontiers] Processing frontier {frontier_num} ({len(frontier_nodes):,} nodes) ...")
            
            for node_id in tqdm(frontier_nodes, desc=f"Frontier {frontier_num}"):
                nt = ctx.node_time[node_id] if node_id < len(ctx.node_time) else None
                if nt is None:
                    writer.writerow([node_id, False, ""])
                    num_not_resolved += 1
                    continue
                
                t_cutoff = max(int(nt), root_time)
                try:
                    resolved, depth, tree = runner.resolve(
                        node_id=node_id,
                        root_node_id=root_id,
                        root_name_id=root_name_id,
                        time=t_cutoff,
                        debug=args.debug,
                    )
                except ResolverException:
                    resolved = False
                    depth = -1
                    tree = None
                
                writer.writerow([node_id, resolved, depth if depth >= 0 else ""])
                
                if resolved:
                    num_resolved += 1
                    if depth >= 0:
                        num_resolved_reached += 1
                    else:
                        num_resolved_not_reached += 1
                    if args.debug and tree is not None:
                        tree_path = os.path.join(trees_dir, f"{node_id}.json")
                        with open(tree_path, "w") as tf:
                            json.dump(tree, tf, indent=0)
                else:
                    num_not_resolved += 1
    
    # ... existing stats printing code ...
```

#### 5.4 Integration with Negative Cache

**How Frontier-Based Processing Maximizes Cache Hits**:

1. **Frontier 0 (Root)**: 
   - Root is **not** assumed to be pre-resolved; we explicitly resolve it first
   - We call `resolve(root_id, root_id, root_name_id, time=t_root)` where `t_root = int(ctx.node_time[root_id])`
   - If `root_id` fails at `t_root`, we update `failure_cache[root_id] = t_root`
   - This ensures any later attempt that encounters the root at time `t <= t_root` can fail fast via the negative cache

2. **Frontier 1 (Direct Dependents)**:
   - These nodes depend directly on root
   - During resolution, they may encounter root, whose success/failure (and any cached failure) is now known
   - We also cache failures for frontier 1 nodes in `failure_cache`

3. **Frontier 2**:
   - These nodes depend on frontier 1 nodes
   - During resolution, they encounter:
     - Frontier 1 nodes (likely already in `failure_cache` if they failed)
     - Root (already processed, and in `failure_cache` if it failed)
   - **Early termination**: If a frontier 1 node (or root) is in the failure cache with `t_cached >= current_time`, we skip it immediately

4. **Frontier N**:
   - Encounters nodes from frontiers N-1, N-2, ..., 0
   - **Maximum cache reuse**: All earlier frontiers are likely cached

**Expected Impact**:
- **Without frontiers**: ~10-20% cache hit rate (random encounters)
- **With frontiers**: ~40-60% cache hit rate (systematic reuse)

## Implementation Steps

### Step 1: Add Cache Infrastructure
1. **Modify `ResolutionRunner.__init__()`** in `pipstyle/entrypoint.py`
   - Add `_failure_cache: Dict[int, int] = {}`
   - Add `_subgraph_nodes: Optional[Set[int]]` parameter

2. **Add helper methods** in `ResolutionRunner`:
   - `_check_failure_cache(node_id, time) -> Optional[bool]`
   - `_update_failure_cache(node_id, time) -> None`

### Step 2: Integrate Early Termination in resolve()
1. **Modify `ResolutionRunner.resolve()`**:
   - Add cache check at the beginning (after computing time)
   - Add cache update in exception handlers (ResolutionImpossible, ResolutionTooDeep)
   - Do NOT update cache on success

### Step 3: Integrate Cache in DBProvider
1. **Modify `DBProvider.__init__()`**:
   - Add `failure_cache: Optional[Dict[int, int]]` parameter
   - Store as `self._failure_cache`

2. **Modify `DBProvider.find_matches()`**:
   - Add cache check before adding candidates to `valid` list
   - Skip candidates that are guaranteed to fail

3. **Modify `DBProvider.is_satisfied_by()`**:
   - Add cache check before edge existence check
   - Return False immediately if candidate is in cache

### Step 4: Wire Everything Together
1. **Modify `ResolutionRunner.resolve()`**:
   - Pass `self._failure_cache` to `DBProvider` constructor

2. **Modify `run()` in `pipstyle/run.py`**:
   - Pass `nodes` set to `ResolutionRunner` constructor

### Step 5: Implement Frontier-Based Processing (Prerequisite for Maximum Cache Hits)
1. **Create `pipstyle/run_frontiers.py`** (or modify `run.py`):
   - Add `assign_frontiers()` function to build reverse graph and perform reverse BFS
   - Add `group_nodes_by_frontier()` function to group nodes by frontier number
   - Modify processing loop to iterate over frontiers instead of sorted node list
   - Process nodes frontier-by-frontier (0, 1, 2, ...) to maximize cache hits

2. **Verify frontier assignment**:
   - Print frontier statistics (number of nodes per frontier)
   - Ensure root is in frontier 0
   - Verify all nodes are assigned to valid frontiers

## Code Changes Summary

### Files to Modify

1. **`pipstyle/entrypoint.py`**
   - **ADD**: `_failure_cache` and `_subgraph_nodes` to `ResolutionRunner.__init__()`
   - **ADD**: `_check_failure_cache()` method
   - **ADD**: `_update_failure_cache()` method
   - **MODIFY**: `ResolutionRunner.resolve()` - add cache check and update
   - **MODIFY**: `resolve_one()` - add `subgraph_nodes` parameter (optional)

2. **`pipstyle/provider.py`**
   - **MODIFY**: `DBProvider.__init__()` - add `failure_cache` parameter
   - **MODIFY**: `DBProvider.find_matches()` - add cache check before yielding candidates
   - **MODIFY**: `DBProvider.is_satisfied_by()` - add cache check before edge check

3. **`pipstyle/run.py`**
   - **MODIFY**: `run()` - pass `nodes` set to `ResolutionRunner` constructor
   - **ADD** (optional): `assign_frontiers()` function - build reverse graph and assign frontiers
   - **ADD** (optional): `group_nodes_by_frontier()` function - group nodes by frontier number

### Files to Create

1. **`pipstyle/run_frontiers.py`** (Recommended)
   - **CREATE**: New file implementing frontier-based node processing
   - **INCLUDE**: 
     - `assign_frontiers()` - reverse BFS to assign nodes to frontiers
     - `group_nodes_by_frontier()` - group nodes by frontier number
     - `run()` - modified processing loop that processes nodes frontier-by-frontier
   - **REUSE**: All existing functions from `run.py` (parse_args, load_root_from_meta, collect_subgraph_nodes_for_bit, etc.)
   - **ALTERNATIVE**: Can modify `run.py` directly instead of creating new file

## Testing Strategy

### Unit Tests
1. **Test cache check logic**:
   - Test `_check_failure_cache()` with various time scenarios
   - Test cache update logic (case i and ii)

2. **Test early termination**:
   - Verify that cached failures skip resolution
   - Verify that cache is checked in `find_matches()` and `is_satisfied_by()`

3. **Test cache scope**:
   - Verify that only subgraph nodes are cached
   - Verify that intermediate nodes are not cached

### Integration Tests
1. **End-to-end test**:
   - Run resolution on a small subgraph
   - Verify cache is populated correctly
   - Verify cache hits improve performance

2. **Correctness test**:
   - Verify that cached results match non-cached results
   - Verify determinism (same input = same output)

## Performance Considerations

### Memory Usage
- **Worst case**: O(nodes) entries in cache
- **Typical case**: Only failed nodes are cached (usually < 50% of nodes)
- **Memory per entry**: 2 integers (node_id: 4 bytes, time: 4 bytes) = 8 bytes per entry
- **Example**: 1M failed nodes = ~8MB memory

### Lookup Performance
- **O(1) dictionary lookup** for cache check
- **No sorting needed** - simple key-value lookup
- **Minimal overhead** - single dictionary access per check

### Expected Impact
- **40-60% reduction** in failed resolution attempts
- **Early termination** saves full resolution cost for cached failures
- **Candidate pruning** reduces exploration in `find_matches()` and `is_satisfied_by()`

## Edge Cases and Error Handling

### Edge Cases
1. **Empty cache**: Handle gracefully (return None, proceed normally)
2. **Cache miss**: Proceed with normal resolution
3. **Time boundary**: Handle `time <= cached_time` correctly
4. **Subgraph nodes**: Only cache nodes explicitly in subgraph

### Error Handling
- Cache operations should never raise exceptions
- If cache check fails, fall back to normal resolution
- Cache updates should be atomic (simple dict assignment)

## Migration Path

### Phase 0: Frontier-Based Processing (Foundation - Do First)
1. **Create `run_frontiers.py`** (or modify `run.py`):
   - Implement `assign_frontiers()` to build reverse graph and perform reverse BFS
   - Implement `group_nodes_by_frontier()` to group nodes by frontier
   - Modify processing loop to process nodes frontier-by-frontier
2. **Verify correctness**: Ensure nodes are processed in correct order (frontier 0, 1, 2, ...)
3. **Test without cache**: Verify that frontier-based processing produces same results as sorted processing

**Note**: Frontier-based processing is a prerequisite for maximizing cache hits. Without it, cache effectiveness will be minimal (~10-20% hit rate). With it, cache effectiveness increases significantly (~40-60% hit rate).

### Phase 1: Basic Cache Implementation
1. Add cache infrastructure to `ResolutionRunner`
2. Add cache check in `resolve()` for early termination
3. Add cache update on failure
4. Pass `nodes` set to `ResolutionRunner` for cache scope

### Phase 2: Candidate Pruning
1. Pass cache to `DBProvider`
2. Add cache checks in `find_matches()` and `is_satisfied_by()`

### Phase 3: Optimization
1. Add cache statistics/monitoring
2. Tune cache scope (if needed)
3. Add cache persistence (optional)

## Monitoring and Debugging

### Cache Statistics
Add optional statistics tracking:
```python
self._cache_stats = {
    "hits": 0,  # Cache hits (early termination)
    "misses": 0,  # Cache misses (not in cache)
    "updates": 0,  # Cache updates
    "size": 0,  # Current cache size
}
```

### Debug Mode
- Add `--debug-cache` flag to print cache statistics
- Log cache hits/misses for analysis
- Verify cache correctness with assertions

## Future Enhancements

1. **Cache persistence**: Save cache to disk for reuse across runs
2. **Cache warming**: Pre-populate cache with known failures
3. **Cache size limits**: Add LRU eviction if memory becomes an issue
4. **Cache sharing**: Share cache across multiple ResolutionRunner instances
