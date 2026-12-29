# perf-gym

**Profiler-guided, equivalence-checked evolutionary performance & memory optimization skill and CLI.**

`perf-gym` is the performance pillar of the 3-skill stack alongside [`repo-gym`](https://github.com/nimeetshah0/repo-gym) (repo-specific harnessing) and `verigate` (pre-PR correctness verification). It refuses to guess bottlenecks, refuses to accept unverified optimizations, and refuses to claim noisy wins.

## Features

- **Profiler-First Hotspot Localization (`perf-gym profile`):**
  - Python: stdlib `cProfile` + `pstats` + `tracemalloc` (`self_ms`, `cum_ms`, `tracemalloc_peak_kb`, top alloc lines)
  - Node/JS/TS: `node --cpu-prof` V8 `.cpuprofile` parsing ranked by self time
  - Generic: `/usr/bin/time -l` (macOS) / `-v` (Linux) RSS, memory footprint, CPU, instructions, cycles, faults
- **3-Stage Correctness Funnel (`perf-gym eval-candidate`):**
  1. Fast-fail test suite (`--test-cmd`)
  2. Differential equivalence fuzzing via `verigate equiv` (capturing **shrunk minimal counterexamples** into the rejected graveyard so subsequent iterations never repeat the bug) or custom `--equiv-cmd`
  3. Interleaved A/B benchmark alternating `(baseline, candidate)` and `(candidate, baseline)` with deterministic bootstrap 95% CI, paired sign-flip permutation p-value, noise-floor check (`CV%`), and memory regression guard
- **2D MAP-Elites Archive (`select`, `status`, `promote`, `rollback`):**
  - Retains the fastest valid elite in each `(diff_bucket, mem_bucket)` cell (`tiny`/`moderate`/`structural` × `lower_mem`/`same_mem`/`tradeoff_mem`)
  - Zero runtime dependencies (Python 3.9+ stdlib only)
  - All sandboxes and archives stay under `/tmp/perf-gym/<slug>/`

## Installation (Claude Code)

```bash
claude plugin marketplace add nimeetshah0/perf-gym
claude plugin install perf-gym@perf-gym
```

## Quickstart

```bash
perf-gym doctor --repo .
perf-gym init --repo . \
  --bench-cmd "python3 bench.py" \
  --test-cmd "python3 -m unittest" \
  --equiv-file src/algo.py --equiv-fn compute \
  --warmup 2 --runs 7
perf-gym profile --repo . --profile-cmd "python3 bench.py" --markdown
perf-gym select --repo . --strategy balanced --markdown
perf-gym eval-candidate --repo . --label "replace O(n^2) scan with set" --markdown
perf-gym status --repo . --markdown
perf-gym promote --repo . --id c001
# or restore exact pre-session state:
perf-gym rollback --repo .
```

## License

MIT
