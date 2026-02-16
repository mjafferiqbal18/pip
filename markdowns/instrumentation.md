# Resolution Instrumentation Plan

## Goals

Track per-node metrics to understand:
1. **Failure breakdown**: `ResolutionImpossible` vs `ResolutionTooDeep` vs success (with/without root reached)
2. **Performance distribution**: rounds, conflicts, cache hits per node
3. **Cache effectiveness**: How many nodes were skipped via negative cache

## Metrics to Track

### Per-Node Statistics

| Metric | Description | Type |
|--------|-------------|------|
| `failure_reason` | Why resolution failed or succeeded | `"success"`, `"impossible"`, `"too_deep"`, `"cache_hit"`, `"no_timestamp"`, `"no_name_id"` |
| `rounds` | Number of resolution rounds executed | `int` |
| `conflicts` | Number of conflict resolution attempts (backjumps) | `int` |
| `cache_hits` | Number of negative cache hits during resolution | `int` |
| `resolved` | Whether resolution succeeded | `bool` |
| `depth` | Depth to root (-1 if not reached) | `int` |

### Failure Reason Values

- **`"success"`**: Resolution succeeded (regardless of depth)
- **`"impossible"`**: `ResolutionImpossible` - true conflicts, no valid resolution exists
- **`"too_deep"`**: `ResolutionTooDeep` - hit `max_rounds` limit
- **`"cache_hit"`**: Early termination via negative cache (before starting resolution)
- **`"no_timestamp"`**: Node has no timestamp in `node_time`
- **`"no_name_id"`**: Node has no `name_id` mapping

## Implementation

### 1. ProfilingReporter Class

**File**: `pipstyle/entrypoint.py`

```python
class ProfilingReporter(BaseReporter[Requirement, Candidate, int]):
    def __init__(self):
        self.rounds: int = 0
        self.conflicts: int = 0
    
    def starting_round(self, index: int):
        self.rounds = index + 1  # 0-based index -> 1-based count
    
    def resolving_conflicts(self, causes):
        self.conflicts += 1
```

### 2. Cache Hit Counter

**File**: `pipstyle/entrypoint.py`

```python
class CacheHitCounter:
    def __init__(self):
        self.count: int = 0
    
    def increment(self):
        self.count += 1
```

### 3. Modify ResolutionRunner.resolve()

**Changes**:
- Use `ProfilingReporter` instead of `BaseReporter`
- Create `CacheHitCounter` at start of `resolve()`
- Track cache hits in:
  - `_check_failure_cache()` - early termination
  - `DBProvider.find_matches()` - candidate filtering
  - `DBProvider.is_satisfied_by()` - candidate rejection
- Return stats dict: `(resolved, depth, tree, stats)`

### 4. Modify DBProvider

**Changes**:
- Add `cache_hit_counter: Optional[CacheHitCounter]` parameter to `__init__`
- Increment counter in `find_matches()` when skipping cached candidates
- Increment counter in `is_satisfied_by()` when rejecting cached candidates

### 5. Update CSV Output

**Files**: `pipstyle/run.py`, `pipstyle/run_frontiers.py`

**New CSV columns**:
```python
["node_id", "resolved", "depth", 
 "failure_reason", "rounds", "conflicts", "cache_hits"]
```

## Analysis Queries

After running, analyze with:

```python
import pandas as pd

df = pd.read_csv("output/subgraph_frontiers.csv")

# Failure breakdown
print(df.failure_reason.value_counts())

# Round distribution
print(df.rounds.describe())
print(df[df.resolved == True].rounds.describe())
print(df[df.resolved == False].rounds.describe())

# Conflict distribution
print(df.conflicts.describe())

# Cache effectiveness
cache_hit_nodes = df[df.failure_reason == "cache_hit"]
print(f"Cache hits: {len(cache_hit_nodes)} ({len(cache_hit_nodes)/len(df)*100:.1f}%)")

# Cache hits during resolution (not early termination)
print(df[df.resolved == True].cache_hits.describe())
print(df[df.resolved == False].cache_hits.describe())

# Correlation: rounds vs conflicts
print(df[['rounds', 'conflicts']].corr())

# Success breakdown
success = df[df.resolved == True]
print(f"Success with root reached (depth >= 0): {len(success[success.depth >= 0])}")
print(f"Success without root reached (depth == -1): {len(success[success.depth == -1])}")
```

## Expected Insights

1. **If most failures are `"too_deep"`**: Lower `max_rounds` might help throughput
2. **If most failures are `"impossible"`**: Conflicts are the real issue, not complexity
3. **If rounds distribution has long tail**: A few nodes dominate time
4. **If cache_hits is high**: Negative cache is working well
5. **If conflicts >> rounds**: Many backjumps, complex dependency graphs
