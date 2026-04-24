# Cycle Detection and Handling in pipstyle Resolution Logic

## Executive Summary

The pipstyle resolution logic uses **resolvelib's backtracking-based resolver**, which does **not explicitly detect cycles**. Instead, cycles are handled **implicitly** through state management and a safety mechanism (`max_rounds` limit) that prevents infinite loops. This document provides a comprehensive assessment of how cycles are identified (or not) and handled in the resolution process.

---

## 1. Architecture Overview

### 1.1 Resolution Flow

```
ResolutionRunner.resolve()
  └─> Resolver.resolve(requirements, max_rounds=200_000)
      └─> Resolution.resolve(requirements, max_rounds)
          └─> Iterative pinning rounds (up to max_rounds)
              ├─> Pin candidate for unsatisfied requirement
              ├─> Add candidate's dependencies to criteria
              ├─> Check if all criteria satisfied
              └─> Backtrack on conflicts
```

### 1.2 Key Components

- **`Resolution`** (`pipstyle/resolvelib/resolvers/resolution.py`): Core resolution state machine
- **`DBProvider`** (`pipstyle/provider.py`): Provides candidates and dependencies from database
- **`ResolutionRunner`** (`pipstyle/entrypoint.py`): Entry point that wraps resolver with caching

---

## 2. Cycle Detection Mechanisms

### 2.1 **No Explicit Cycle Detection**

The resolvelib resolver **does not explicitly detect cycles** in the dependency graph. There is no cycle detection algorithm (e.g., DFS with visited tracking, Tarjan's algorithm) in the resolution logic.

**Evidence:**
- No cycle detection code in `Resolution.resolve()`
- No `visited` or `in_stack` tracking during resolution
- No cycle-specific exceptions (except `ResolutionTooDeep`, which is generic)

### 2.2 **Implicit Cycle Handling Through State Management**

Cycles are handled **implicitly** through the resolver's state management:

#### 2.2.1 State Mapping (`state.mapping`)

The resolver maintains a `mapping: dict[KT, CT]` that tracks **pinned candidates** (one per identifier/name_id). When a requirement is encountered:

```python
# From resolution.py:198-208
def _is_current_pin_satisfying(self, name: KT, criterion: Criterion[RT, CT]) -> bool:
    try:
        current_pin = self.state.mapping[name]  # Already pinned?
    except KeyError:
        return False
    return all(
        self._p.is_satisfied_by(requirement=r, candidate=current_pin)
        for r in criterion.iter_requirement()
    )
```

**How this handles cycles:**
- If package `A` depends on `B`, and `B` depends on `A`, the resolver will:
  1. Pin `A` → add `B` to criteria
  2. Pin `B` → add `A` to criteria
  3. Check if current pin of `A` satisfies `A`'s requirements → **Yes, it's already pinned**
  4. Resolution completes successfully

**Key insight:** Cycles are **not problematic** if the already-pinned candidates satisfy the cyclic requirements.

#### 2.2.2 Criteria Tracking

The resolver tracks `criteria: dict[KT, Criterion[RT, CT]]`, which contains:
- **Candidates**: Available versions for each requirement
- **Information**: Requirements and their parents (dependency chain)
- **Incompatibilities**: Candidates that have been tried and failed

When a cycle exists, the criteria system ensures that:
- Multiple parents can contribute requirements for the same identifier
- The resolver checks if the current pin satisfies **all** requirements from all parents

---

## 3. Cycle-Induced Failures

### 3.1 **ResolutionTooDeep Exception**

When the resolver exhausts `max_rounds` without finding a solution or exhausting backtracking, it raises `ResolutionTooDeep`:

```python
# From resolution.py:563
raise ResolutionTooDeep(max_rounds)
```

**When this occurs:**
- After `max_rounds` iterations (default: 200,000 in pipstyle)
- The resolver is **still exploring** the search space (hasn't proven impossibility)
- **Different from ResolutionImpossible**: backtracking hasn't been exhausted, but the resolver is taking too long

**Common causes:**
1. **Cycles with large search space** - cycles multiply the number of combinations to try
2. **Deep dependency trees** - many packages with many versions
3. **Complex constraint interactions** - many interdependent version requirements
4. **Not necessarily cycles** - can occur without any cycles present

**Key distinction:**
- **ResolutionImpossible**: "I've proven no solution exists" (backtracking exhausted)
- **ResolutionTooDeep**: "I'm still searching but taking too long" (max_rounds hit)

**Handling in pipstyle:**
```python
# From entrypoint.py:249-256
except ResolutionTooDeep:
    stats["rounds"] = reporter.rounds
    stats["conflicts"] = reporter.conflicts
    stats["cache_hits"] = cache_hit_counter.count
    stats["failure_reason"] = "too_deep"
    self._update_failure_cache(node_id, time)
    return False, -1, None, stats
```

### 3.2 **ResolutionImpossible Exception**

If conflicts cannot be resolved through backtracking, the resolver raises `ResolutionImpossible`:

```python
# From resolution.py:545
raise ResolutionImpossible(self.state.backtrack_causes)
```

**When this occurs:**
- **All backtracking options are exhausted** (no more states to backtrack to)
- **Before `max_rounds` is reached** - the resolver gives up because it has proven no solution exists
- All candidates for requirements have been tried and failed
- Backtracking cannot find a valid solution

**Key points:**
- **Conflicts are tracked** during resolution (via `reporter.conflicts`)
- **Many conflicts can occur** and still result in success if backtracking finds a solution
- **ResolutionImpossible** only occurs when backtracking **exhausts all possibilities**
- **May be caused by cycles**, but also by other constraint conflicts (version incompatibilities, Python version conflicts, etc.)

**Example scenario:**
- Package A requires B>=2.0
- Package B requires A>=3.0  
- But A 3.0 doesn't exist or is incompatible with B 2.0
- After trying all combinations, backtracking exhausts all options → `ResolutionImpossible`

---

## 4. Cycle Detection in Related Systems

### 4.1 **Dependency Groups (Not in pipstyle)**

The main pip codebase has explicit cycle detection for **dependency groups** (not package dependencies). This is a **completely separate feature** from package dependency resolution.

#### 4.1.1 What Dependency Groups Are

Dependency groups are a feature in pip that allows users to define named groups of dependencies in `pyproject.toml`:

```toml
[dependency-groups]
dev = ["pytest", "black"]
test = ["pytest"]
docs = ["sphinx"]
all = [
    {"include-group": "dev"},
    {"include-group": "test"},
    {"include-group": "docs"}
]
```

Groups can include other groups using `{"include-group": "other-group"}` syntax.

#### 4.1.2 Cycle Detection in Dependency Groups

The `DependencyGroupResolver` class (`src/pip/_vendor/dependency_groups/_implementation.py`) explicitly detects cycles when groups include each other:

```python
# From src/pip/_vendor/dependency_groups/_implementation.py:156-183
def _resolve(self, group: str, requested_group: str) -> tuple[Requirement, ...]:
    # ... 
    elif isinstance(item, DependencyGroupInclude):
        include_group = _normalize_name(item.include_group)
        # Cycle detection: check if include_group is in ancestors
        if include_group in self._include_graph_ancestors.get(group, ()):
            raise CyclicDependencyError(
                requested_group, group, item.include_group
            )
        # Track ancestors for cycle detection
        self._include_graph_ancestors[include_group] = (
            *self._include_graph_ancestors.get(group, ()),
            group,
        )
        resolved_group.extend(self._resolve(include_group, requested_group))
```

**How it works:**
- Maintains `_include_graph_ancestors: dict[str, tuple[str, ...]]` to track the chain of group inclusions
- When resolving group `A` that includes group `B`, checks if `B` is in `A`'s ancestors
- If `B` → `A` → `B` (cycle detected), raises `CyclicDependencyError`
- Uses recursive resolution with ancestor tracking (similar to DFS cycle detection)

**Example cycle:**
```toml
[dependency-groups]
group-a = [{"include-group": "group-b"}]
group-b = [{"include-group": "group-a"}]  # Cycle!
```

#### 4.1.3 Relationship to Package Dependency Resolution

**Important distinction:**
- **Dependency groups** are a **pre-processing step** that expands groups into flat requirement lists
- This happens **before** package dependency resolution
- The cycle detection is for **group inclusion cycles**, not package dependency cycles
- Once groups are expanded to requirements, the normal resolvelib resolver handles package dependencies

**Flow in pip:**
```
CLI: --group dev
  └─> parse_dependency_groups()  [Cycle detection here for groups]
      └─> DependencyGroupResolver.resolve("dev")
          └─> Returns: ["pytest", "black", ...]  [Flat list]
              └─> Passed to package resolver (resolvelib)
                  └─> Package dependency resolution [No explicit cycle detection]
```

#### 4.1.4 Why This Doesn't Apply to pipstyle

**pipstyle does NOT use dependency groups:**
- No dependency group parsing or resolution
- No `DependencyGroupResolver` usage
- No `CyclicDependencyError` handling
- pipstyle only handles **package dependency resolution** (what happens after groups are expanded)

**Evidence:**
- No imports of `dependency_groups` in pipstyle code
- No `CyclicDependencyError` references in pipstyle
- pipstyle works directly with package requirements, not group definitions

**Conclusion:** The cycle detection in `src/pip/_vendor/dependency_groups/_implementation.py` is **completely separate** from the package dependency resolution cycle handling discussed in this document. It's a different problem (group inclusion cycles vs. package dependency cycles) solved at a different layer (pre-processing vs. resolution).

### 4.2 **Topological Weighting (Not in pipstyle)**

The main pip resolver has a `get_topological_weights()` function that detects cycles during **post-resolution graph analysis** (for determining installation order):

```python
# From src/pip/_internal/resolution/resolvelib/resolver.py:218-276
def get_topological_weights(
    graph: DirectedGraph[str | None], requirement_keys: set[str]
) -> dict[str | None, int]:
    """Assign weights to each node based on how "deep" they are.
    
    Cycles in the graph result would result in node being revisited while also
    being on its own path. In this case, take no action. This helps ensure we
    don't get stuck in a cycle.
    """
    path: set[str | None] = set()
    weights: dict[str | None, list[int]] = {}
    
    def visit(node: str | None) -> None:
        if node in path:
            # We hit a cycle, so we'll break it here.
            return
        # ... continue traversal
        path.add(node)
        for child in graph.iter_children(node):
            visit(child)
        path.remove(node)
```

**How it works:**
- Uses DFS with `path` set to track current traversal path
- When a node is encountered that's already in `path`, a cycle is detected
- The cycle is "broken" by simply returning (not traversing further)
- This is used to assign installation order weights, not for resolution

**Purpose:**
- **Post-resolution**: Runs **after** resolution succeeds
- **Installation ordering**: Determines which packages to install first
- **Cycle breaking**: Breaks cycles at arbitrary points for ordering purposes
- **Not for resolution**: Does not affect whether resolution succeeds or fails

**Note:** This is **not used in pipstyle** - pipstyle doesn't need installation ordering, only resolution results (success/failure, depth, dependency tree).

---

## 5. Assessment of Current Approach

### 5.1 **Strengths**

1. **Handles Satisfiable Cycles Automatically**
   - Cycles that can be satisfied with already-pinned candidates are resolved naturally
   - No special-case logic needed
   - Efficient: O(1) check via `_is_current_pin_satisfying()`

2. **Prevents Infinite Loops**
   - `max_rounds` limit (200,000) prevents infinite resolution
   - Fails gracefully with `ResolutionTooDeep`

3. **Works with Complex Dependency Graphs**
   - Handles multiple cycles simultaneously
   - Works with cycles involving multiple packages

### 5.2 **Weaknesses**

1. **No Explicit Cycle Detection**
   - Cannot distinguish between cycles and other causes of deep resolution
   - `ResolutionTooDeep` is a generic failure reason
   - Difficult to diagnose cycle-specific issues

2. **No Cycle Reporting**
   - When a cycle causes failure, the error doesn't identify the cycle
   - No information about which packages form the cycle
   - Makes debugging difficult

3. **Potential Performance Issues**
   - Cycles that cause backtracking may require many rounds
   - No early detection to short-circuit resolution
   - May waste computation on unsatisfiable cycles

4. **Ambiguous Failure Reasons**
   - `ResolutionTooDeep` doesn't guarantee a cycle exists
   - Could be caused by:
     - Deep dependency trees (no cycles)
     - Complex constraint conflicts (no cycles)
     - Actual cycles
   - `ResolutionImpossible` also doesn't distinguish cycle causes

### 5.3 **Comparison with Explicit Cycle Detection**

**Explicit cycle detection** (not implemented) would:
- Use DFS with visited tracking to detect cycles early
- Report specific cycles in error messages
- Potentially short-circuit resolution for unsatisfiable cycles
- Provide better diagnostics

**Trade-offs:**
- **Pros:** Better diagnostics, earlier failure detection
- **Cons:** Additional complexity, may not be necessary if cycles are usually satisfiable

---

## 6. Cycle Handling in Practice

### 6.1 **Satisfiable Cycles (Common Case)**

**Example:** Package `A` v1.0 depends on `B` v1.0, and `B` v1.0 depends on `A` v1.0.

**Resolution flow:**
1. Pin `A` v1.0 → add requirement for `B` v1.0
2. Pin `B` v1.0 → add requirement for `A` v1.0
3. Check if `A` v1.0 (already pinned) satisfies requirement for `A` v1.0 → **Yes**
4. Resolution succeeds

**Result:** Cycle handled implicitly, no special logic needed.

### 6.2 **Unsatisfiable Cycles (Failure Case - ResolutionImpossible)**

**Example:** Package `A` v1.0 depends on `B` v1.0, `B` v1.0 depends on `A` v2.0, but `A` v2.0 doesn't exist or is incompatible.

**Resolution flow:**
1. Pin `A` v1.0 → add requirement for `B` v1.0
2. Pin `B` v1.0 → add requirement for `A` v2.0
3. Try to pin `A` v2.0 → fails (doesn't exist or incompatible)
4. Backtrack: try other candidates for `B` v1.0 → none work
5. Backtrack: try other candidates for `A` v1.0 → none work
6. All backtracking options exhausted → raises `ResolutionImpossible`

**Result:** Cycle causes failure via `ResolutionImpossible` (backtracking exhausted), but error doesn't identify it as a cycle.

### 6.3 **Cycles Causing ResolutionTooDeep**

**Example:** Complex cycle with many compatible versions requiring extensive search.

**Scenario:** Packages `A`, `B`, `C` form a cycle where:
- `A` has versions: 1.0, 1.1, 1.2, 2.0, 2.1
- `B` has versions: 1.0, 1.1, 2.0, 2.1, 2.2
- `C` has versions: 1.0, 1.1, 1.2, 2.0, 2.1
- `A` 1.x depends on `B` 1.x, `A` 2.x depends on `B` 2.x
- `B` 1.x depends on `C` 1.x, `B` 2.x depends on `C` 2.x
- `C` 1.x depends on `A` 1.x, `C` 2.x depends on `A` 2.x
- Additionally, there are many other packages in the dependency tree that also have version conflicts

**Resolution flow:**
1. Resolver starts pinning packages, encounters the cycle
2. The cycle itself is satisfiable (e.g., A 1.0 → B 1.0 → C 1.0 → A 1.0 ✓)
3. BUT: Other parts of the dependency tree create conflicts
4. Resolver backtracks, tries different versions in the cycle
5. Each backtrack requires exploring many combinations:
   - Try A 1.0, B 1.0, C 1.0 → conflict elsewhere → backtrack
   - Try A 1.1, B 1.1, C 1.1 → conflict elsewhere → backtrack
   - Try A 2.0, B 2.0, C 2.0 → conflict elsewhere → backtrack
   - ... (many more combinations)
6. The cycle multiplies the search space: each version choice in the cycle affects the rest
7. Resolver keeps trying combinations for many rounds
8. After 200,000 rounds, still no solution found and backtracking not exhausted → `ResolutionTooDeep`

**Why ResolutionTooDeep (not ResolutionImpossible):**
- The resolver hasn't proven no solution exists
- It's still exploring the search space
- The cycle creates exponential combinations to try
- `max_rounds` limit is hit before exhausting all possibilities

**Another example - Cycle with deep dependency chains:**

**Scenario:** 
- `A` → `B` → `C` → `A` (3-package cycle)
- Each package has 10+ versions
- Each version has different dependency requirements
- The cycle creates a situation where:
  - Resolver tries A v1 → B v1 → C v1 → back to A (cycle detected implicitly)
  - But A v1 might conflict with something else in the tree
  - Resolver backtracks: tries A v2 → B v2 → C v2 → back to A
  - This continues for many versions
  - Each backtrack through the cycle requires many rounds
  - Eventually hits `max_rounds` before finding solution or exhausting options

**Key characteristics of cycles causing ResolutionTooDeep:**
1. **Cycle is satisfiable** (not inherently impossible)
2. **Large search space** - many versions in the cycle × many other dependencies
3. **Exponential combinations** - cycle multiplies the number of paths to explore
4. **Resolver keeps trying** - hasn't proven impossibility, just taking too long
5. **max_rounds exhausted** - safety limit hit before resolution completes

### 6.3 **Complex Cycles (Multiple Packages)**

**Example:** `A` → `B` → `C` → `A` (3-package cycle)

**Resolution flow:**
- Similar to 2-package cycle, but with more intermediate steps
- If all versions are compatible, resolves successfully
- If any version conflict exists, may require extensive backtracking

---

## 7. Recommendations

### 7.1 **Short-term (No Code Changes)**

1. **Documentation**
   - ✅ This document provides comprehensive assessment
   - Document that `ResolutionTooDeep` may indicate cycles but is not cycle-specific

2. **Monitoring**
   - Track `failure_reason="too_deep"` in statistics
   - Analyze whether these are actually cycles or deep trees

### 7.2 **Medium-term (Optional Enhancements)**

1. **Cycle Detection for Diagnostics**
   - Add optional cycle detection in `_build_result()` to identify cycles in final graph
   - Report cycles in debug mode or when `ResolutionTooDeep` occurs
   - **Implementation:** Use DFS to detect cycles in `result.graph`

2. **Early Cycle Detection**
   - Detect cycles during resolution (when a requirement's parent chain forms a cycle)
   - Short-circuit resolution for obviously unsatisfiable cycles
   - **Trade-off:** May add overhead for common case

3. **Better Error Messages**
   - When `ResolutionTooDeep` occurs, attempt to identify if a cycle exists
   - Include cycle information in error message if detected
   - **Implementation:** Post-resolution cycle detection in exception handler

### 7.3 **Long-term (Research)**

1. **Cycle-Aware Resolution**
   - Research whether explicit cycle detection improves performance
   - Benchmark satisfiable vs. unsatisfiable cycles
   - Determine if early detection is worth the overhead

2. **Cycle Statistics**
   - Track cycle frequency in real-world dependency graphs
   - Analyze whether cycles are usually satisfiable or not
   - Use data to inform design decisions

---

## 8. Code References

### 8.1 **Key Files**

- **`pipstyle/resolvelib/resolvers/resolution.py`**: Core resolution logic
  - `Resolution.resolve()`: Main resolution loop (lines 421-563)
  - `_is_current_pin_satisfying()`: Implicit cycle handling (lines 198-208)
  - `_backjump()`: Backtracking logic (lines 308-413)

- **`pipstyle/entrypoint.py`**: Entry point and exception handling
  - `ResolutionRunner.resolve()`: Wraps resolver, handles exceptions (lines 171-263)
  - `ResolutionTooDeep` handling (lines 249-256)

- **`pipstyle/provider.py`**: Candidate and dependency provider
  - `get_dependencies()`: Returns dependencies (lines 178-180)
  - No cycle detection here

### 8.2 **Exception Definitions**

- **`pipstyle/resolvelib/resolvers/exceptions.py`**:
  - `ResolutionTooDeep`: Raised when max_rounds exceeded (lines 54-57)
  - `ResolutionImpossible`: Raised when no solution exists (lines 47-51)

### 8.3 **Configuration**

- **`max_rounds` default**: 200,000 (set in `entrypoint.py:178`)
- Matches pip's `limit_how_complex_resolution_can_be` constant

---

## 9. Conclusion

The pipstyle resolution logic **does not explicitly detect cycles**, but handles them **implicitly** through state management. This approach:

- ✅ **Works well** for satisfiable cycles (common case)
- ⚠️ **Fails gracefully** for unsatisfiable cycles (via `ResolutionTooDeep`)
- ❌ **Lacks diagnostics** for cycle-specific issues

The current approach is **pragmatic and efficient** for the common case, but could benefit from **optional cycle detection for diagnostics** when failures occur. The lack of explicit cycle detection is **not a bug** - it's a design choice that prioritizes efficiency and simplicity over detailed diagnostics.

---

## 10. Related Documentation

- **`markdowns/optimization_plan.md`**: Caching and optimization strategies
- **`markdowns/negative_cache_implementation.md`**: Failure caching (includes `ResolutionTooDeep` handling)
- **`markdowns/pipstyle_vs_pip_differences.md`**: Comparison with main pip resolver
- **`markdowns/instrumentation.md`**: Statistics and failure tracking

---

**Last Updated:** 2024
**Author:** Assessment based on codebase analysis
