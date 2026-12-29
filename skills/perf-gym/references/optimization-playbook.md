# Optimization Playbook

Work top-down from the profile output (`self_ms`, `cum_ms`, `top_allocs`).

## 1. Algorithmic Complexity (Highest Leverage)
- Replace `O(n²)` membership scans (`x in list`) with `set`/`dict`/`Map` lookups.
- Eliminate repeated sorting, regex compilation, or JSON parsing inside loops.
- Hoist invariant computations out of hot loops.

## 2. Allocations & Memory Footprint
- Prefer streaming generators/iterators over materializing intermediate lists.
- Reuse buffers/builders when building large strings or byte arrays.
- Avoid unnecessary `deepcopy` or full-object cloning on hot paths.
- Keep caches bounded (`lru_cache(maxsize=...)`) so memory regression guards stay green.

## 3. I/O & Batching
- Replace N+1 queries/calls with batched fetches.
- Push filtering and aggregation closer to the data source.
- Check `/usr/bin/time` page faults and context switches to spot I/O-bound work.

## 4. What to Avoid
- Micro-optimizing functions accounting for `< 2%` of profile self time.
- Skipping input validation, error handling, or edge-case guards (`verigate equiv` will catch this).
- Unbounded memoization that inflates peak RSS across diverse inputs.
