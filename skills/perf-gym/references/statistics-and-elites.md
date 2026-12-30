# Statistics & 2D MAP-Elites Archive

## Interleaved A/B Benchmarking
Running all baseline samples followed by all candidate samples is vulnerable to thermal throttling, GC drift, and background load spikes. `perf-gym` discards `--warmup` runs and then alternates pairs:
- Even runs: `(baseline, candidate)`
- Odd runs: `(candidate, baseline)`

## Non-Parametric Significance
- **Speedup ratio:** `median(baseline_ms) / median(candidate_ms)`
- **Bootstrap 95% CI:** 2,000 deterministic paired resamples (seed 42) over the median ratio.
- **Paired sign-flip permutation p-value:** Exact `2^n` enumeration for `n <= 14`; 5,000 deterministic Monte-Carlo flips for `n > 14`.
- **Noise floor:** Baseline coefficient of variation (`CV% = stdev / mean * 100`).

## Honest Verdicts
- `IMPROVED`: tests & equiv pass, `speedup >= min_speedup`, `p <= alpha`, `ci_low > 1.0`, `base_cv_pct <= max_cv_pct`, and memory regression within budget.
- `TENTATIVE_IMPROVEMENT`: `speedup >= min_speedup`, but failed significance, CI, or noise-floor bar.
- `NEUTRAL`: neither meaningfully faster nor slower.
- `REGRESSED`: statistically slower than `1 / min_speedup`.
- `REGRESSED_MEMORY`: median peak memory grew more than `--max-mem-regression-pct`.
- `REGRESSED_TAIL`: `p95` tail latency grew more than `--max-p95-regression-pct` (default `25%`), even if median `p50` improved (*The Tail at Scale*).
- `BROKEN_TESTS` / `BROKEN_EQUIV` / `BROKEN_BENCH`: failed Stage 1, 2, or 3.

## 2D MAP-Elites Grid
Instead of keeping only a single global winner, `perf-gym` retains the fastest valid elite in each `(diff_bucket, mem_bucket)` cell:
- `diff_bucket`: `tiny` (`<= 15` lines), `moderate` (`16..60`), `structural` (`> 60`)
- `mem_bucket`: `lower_mem` (`< 0.95x`), `same_mem` (`0.95..1.05x`), `tradeoff_mem` (`> 1.05x` within budget)

This preserves clean surgical fixes alongside deeper algorithmic wins and lower-memory alternatives.
