# Differences Between pipstyle and Original pip Resolver

This document tracks differences between our `pipstyle` implementation and pip's original resolvelib-based resolver to ensure we don't unnecessarily deviate from pip's logic.

## Found Differences

### 1. `max_rounds` Default Value ❌ **FIXED**

**Original pip** (`src/pip/_internal/resolution/resolvelib/resolver.py:98-100`):
```python
limit_how_complex_resolution_can_be = 200000
result = self._result = resolver.resolve(
    collected.requirements, max_rounds=limit_how_complex_resolution_can_be
)
```

**pipstyle (before fix)** (`pipstyle/entrypoint.py`):
```python
max_rounds: int = 100,  # ❌ WRONG - too restrictive
```

**pipstyle (after fix)**:
```python
max_rounds: int = 200_000,  # ✅ Now matches pip
```

**Impact**: With `max_rounds=100`, many nodes that could be resolved were incorrectly marked as `ResolutionTooDeep` failures. This would have significantly affected results, especially for complex dependency graphs like pandas.

**Status**: ✅ **FIXED** - Now defaults to 200,000 to match pip.

---

## Verified Matches

### Resolver Construction
- ✅ Both create `Resolver(provider, reporter)` with just provider and reporter
- ✅ Both call `resolver.resolve(requirements, max_rounds=...)` with explicit max_rounds

### Reporter
- **pip**: Uses `PipReporter` (or `PipDebuggingReporter` if `PIP_RESOLVER_DEBUG` env var is set)
- **pipstyle**: Uses `BaseReporter` (minimal implementation)
- **Note**: This is acceptable - `BaseReporter` is the base class that `PipReporter` extends. Our implementation doesn't need the extra logging/reporting features.

### Exception Handling
- ✅ Both catch `ResolutionImpossible` and `ResolutionTooDeep`
- ✅ Both treat these as failures (pip raises `ResolutionTooDeepError`, we return `False, -1, None`)

### Optimistic Backjumping
- ✅ Both use the same resolvelib code with `_OPTIMISTIC_BACKJUMPING_RATIO = 0.1`
- ✅ This is built into the copied `Resolution` class, no changes needed

---

## Why Was max_rounds Set to 100?

The resolvelib library itself has `max_rounds: int = 100` as the default parameter in the method signature (`pipstyle/resolvelib/resolvers/resolution.py:574`). However, **pip explicitly overrides this** by passing `200000` when calling `resolver.resolve()`.

**Mistake**: When creating `pipstyle/entrypoint.py`, the default was set to match the library default (100) instead of matching pip's actual usage (200000).

**Lesson**: Always check how pip actually uses the library, not just the library's default parameters.

---

## Action Items

1. ✅ **DONE**: Update `max_rounds` default from 100 to 200,000
2. ✅ **DONE**: Update documentation to reflect correct default
3. ⚠️ **RECOMMENDATION**: Re-run any previous analyses that used `max_rounds=100` to get correct results

---

## Future Checks

When modifying pipstyle code, always verify:
1. Does this match how pip uses resolvelib?
2. Are we using the same parameter values as pip?
3. Are we catching/handling exceptions the same way?
4. Are we using the same resolver configuration?
