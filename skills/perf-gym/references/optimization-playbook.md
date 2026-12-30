# Optimization Playbook

Work top-down from the profile output (`self_ms`, `cum_ms`, `top_allocs`) and tail metrics (`p95`, `p99`). Distilled from Jeff Dean & Sanjay Ghemawat's *Performance Hints* (`abseil.io/fast/hints.html`) and *The Tail at Scale*.

## 1. Back-of-the-Envelope Lower Bounds First
Before editing code, estimate how fast the operation *could* theoretically be so you don't chase impossible wins:
- L1 cache reference: **~1 ns** | L2 cache: **~4 ns** | Main memory (RAM): **~100 ns**
- SSD random read: **~100 µs** | Same-DC RPC: **~0.5 ms** | Cross-region RPC: **~50 ms**
- Compare current runtime against `work_size × hardware_cost`. If you are within ~2× of the floor (e.g., network-bound), change the *architecture* (fewer round-trips, caching, batching) instead of tweaking loops.

## 2. Algorithmic Complexity (Highest Leverage)
- Replace `O(n²)` membership scans (`x in list`) with `set`/`dict`/`Map` lookups.
- Eliminate repeated sorting, regex compilation, or JSON parsing inside loops.
- Hoist invariant computations out of hot loops.
- Use approximate/probabilistic structures (Bloom filters, HyperLogLog, sampling) only when the contract permits.

## 3. Data Representation & Cache Locality
- Prefer flat, contiguous arrays/structs over pointer-chasing linked trees or deeply nested dicts/objects.
- Use compact integer IDs or indices instead of string keys/names inside hot inner loops.
- Keep hot fields packed together so they share cache lines; split cold rarely-used fields out.
- Replace general-purpose hash maps with direct array indexing when the key domain is small and dense.

## 4. Fast Paths & Common-Case Specialization
- Separate the **99% fast path** from cold error handling, rare options, and edge cases (*Selective Specialization*).
- Check the cheapest, most common condition first so branch prediction stays hot.
- Keep rare/fallback logic in helper functions so hot functions stay small and inlineable.

## 5. Allocations, Scratch Buffers & Tail Latency (`p95` / `p99`)
- Median wins can still **regress `p95`/`p99` tail latency** via GC pauses, allocator churn, or hash collisions. `perf-gym` rejects candidates exceeding `--max-p95-regression-pct` (`REGRESSED_TAIL`).
- Pre-size arrays/lists/maps when output length is known or bounded.
- Reuse scratch buffers/builders across iterations instead of allocating per call.
- Prefer streaming generators/iterators over materializing intermediate lists.
- Avoid unnecessary `deepcopy` or full-object cloning on hot paths.
- Keep caches bounded (`lru_cache(maxsize=...)`) so peak RSS and GC pressure stay flat.

## 6. Bulk / Batch APIs & Boundary Crossings
- Cross abstraction boundaries (DB, HTTP, FFI, filesystem, IPC) with **slices/batches** instead of per-element calls.
- Replace N+1 queries with batched `IN` / `mget` / pipeline fetches.
- Push filtering, projection, and aggregation closer to the data source.
- Check `/usr/bin/time` page faults and context switches to spot I/O-bound work.

## 7. Cheap Pre-Filters & Deferred Work
- Reject non-matches cheaply (length check, byte/prefix check, bitmask, Bloom filter) before invoking regexes, hashing, or full parsing.
- Defer expensive formatting (log strings, stack traces, debug payloads) until the branch actually executes.
- Skip work whose output is never consumed (lazy evaluation, early exit).

## 8. Concurrency, Lock Scope & Contention
- Shrink critical sections: do parsing, allocation, and I/O *outside* locks.
- Shard contended locks/state, or use thread-local accumulators merged once at the end.
- Prefer immutable snapshots/copy-on-write for read-heavy shared config.

## 9. What to Avoid
- Micro-optimizing functions accounting for `< 2%` of profile self time.
- Skipping input validation, error handling, or edge-case guards (`verigate equiv` catches this).
- Unbounded memoization or global caches that inflate peak RSS or cause `p95` GC spikes across diverse inputs.
- Trading away tail latency (`p95`/`p99`) for a small median improvement.
