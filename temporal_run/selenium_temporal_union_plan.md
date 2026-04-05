# Selenium Temporal Union Resolution Plan

## Goal

Build a new script (modeled after `pipstyle/run_across_subgraphs.py`) that:

1. Takes one subgraph (example: `selenium_subgraph`) and a list of root bit indices.
2. Loads node sets for all provided bits (no frontier-by-frontier requirement).
3. Unions package names across those node sets.
4. For each package `A`, evaluates all `A` versions in-subgraph and out-of-subgraph over time.
5. Writes a temporal CSV with one row per package, where each row stores the sorted tuple list for that package.

---

## Proposed Script

- Path: `pipstyle/run_temporal_union.py`
- Primary style: follow `run_across_subgraphs.py` argument patterns, context loading, resolver invocation, and CSV output discipline.

---

## Inputs

- `--subgraph` (required): collection name, e.g. `selenium_subgraph`
- `--root-bit-indices` (required, `nargs='+'`): bit indices to include
- DB args (same defaults as existing scripts):
  - `--mongo-uri`
  - `--pypi-db`
  - `--frontiers-db` (default `frontiers`; used to load per-bit node sets before falling back to edge streaming)
  - `--subgraphs-db`
- frontiers naming (same as `run_across_subgraphs`):
  - `--frontiers-collection` optional base; per-bit collection is `<base>_<bit>` if set, else `<subgraph>_<bit>_frontiers`
- meta/bit filtering args:
  - `--meta-coll` (default `<subgraph>__meta`)
  - `--mask-field` (default `roots_bits`)
  - `--subgraph-batch-size`
- output args:
  - `--output-dir`
  - `--output-file` (default `<subgraph>_temporal_union.csv`)
- resolver args (reuse existing names/defaults where possible):
  - `--preference-strategy`
  - `--intersection-strategy`
  - `--max-rounds`
  - `--max-rss-delta-gb`
  - `--memory-grace-seconds`
  - `--memory-poll-interval-seconds`
- cache args:
  - `--chunk-cache-cap`
  - `--chunk-large-cache-cap`
  - `--header-cache-cap`
  - `--chunk-cache-size-threshold`
  - `--edge-struct-cache-cap`
  - `--cache-intersections`
  - `--identifier-struct-cache-cap`
  - `--enable-negative-cache` (flag; default disabled)

---

## Required Collection Loads

Load the same core graph collections used by `run_frontiers` (through the same context-loading path), specifically:

- `global_graph_name_ids`
- `global_graph_node_ids`
- `global_graph_requires_python_with_timestamps`
- `global_graph_adj_deps`

Usage expectations in this script:

- `global_graph_name_ids` + `global_graph_node_ids`:
  - map `node_id -> package name` and group versions by package. 
- `global_graph_requires_python_with_timestamps`:
  - get version timestamps (`time(node_id)`) for sorting and `t` computations.
- `global_graph_adj_deps`:
  - resolver dependency expansion during `resolve(node, root, t)`.

Implementation note:

- Do not create a custom loader path for these; reuse the existing `load_context(...)`/`ResolutionContext` flow so behavior stays consistent with `run_frontiers` and `run_across_subgraphs`.

---

## Core Data Structures

1. `bit_nodes: Dict[int, Set[int]]`
   - all node_ids present in each selected bit.
2. `bit_root_info: Dict[int, Tuple[root_id, root_time]]`
   - from meta + `ctx.node_time`.
3. `node_to_bits: Dict[int, Set[int]]`
   - inverse index used to compute all `(t, bit)` tuples for each node/version. Root `node_id` for a bit is fixed by meta (`load_root_from_meta` per bit), so storing `root` in the tuple is redundant with `bit`.
4. `name_to_union_nodes: Dict[str, Set[int]]`
   - package name -> node_ids that are in the unioned subgraph node set.
5. `name_to_all_nodes: Dict[str, Set[int]]`
   - package name -> all node_ids in DB (`global_graph_node_ids` via context arrays).
6. `temporal_rows: List[Dict[str, Any]]`
   - one row per package, each row containing serialized sorted tuples.

---

## Step-by-Step Algorithm

### 1) Load context and selected subgraph bits

1. Parse args; sort bits descending (deterministic).
2. Load `ResolutionContext` via `load_context(...)`.
3. For each bit:
   - Read root info from meta (`load_root_from_meta` reuse).
   - **Node set (no frontier ordering needed):** try `load_frontiers_with_fallback` for the per-bit frontiers collection (frontiers DB, then `pypi_dump`); take all keys from the frontier map as node_ids. If load fails or collection missing, fall back to `collect_subgraph_nodes_for_bit` (stream subgraph edges).
   - Ensure root node is in the bit node set.
   - Record `root_time = int(ctx.node_time[root_id])` (error if missing).
   - Fill `node_to_bits[node_id].add(bit)`.

### 2) Build package union

1. Union all selected bit node sets into `union_nodes`.
2. For each `node_id` in `union_nodes`:
   - map `node_id -> name_id` (`ctx.node_name_id[node_id]`)
   - map `name_id -> canonical package name` (`ctx.name_id_to_name[name_id]`)
   - append `node_id` to `name_to_union_nodes[name]`.
3. Build `name_to_all_nodes` once by scanning all node_ids in context arrays:
   - `node_id -> name` same mapping as above.

### 3) Process each package A

For each package `A` in `name_to_union_nodes`:

1. `first_set = name_to_union_nodes[A]` (versions in selected subgraph union).
2. `all_set = name_to_all_nodes[A]` (all versions in DB).
3. `second_set = all_set - first_set` (versions not in selected subgraph union).
4. Sort `first_set` and `second_set` by `ctx.node_time[node_id]` ascending.
   - Tie-breaker: `node_id` ascending for deterministic order.
   - If timestamp missing: skip with logged warning (or keep as explicit invalid outcome; choose one behavior and document in help text).

### 4) Resolve versions in first_set

For each version node `v` in `first_set`:

1. Build candidate tuples from bit membership:
   - For every `bit in node_to_bits[v]`:
     - `(t_val, bit)` where `t_val = max(time(v), root_time(bit))` and `root_id(bit)` comes from meta for that bit.
2. Deduplicate by `(t_val, bit)` (one entry per bit).
3. Sort tuples by:
   - primary: `t_val` ascending
   - secondary: `bit` ascending (tie-break)
4. Iterate in sorted order; look up `root_id` from `bit`, then call:
   - `resolve(v, root_id, t_val)` via `ResolutionRunner.resolve(...)`
5. Stop at first `resolved=True` with `depth >= 0`:
   - record outcome for `v` as `(time=t_val, version=v, depth=depth, outcome='true_reached')`
6. If no such success:
   - if any attempt had `resolved=True` with `depth < 0`, record:
     - `(time=first_t_val_with_depth_minus_1, version=v, depth=-1, outcome='true_not_reached')`
   - otherwise, use the last failed attempt to assign one of:
     - `false_impossible`
     - `false_too_large`
     - `false_too_deep`
     and record:
     - `(time=last_failed_t_val, version=v, depth=-1, outcome=<label>)`
   - This intentionally uses attempt-trajectory timestamps (when the outcome is observed in tuple search), not node-release timestamps, for all non-`true_reached` outcomes in `first_set`.

### 5) Add versions from second_set

For each version node `v` in `second_set`:

- record `(time=node_time(v), version=v, depth=-1, outcome='false_not_in_sub')`

### 6) Build temporal[A] and emit rows

For each package `A`:

1. Combine rows from first_set and second_set.
2. Sort by:
   - `time` ascending, then `version` ascending.
3. This sorted list is `temporal[A]`.
4. Append one CSV row for `A`, containing serialized tuple list.

---

## CSV Output Schema

One row per package:

- `package` (canonical name)
- `temporal` (JSON-serialized list, sorted by time ascending)
  - element schema: `(time, version, depth, outcome)`
  - `time`: int
  - `version`: int node_id
  - `depth`: int (default `-1`)
  - `outcome` (enum):
    - `true_reached`
    - `true_not_reached`
    - `false_impossible`
    - `false_too_large`
    - `false_too_deep`
    - `false_not_in_sub`

Example `temporal` cell value (JSON):
`[[1711324800, 12345, 2, "true_reached"], [1714003200, 23456, -1, "false_not_in_sub"]]`

---

## Cache Plan (Concrete)

Default behavior should prioritize correctness/reproducibility and bounded memory:

1. **Keep within-resolution caches enabled** (same as current runner stack):
   - small chunk cache (`chunk_lru`)
   - large chunk cache
   - header cache
   - edge structural cache
   - optional identifier structural intersection cache (flag-controlled)
2. **Disable negative cache by default**:
   - use `ResolutionRunner(..., disable_cache=True)` unless `--enable-negative-cache` is explicitly passed.
3. **Share one `ResolutionContext` for whole run**:
   - maximize chunk/header reuse across all packages/versions.
4. **Keep cache size knobs exposed**:
   - reuse current CLI names and defaults from `run_across_subgraphs.py`.
5. **Memory guard stays optional**:
   - preserve `--max-rss-delta-gb` flow and record `false_too_large` on guard abort.

---

## Correctness Rules

1. `first_set` must be exactly versions of `A` in unioned selected subgraph nodes.
2. `second_set` must be exactly `all_versions(A) - first_set`.
3. For each in-subgraph version, tuple ordering is by `t_val` ascending, then `bit` ascending.
4. Early stop only on `resolved=True and depth>=0`.
5. Exactly one tuple per `(A, version_node_id)` inside `temporal[A]`.
6. Final `temporal[A]` ordering is strictly by time ascending, tie by node_id.

---

## Logging/Progress

- Print phase markers:
  - context loaded
  - per-bit node load counts
  - union package count
  - per-package progress (optionally with `tqdm`)
- Print final outcome counts by label.
- Print cache stats periodically (reuse `manage_caches` style).

---

## Implementation Notes

- Reuse as much helper code as possible from:
  - `run_frontiers.py` (`load_root_from_meta`, `collect_subgraph_nodes_for_bit`)
  - `run_across_subgraphs.py` (arg style, runner invocation, cache/memory controls)
- No frontier assignment/build required for this script.
- Keep resolver exception mapping consistent with existing scripts:
  - recursion/too deep -> `false_too_deep`
  - memory guard -> `false_too_large`
  - impossible/conflict -> `false_impossible`
