---
name: perf-gym
description: >-
  Profiler-guided, equivalence-checked evolutionary performance and memory
  optimization harness: localizes real hotspots with cProfile/tracemalloc/V8
  cpuprof, verifies every candidate against tests and verigate equiv, runs
  interleaved A/B timing with bootstrap CIs and paired permutation tests, and
  evolves diverse winners in a 2D MAP-Elites archive.
disable-model-invocation: true
---

# Perf Gym (`/perf-gym`)

Optimize real hotspots — **never guess, never break behavior, and never claim noisy wins**.

**Running the CLI:** Use `perf-gym` if on `PATH`, otherwise `scripts/perf-gym` inside this skill's directory (or `<plugin-root>/bin/perf-gym`). All sandboxes, patches, profiles, and archives live under `/tmp/perf-gym/<repo-slug>-<hash8>/`.

---

## Zero-Prompt Autonomous Workflow

The user only needs to say `/perf-gym` or `/perf-gym <slow area / file / function>` — **never ask them to provide `--bench-cmd`, `--test-cmd`, `--equiv-file`, or `--equiv-fn`**. Drive the entire loop automatically:

1. **Discover target & tests:** Locate the target code (from the user's brief hint or recent diff/tests) and the fastest deterministic test command; run it once to confirm baseline passes.
2. **Synthesize a benchmark if none exists:** Write a deterministic benchmark script under `/tmp/perf-gym/<slug>/bench.<py|mjs|sh>` (**never** inside the target repo) sized for ~30–200ms baseline runtime, printing `PERF_GYM_METRIC:{"elapsed_ms": ..., "peak_mem_kb": ...}` plus output sanity assertions.
3. **Profile first:** Run `perf-gym profile` to pinpoint the actual hottest function(s) and top allocations.
4. **Init with equivalence wired:** Run `perf-gym init` passing `--equiv-file` and `--equiv-fn` for the hot function so `verigate equiv` verifies every candidate automatically.
5. **Evolve 3–5 candidates:** Loop `select` → focused edit → `eval-candidate`, learning from any shrunk `BROKEN_EQUIV` counterexamples in the rejected graveyard.
6. **Promote or rollback:** Automatically `promote` the top statistically-confirmed `IMPROVED` elite (or `rollback` if none beat baseline) and report a concise before/after table + Pareto alternatives. Only pause to ask the user if the workload requires external credentials/data you cannot synthesize, or if two Pareto elites represent a real product tradeoff (e.g., tiny 2x diff vs structural 6x rewrite).

---

## Phase 0: Doctor & Baseline Calibration

1. Run `perf-gym doctor --repo . --json` to confirm `git`, `/usr/bin/time`, `node`, and `verigate` availability.
2. Identify:
   - A fast deterministic `--bench-cmd` (optionally printing `PERF_GYM_METRIC:{"elapsed_ms": ..., "peak_mem_kb": ...}` for microbenchmarks).
   - A `--test-cmd` that exercises the target module.
   - An equivalence target (`--equiv-file` + `--equiv-fn` for `verigate equiv`, or a custom `--equiv-cmd`).
3. Initialize the isolated baseline sandbox and calibrate noise floor:

```bash
perf-gym init --repo . \
  --bench-cmd "<bench-cmd>" \
  --test-cmd "<test-cmd>" \
  --equiv-file <rel/path> --equiv-fn <fn_name> \
  [--setup-cmd "<cmd>"] [--teardown-cmd "<cmd>"] \
  --warmup 2 --runs 7
```

---

## Phase 1: Profile Hotspots First

Never optimize blindly. Always localize the actual bottleneck before editing code:

```bash
perf-gym profile --repo . --profile-cmd "<cmd>" --top 15 --markdown
```

- **Python:** `cProfile` + `pstats` + `tracemalloc` (`self_ms`, `cum_ms`, `tracemalloc_peak_kb`, top alloc lines).
- **Node/JS/TS:** `node --cpu-prof` parsed to rank top user functions by self time.
- **Generic:** `/usr/bin/time -l` (macOS) or `-v` (Linux) RSS, memory footprint, CPU, instructions, cycles, faults.

See [optimization-playbook.md](references/optimization-playbook.md) for high-leverage patterns.

---

## Phase 2: Correctness-Gated MAP-Elites Evolution

Iterate in isolated sandboxes (default 3–5 rounds or until diminishing returns):

1. Run `perf-gym select --repo . --strategy balanced --markdown` to inspect the selected parent, hotspots, and **rejected graveyard** (including shrunk counterexamples from `verigate equiv`).
2. Implement one focused hypothesis (tiny surgical fix, algorithmic change, or memory-reduction pass).
3. Evaluate through the 3-stage funnel:

```bash
perf-gym eval-candidate --repo . --label "<short hypothesis>" --markdown
```

- **Stage 1:** Fast-fail `--test-cmd` (`BROKEN_TESTS`).
- **Stage 2:** Differential equivalence via `verigate equiv` or `--equiv-cmd` (`BROKEN_EQUIV`, capturing the **shrunk minimal counterexample**).
- **Stage 3:** Interleaved A/B benchmark alternating `(baseline, candidate)` and `(candidate, baseline)` with bootstrap 95% CI, paired sign-flip permutation p-value, noise-floor check, `p95`/`p99` tail-latency guard (`REGRESSED_TAIL`, `--max-p95-regression-pct`), and memory regression guard (`REGRESSED_MEMORY`).

See [statistics-and-elites.md](references/statistics-and-elites.md) for exact verdict rules and the 2D MAP-Elites grid.

---

## Phase 3: Promote Winner or Rollback

1. Inspect the archive:
   ```bash
   perf-gym status --repo . --markdown
   ```
2. If an `IMPROVED` elite exists, promote it cleanly:
   ```bash
   perf-gym promote --repo . --id <cand_id>
   ```
3. Otherwise restore the exact pre-session state:
   ```bash
   perf-gym rollback --repo .
   ```

## Anti-Theater Rules

- **Never** skip `verigate equiv` just to chase a speedup unless the user explicitly passes `--skip-equiv`.
- **Never** report `TENTATIVE_IMPROVEMENT` as a confirmed win — widen `--runs` or reduce noise first.
- **Never** game benchmarks with unbounded memoization, deleted validation checks, or benchmark-only branches.
- **Never** leave temporary sandboxes or `.cpuprofile` files inside the target repository.
