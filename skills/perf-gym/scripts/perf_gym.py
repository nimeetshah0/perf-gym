#!/usr/bin/env python3
"""Perf Gym: Profiler-guided, equivalence-checked evolutionary performance CLI."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import itertools
import json
import math
import os
import random
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

__version__ = "0.2.0"

_METRIC_PREFIX = "PERF_GYM_METRIC:"
_STATE_ROOT = Path("/tmp/perf-gym")


# ---------------------------------------------------------------------------
# Repo & state directory helpers
# ---------------------------------------------------------------------------

def _run_git(repo_root: Path, args: Sequence[str], timeout: int = 30) -> Tuple[int, str, str]:
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        return res.returncode, res.stdout, res.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def resolve_repo_root(path: Path) -> Path:
    probe = path.resolve()
    if not probe.is_dir():
        probe = probe.parent
    rc, out, _ = _run_git(probe, ["rev-parse", "--show-toplevel"])
    if rc == 0 and out.strip():
        return Path(out.strip()).resolve()
    return probe


def resolve_head_sha(repo_root: Path) -> str:
    rc, out, _ = _run_git(repo_root, ["rev-parse", "--short", "HEAD"])
    if rc == 0 and out.strip():
        return out.strip()
    return "uncommitted"


def state_dir_for_repo(repo_root: Path) -> Path:
    resolved = repo_root.resolve()
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", resolved.name).strip("-") or "repo"
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:8]
    return _STATE_ROOT / f"{slug}-{digest}"


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _load_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    out: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            continue
    return out


def extract_git_archive(repo_root: Path, ref: str, dest: Path) -> Optional[str]:
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    try:
        res = subprocess.run(
            ["git", "archive", "--format=tar", ref],
            cwd=str(repo_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    if res.returncode != 0:
        return res.stderr.decode("utf-8", errors="replace").strip() or f"git archive {ref} failed"
    dest_resolved = dest.resolve()
    try:
        with tarfile.open(fileobj=io.BytesIO(res.stdout), mode="r:") as tf:
            for member in tf.getmembers():
                if member.name.startswith("/") or ".." in Path(member.name).parts:
                    continue
                target = (dest_resolved / member.name).resolve()
                if not str(target).startswith(str(dest_resolved)):
                    continue
                if member.issym() or member.islnk():
                    continue
                tf.extract(member, path=str(dest_resolved))
    except (OSError, tarfile.TarError) as exc:
        return str(exc)
    return None


def save_pre_session_snapshot(repo_root: Path, sdir: Path) -> Dict[str, Any]:
    snap_dir = sdir / "snapshot"
    if snap_dir.exists():
        shutil.rmtree(snap_dir, ignore_errors=True)
    snap_dir.mkdir(parents=True, exist_ok=True)
    head_sha = resolve_head_sha(repo_root)
    (snap_dir / "head_sha.txt").write_text(head_sha + "\n", encoding="utf-8")
    _, diff_out, _ = _run_git(repo_root, ["diff", "--binary", "HEAD"])
    (snap_dir / "worktree.patch").write_text(diff_out, encoding="utf-8")
    _, untracked_out, _ = _run_git(repo_root, ["ls-files", "--others", "--exclude-standard"])
    untracked = [ln.strip() for ln in untracked_out.splitlines() if ln.strip()]
    _write_json(snap_dir / "meta.json", {"headSha": head_sha, "untracked": untracked, "hadWorktreePatch": bool(diff_out.strip())})
    return {"headSha": head_sha, "untracked": untracked, "hadWorktreePatch": bool(diff_out.strip())}


def extract_worktree_patch(repo_root: Path) -> str:
    _, diff_out, _ = _run_git(repo_root, ["diff", "--binary", "HEAD"])
    return diff_out


def count_patch_lines(patch_text: str) -> int:
    count = 0
    for line in patch_text.splitlines():
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith(("+", "-")):
            count += 1
    return count


def _run_hook(
    cmd: Optional[str],
    sandbox_dir: Path,
    repo_root: Path,
    timeout: int = 120,
    extra_env: Optional[Dict[str, str]] = None,
) -> Tuple[int, str, str]:
    if not cmd or not cmd.strip():
        return 0, "", ""
    env = os.environ.copy()
    env["PERF_GYM_SANDBOX_DIR"] = str(sandbox_dir)
    env["PERF_GYM_REPO_ROOT"] = str(repo_root)
    if extra_env:
        env.update(extra_env)
    try:
        res = subprocess.run(
            cmd,
            cwd=str(sandbox_dir),
            env=env,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        return res.returncode, res.stdout, res.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"Hook timed out after {timeout}s"
    except OSError as exc:
        return 127, "", str(exc)


def _supports_equiv(verigate_bin: str) -> bool:
    try:
        res = subprocess.run(
            [verigate_bin, "equiv", "--help"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _resolve_verigate_bin(explicit: Optional[str] = None) -> Optional[str]:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if p.is_file() and os.access(str(p), os.X_OK):
            return str(p)
        return None
    script_root = Path(__file__).resolve().parents[3]
    sibling = script_root.parent / "verigate" / "bin" / "verigate"
    found = shutil.which("verigate")
    if found and _supports_equiv(found):
        return found
    if sibling.is_file() and os.access(str(sibling), os.X_OK) and _supports_equiv(str(sibling)):
        return str(sibling)
    if found:
        return found
    if sibling.is_file() and os.access(str(sibling), os.X_OK):
        return str(sibling)
    return None


# ---------------------------------------------------------------------------
# Resource parsing, metric extraction, statistics, and MAP-Elites buckets
# ---------------------------------------------------------------------------

def parse_time_resources(stderr_text: str, platform_name: Optional[str] = None) -> Dict[str, Any]:
    """Parse `/usr/bin/time -l` (macOS) or `/usr/bin/time -v` (Linux) stderr."""
    plat = platform_name or sys.platform
    out: Dict[str, Any] = {}
    if plat == "darwin":
        m_real = re.search(r"^\s*([0-9.]+)\s+real\s+([0-9.]+)\s+user\s+([0-9.]+)\s+sys", stderr_text, re.M)
        if m_real:
            out["real_s"] = float(m_real.group(1))
            out["user_s"] = float(m_real.group(2))
            out["sys_s"] = float(m_real.group(3))
        m_rss = re.search(r"^\s*(\d+)\s+maximum resident set size\b", stderr_text, re.M)
        if m_rss:
            out["peak_rss_kb"] = round(int(m_rss.group(1)) / 1024.0, 2)
        m_fp = re.search(r"^\s*(\d+)\s+peak memory footprint\b", stderr_text, re.M)
        if m_fp:
            out["peak_footprint_kb"] = round(int(m_fp.group(1)) / 1024.0, 2)
        m_ins = re.search(r"^\s*(\d+)\s+instructions retired\b", stderr_text, re.M)
        if m_ins:
            out["instructions"] = int(m_ins.group(1))
        m_cyc = re.search(r"^\s*(\d+)\s+cycles elapsed\b", stderr_text, re.M)
        if m_cyc:
            out["cycles"] = int(m_cyc.group(1))
        m_flt = re.search(r"^\s*(\d+)\s+page faults\b", stderr_text, re.M)
        if m_flt:
            out["page_faults"] = int(m_flt.group(1))
        m_vcs = re.search(r"^\s*(\d+)\s+voluntary context switches\b", stderr_text, re.M)
        if m_vcs:
            out["voluntary_cs"] = int(m_vcs.group(1))
        m_ics = re.search(r"^\s*(\d+)\s+involuntary context switches\b", stderr_text, re.M)
        if m_ics:
            out["involuntary_cs"] = int(m_ics.group(1))
    else:
        m_rss = re.search(r"Maximum resident set size \(kbytes\):\s*(\d+)", stderr_text)
        if m_rss:
            out["peak_rss_kb"] = float(int(m_rss.group(1)))
        m_usr = re.search(r"User time \(seconds\):\s*([0-9.]+)", stderr_text)
        if m_usr:
            out["user_s"] = float(m_usr.group(1))
        m_sys = re.search(r"System time \(seconds\):\s*([0-9.]+)", stderr_text)
        if m_sys:
            out["sys_s"] = float(m_sys.group(1))
    return out


def extract_perf_metric(stdout_text: str) -> Optional[Dict[str, float]]:
    """Parse optional `PERF_GYM_METRIC:{...}` line from benchmark stdout."""
    for line in reversed(stdout_text.splitlines()):
        stripped = line.strip()
        if stripped.startswith(_METRIC_PREFIX):
            raw = stripped[len(_METRIC_PREFIX) :].strip()
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    res: Dict[str, float] = {}
                    if "elapsed_ms" in obj:
                        res["elapsed_ms"] = float(obj["elapsed_ms"])
                    if "peak_mem_kb" in obj:
                        res["peak_mem_kb"] = float(obj["peak_mem_kb"])
                    return res if res else None
            except (json.JSONDecodeError, TypeError, ValueError):
                return None
    return None


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def summarize_samples(samples_ms: Sequence[float], mems_kb: Sequence[float] = ()) -> Dict[str, float]:
    """Compute robust location, spread, and CV% summary statistics."""
    if not samples_ms:
        return {
            "median_ms": 0.0,
            "mean_ms": 0.0,
            "p95_ms": 0.0,
            "p99_ms": 0.0,
            "min_ms": 0.0,
            "max_ms": 0.0,
            "stdev_ms": 0.0,
            "iqr_ms": 0.0,
            "cv_pct": 0.0,
            "median_mem_kb": 0.0,
            "peak_mem_kb": 0.0,
        }
    s = sorted(float(x) for x in samples_ms)
    mean_v = statistics.fmean(s)
    med_v = statistics.median(s)
    sd_v = statistics.stdev(s) if len(s) >= 2 else 0.0
    iqr_v = _percentile(s, 75.0) - _percentile(s, 25.0)
    cv_pct = (sd_v / mean_v * 100.0) if mean_v > 0 else 0.0
    valid_mem = [float(m) for m in mems_kb if m > 0]
    med_mem = statistics.median(valid_mem) if valid_mem else 0.0
    peak_mem = max(valid_mem) if valid_mem else 0.0
    return {
        "median_ms": round(med_v, 4),
        "mean_ms": round(mean_v, 4),
        "p95_ms": round(_percentile(s, 95.0), 4),
        "p99_ms": round(_percentile(s, 99.0), 4),
        "min_ms": round(s[0], 4),
        "max_ms": round(s[-1], 4),
        "stdev_ms": round(sd_v, 4),
        "iqr_ms": round(iqr_v, 4),
        "cv_pct": round(cv_pct, 2),
        "median_mem_kb": round(med_mem, 2),
        "peak_mem_kb": round(peak_mem, 2),
    }


def paired_permutation_pvalue(base_ms: Sequence[float], cand_ms: Sequence[float], seed: int = 42) -> float:
    """Two-sided paired sign-flip permutation p-value (exact for n<=14, MC for n>14)."""
    n = min(len(base_ms), len(cand_ms))
    if n == 0:
        return 1.0
    diffs = [float(base_ms[i]) - float(cand_ms[i]) for i in range(n)]
    obs = abs(sum(diffs))
    if obs == 0.0:
        return 1.0
    if n <= 14:
        total = 1 << n
        extreme = 0
        for bits in itertools.product((-1.0, 1.0), repeat=n):
            val = abs(sum(d * s for d, s in zip(diffs, bits)))
            if val >= obs - 1e-12:
                extreme += 1
        return round(extreme / total, 6)
    rng = random.Random(seed)
    flips = 5000
    extreme = 0
    for _ in range(flips):
        val = abs(sum(d if rng.random() < 0.5 else -d for d in diffs))
        if val >= obs - 1e-12:
            extreme += 1
    return round((extreme + 1) / (flips + 1), 6)


def bootstrap_speedup_ci(
    base_ms: Sequence[float],
    cand_ms: Sequence[float],
    n_boot: int = 2000,
    seed: int = 42,
) -> Tuple[float, float, float]:
    """Deterministic paired bootstrap 95% CI on median speedup ratio."""
    n = min(len(base_ms), len(cand_ms))
    if n == 0:
        return 1.0, 1.0, 1.0
    b_med = statistics.median(base_ms[:n])
    c_med = statistics.median(cand_ms[:n])
    point = (b_med / c_med) if c_med > 0 else 1.0
    if n == 1:
        return round(point, 4), round(point, 4), round(point, 4)
    rng = random.Random(seed)
    ratios: List[float] = []
    for _ in range(n_boot):
        idxs = [rng.randrange(n) for _ in range(n)]
        bm = statistics.median(base_ms[i] for i in idxs)
        cm = statistics.median(cand_ms[i] for i in idxs)
        if cm > 0:
            ratios.append(bm / cm)
    if not ratios:
        return round(point, 4), round(point, 4), round(point, 4)
    ratios.sort()
    ci_lo = _percentile(ratios, 2.5)
    ci_hi = _percentile(ratios, 97.5)
    return round(point, 4), round(ci_lo, 4), round(ci_hi, 4)


def diff_bucket(changed_lines: int) -> str:
    if changed_lines <= 15:
        return "tiny"
    if changed_lines <= 60:
        return "moderate"
    return "structural"


def mem_bucket(mem_ratio: float) -> str:
    if mem_ratio < 0.95:
        return "lower_mem"
    if mem_ratio <= 1.05:
        return "same_mem"
    return "tradeoff_mem"


def classify_perf_verdict(
    tests_ok: bool,
    equiv_ok: bool,
    bench_ok: bool,
    speedup: float,
    ci_low: float,
    ci_high: float,
    p_value: float,
    base_cv_pct: float,
    mem_regression_pct: float,
    min_speedup: float = 1.05,
    alpha: float = 0.05,
    max_cv_pct: float = 15.0,
    max_mem_regression_pct: float = 20.0,
    p95_regression_pct: float = 0.0,
    max_p95_regression_pct: float = 25.0,
) -> str:
    """Classify candidate performance verdict honestly without claiming noisy wins."""
    if not tests_ok:
        return "BROKEN_TESTS"
    if not equiv_ok:
        return "BROKEN_EQUIV"
    if not bench_ok:
        return "BROKEN_BENCH"
    if mem_regression_pct > max_mem_regression_pct:
        return "REGRESSED_MEMORY"
    if p95_regression_pct > max_p95_regression_pct:
        return "REGRESSED_TAIL"
    if speedup < (1.0 / min_speedup) and (p_value <= alpha or ci_high < 1.0):
        return "REGRESSED"
    if speedup >= min_speedup and p_value <= alpha and ci_low > 1.0 and base_cv_pct <= max_cv_pct:
        return "IMPROVED"
    if speedup >= min_speedup:
        return "TENTATIVE_IMPROVEMENT"
    return "NEUTRAL"


# ---------------------------------------------------------------------------
# Benchmark runner
# ---------------------------------------------------------------------------

def _run_bench_once(
    bench_cmd: str,
    cwd: Path,
    repo_root: Path,
    timeout: int = 120,
) -> Tuple[bool, float, float, Dict[str, Any], str]:
    """Execute one benchmark run returning (ok, elapsed_ms, peak_mem_kb, resources, error)."""
    time_bin = Path("/usr/bin/time")
    use_time = time_bin.is_file()
    flag = "-l" if sys.platform == "darwin" else "-v"
    env = os.environ.copy()
    env["PERF_GYM_SANDBOX_DIR"] = str(cwd)
    env["PERF_GYM_REPO_ROOT"] = str(repo_root)
    # Prevent stale Apple Python .pyc caches
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPYCACHEPREFIX"] = str(cwd / "_perf_gym_no_pycache")

    t0 = time.perf_counter()
    try:
        if use_time:
            res = subprocess.run(
                [str(time_bin), flag, "/bin/sh", "-c", bench_cmd],
                cwd=str(cwd),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
        else:
            res = subprocess.run(
                bench_cmd,
                cwd=str(cwd),
                env=env,
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
        wall_ms = (time.perf_counter() - t0) * 1000.0
    except subprocess.TimeoutExpired:
        return False, 0.0, 0.0, {}, f"Benchmark timed out after {timeout}s"
    except OSError as exc:
        return False, 0.0, 0.0, {}, str(exc)

    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()[-400:]
        return False, 0.0, 0.0, {}, f"Benchmark exited {res.returncode}: {err}"

    resources = parse_time_resources(res.stderr) if use_time else {}
    metric = extract_perf_metric(res.stdout)
    elapsed_ms = metric["elapsed_ms"] if (metric and "elapsed_ms" in metric) else wall_ms
    peak_mem_kb = (
        metric["peak_mem_kb"]
        if (metric and "peak_mem_kb" in metric)
        else float(resources.get("peak_rss_kb") or 0.0)
    )
    return True, elapsed_ms, peak_mem_kb, resources, ""


def _run_interleaved_ab(
    bench_cmd: str,
    base_dir: Path,
    cand_dir: Path,
    repo_root: Path,
    warmup: int,
    runs: int,
    timeout: int = 120,
) -> Dict[str, Any]:
    for _ in range(max(0, warmup)):
        ok_b, _, _, _, err_b = _run_bench_once(bench_cmd, base_dir, repo_root, timeout=timeout)
        if not ok_b:
            return {"ok": False, "error": f"Baseline warmup failed: {err_b}"}
        ok_c, _, _, _, err_c = _run_bench_once(bench_cmd, cand_dir, repo_root, timeout=timeout)
        if not ok_c:
            return {"ok": False, "error": f"Candidate warmup failed: {err_c}"}

    base_ms: List[float] = []
    cand_ms: List[float] = []
    base_mem: List[float] = []
    cand_mem: List[float] = []
    for i in range(max(1, runs)):
        if i % 2 == 0:
            order = [("base", base_dir), ("cand", cand_dir)]
        else:
            order = [("cand", cand_dir), ("base", base_dir)]
        for arm, d in order:
            ok, ems, mk, _, err = _run_bench_once(bench_cmd, d, repo_root, timeout=timeout)
            if not ok:
                return {"ok": False, "error": f"{arm} run {i + 1} failed: {err}"}
            if arm == "base":
                base_ms.append(round(ems, 4))
                base_mem.append(round(mk, 2))
            else:
                cand_ms.append(round(ems, 4))
                cand_mem.append(round(mk, 2))

    b_sum = summarize_samples(base_ms, base_mem)
    c_sum = summarize_samples(cand_ms, cand_mem)
    speedup, ci_lo, ci_hi = bootstrap_speedup_ci(base_ms, cand_ms)
    pval = paired_permutation_pvalue(base_ms, cand_ms)
    b_mem_med = b_sum["median_mem_kb"]
    c_mem_med = c_sum["median_mem_kb"]
    mem_ratio = (c_mem_med / b_mem_med) if b_mem_med > 0 else 1.0
    mem_reg_pct = (mem_ratio - 1.0) * 100.0
    b_p95 = float(b_sum["p95_ms"])
    c_p95 = float(c_sum["p95_ms"])
    p95_ratio = (c_p95 / b_p95) if b_p95 > 0 else 1.0
    p95_reg_pct = (p95_ratio - 1.0) * 100.0
    p95_speedup = (b_p95 / c_p95) if c_p95 > 0 else 1.0
    return {
        "ok": True,
        "baseSamplesMs": base_ms,
        "candSamplesMs": cand_ms,
        "baseSamplesMemKb": base_mem,
        "candSamplesMemKb": cand_mem,
        "baseline": b_sum,
        "candidate": c_sum,
        "speedup": speedup,
        "ciLow": ci_lo,
        "ciHigh": ci_hi,
        "pValue": pval,
        "memRatio": round(mem_ratio, 4),
        "memRegressionPct": round(mem_reg_pct, 2),
        "p95Speedup": round(p95_speedup, 4),
        "p95Ratio": round(p95_ratio, 4),
        "p95RegressionPct": round(p95_reg_pct, 2),
    }


# ---------------------------------------------------------------------------
# Profiling helpers (Python cProfile+tracemalloc, Node cpuprof, generic time)
# ---------------------------------------------------------------------------

_PY_PROFILE_WRAPPER = r'''
import cProfile, json, os, pstats, runpy, sys, tracemalloc

mode = sys.argv[1]
target = sys.argv[2]
rest = sys.argv[3:]
top_n = int(mode.split(":")[1])
kind = mode.split(":")[0]

cwd = os.getcwd()
if cwd not in sys.path:
    sys.path.insert(0, cwd)
if kind == "script":
    tdir = os.path.dirname(os.path.abspath(target))
    if tdir not in sys.path:
        sys.path.insert(0, tdir)

sys.argv = [target] + rest
tracemalloc.start()
pr = cProfile.Profile()
pr.enable()
err_msg = None
try:
    if kind == "script":
        runpy.run_path(target, run_name="__main__")
    elif kind == "module":
        runpy.run_module(target, run_name="__main__", alter_sys=True)
    elif kind == "code":
        exec(compile(target, "<perf-gym-c>", "exec"), {"__name__": "__main__"})
except SystemExit as exc:
    if exc.code not in (None, 0):
        err_msg = f"Exited with code {exc.code}"
except Exception as exc:
    err_msg = f"{type(exc).__name__}: {exc}"
finally:
    pr.disable()
    cur_mem, peak_mem = tracemalloc.get_traced_memory()
    snap = tracemalloc.take_snapshot()
    tracemalloc.stop()

ps = pstats.Stats(pr)
total_tt = ps.total_tt or 1e-9
rows = []
for (fn_file, fn_line, fn_name), (cc, nc, tt, ct, _callers) in ps.stats.items():
    rows.append({
        "file": fn_file,
        "line": fn_line,
        "function": fn_name,
        "calls": nc,
        "self_ms": round(tt * 1000.0, 3),
        "cum_ms": round(ct * 1000.0, 3),
        "self_pct": round((tt / total_tt) * 100.0, 2),
        "cum_pct": round((ct / total_tt) * 100.0, 2),
    })

by_self = sorted(rows, key=lambda r: -r["self_ms"])[:top_n]
by_cum = sorted(rows, key=lambda r: -r["cum_ms"])[:top_n]
allocs = []
for stat in snap.statistics("lineno")[:top_n]:
    frame = stat.traceback[0] if stat.traceback else None
    allocs.append({
        "file": frame.filename if frame else "?",
        "line": frame.lineno if frame else 0,
        "size_kb": round(stat.size / 1024.0, 2),
        "count": stat.count,
    })

out = {
    "ok": err_msg is None,
    "error": err_msg,
    "total_ms": round(total_tt * 1000.0, 3),
    "tracemalloc_current_kb": round(cur_mem / 1024.0, 2),
    "tracemalloc_peak_kb": round(peak_mem / 1024.0, 2),
    "hotspots_self": by_self,
    "hotspots_cum": by_cum,
    "top_allocs": allocs,
}
sys.stderr.write("\n__PERF_GYM_PROF__:" + json.dumps(out) + "\n")
'''


def _detect_profile_lang(cmd_parts: Sequence[str], explicit_lang: Optional[str]) -> str:
    if explicit_lang and explicit_lang != "auto":
        return explicit_lang
    if not cmd_parts:
        return "generic"
    exe = Path(cmd_parts[0]).name.lower()
    if exe.startswith("python"):
        return "python"
    if exe == "node":
        return "node"
    return "generic"


def _parse_cpuprofile(profile_path: Path, top_n: int) -> Dict[str, Any]:
    data = json.loads(profile_path.read_text(encoding="utf-8"))
    nodes = {int(n["id"]): n for n in (data.get("nodes") or [])}
    samples = data.get("samples") or []
    deltas = data.get("timeDeltas") or []
    self_us: Dict[int, int] = {}
    total_us = 0
    for i, nid in enumerate(samples):
        dt_us = max(0, int(deltas[i])) if i < len(deltas) else 0
        self_us[int(nid)] = self_us.get(int(nid), 0) + dt_us
        total_us += dt_us
    if total_us <= 0:
        total_us = 1
    rows: List[Dict[str, Any]] = []
    for nid, us in self_us.items():
        node = nodes.get(nid) or {}
        cf = node.get("callFrame") or {}
        fn = str(cf.get("functionName") or "(anonymous)")
        url = str(cf.get("url") or "(internal)")
        if fn in ("(root)", "(program)", "(idle)"):
            continue
        rows.append({
            "file": url,
            "line": int(cf.get("lineNumber") or 0) + 1,
            "function": fn,
            "self_ms": round(us / 1000.0, 3),
            "self_pct": round(us / total_us * 100.0, 2),
        })
    rows.sort(key=lambda r: -r["self_ms"])
    return {
        "total_ms": round(total_us / 1000.0, 3),
        "hotspots_self": rows[:top_n],
    }


# ---------------------------------------------------------------------------
# MAP-Elites archive & formatting
# ---------------------------------------------------------------------------

def _empty_archive() -> Dict[str, Any]:
    return {"cells": {}, "candidates": [], "bestOverall": None}


def _update_archive(archive: Dict[str, Any], rec: Dict[str, Any]) -> None:
    archive.setdefault("candidates", []).append(rec)
    if rec.get("verdict") not in ("IMPROVED", "TENTATIVE_IMPROVEMENT", "NEUTRAL"):
        return
    cell_key = f"{rec['diffBucket']}:{rec['memBucket']}"
    cells = archive.setdefault("cells", {})
    cur = cells.get(cell_key)
    if cur is None or float(rec.get("speedup") or 0.0) > float(cur.get("speedup") or 0.0):
        cells[cell_key] = {
            "id": rec["id"],
            "speedup": rec["speedup"],
            "medianMs": rec["candidateMedianMs"],
            "memRatio": rec["memRatio"],
            "changedLines": rec["changedLines"],
            "verdict": rec["verdict"],
            "label": rec.get("label", ""),
        }
    best = archive.get("bestOverall")
    if best is None or float(rec.get("speedup") or 0.0) > float(best.get("speedup") or 0.0):
        archive["bestOverall"] = {
            "id": rec["id"],
            "cell": cell_key,
            "speedup": rec["speedup"],
            "medianMs": rec["candidateMedianMs"],
            "verdict": rec["verdict"],
            "label": rec.get("label", ""),
        }


def _format_profile_markdown(prof: Dict[str, Any]) -> str:
    lines = [
        f"### Perf Gym Profile (`{prof.get('lang', '?')}`)",
        "",
        f"- **Command:** `{prof.get('command', '')}`",
        f"- **Total CPU/wall time:** `{prof.get('totalMs', 0):.2f} ms`",
    ]
    if prof.get("tracemallocPeakKb"):
        lines.append(f"- **Peak Python traced memory:** `{prof['tracemallocPeakKb']:.2f} KB`")
    res = prof.get("resources") or {}
    if res.get("peak_rss_kb"):
        lines.append(f"- **Peak RSS:** `{res['peak_rss_kb']:.2f} KB`")
    hot = prof.get("hotspotsSelf") or []
    if hot:
        lines.extend(["", "**Top Hotspots (by self time):**", "", "| Function | Location | Self ms | Self % |", "| --- | --- | --- | --- |"])
        for h in hot[:10]:
            loc = f"`{Path(str(h.get('file', '?'))).name}:{h.get('line', 0)}`"
            lines.append(f"| `{h.get('function', '?')}` | {loc} | {h.get('self_ms', 0):.2f} | {h.get('self_pct', 0):.1f}% |")
    allocs = prof.get("topAllocs") or []
    if allocs:
        lines.extend(["", "**Top Memory Allocations:**", "", "| Location | Size KB | Count |", "| --- | --- | --- |"])
        for a in allocs[:5]:
            loc = f"`{Path(str(a.get('file', '?'))).name}:{a.get('line', 0)}`"
            lines.append(f"| {loc} | {a.get('size_kb', 0):.2f} | {a.get('count', 0)} |")
    return "\n".join(lines)


def _format_eval_markdown(rec: Dict[str, Any]) -> str:
    lines = [
        f"### Perf Gym Candidate `{rec['id']}` — **{rec['verdict']}**",
        "",
        f"- **Cell:** `{rec.get('diffBucket', '?')}:{rec.get('memBucket', '?')}` ({rec.get('changedLines', 0)} changed lines)",
        f"- **Speedup:** `{rec.get('speedup', 1.0):.3f}x` (95% CI `[{rec.get('ciLow', 1.0):.3f}x, {rec.get('ciHigh', 1.0):.3f}x]`, permutation `p={rec.get('pValue', 1.0):.4g}`)",
        f"- **Latency (p50):** baseline `{rec.get('baselineMedianMs', 0):.2f} ms` (CV `{rec.get('baselineCvPct', 0):.1f}%`) -> candidate `{rec.get('candidateMedianMs', 0):.2f} ms`",
        f"- **Tail (p95 / p99):** baseline `{rec.get('baselineP95Ms', 0):.2f} / {rec.get('baselineP99Ms', 0):.2f} ms` -> candidate `{rec.get('candidateP95Ms', 0):.2f} / {rec.get('candidateP99Ms', 0):.2f} ms` (p95 `{rec.get('p95RegressionPct', 0):+.1f}%`)",
        f"- **Memory:** ratio `{rec.get('memRatio', 1.0):.3f}x` ({rec.get('memRegressionPct', 0):+.1f}%)",
    ]
    if rec.get("label"):
        lines.append(f"- **Label:** {rec['label']}")
    if rec.get("reason"):
        lines.append(f"- **Reason:** {rec['reason']}")
    ce = rec.get("counterexample")
    if isinstance(ce, dict):
        lines.extend([
            "",
            "**Shrunk Equivalence Counterexample:**",
            f"- **Kind:** `{ce.get('kind', '?')}`",
            f"- **Minimal args:** `{ce.get('minimalArgsFormatted', '?')}`",
            f"- **Oracle:** `{json.dumps(ce.get('oracleOutcome', {}), ensure_ascii=False)}`",
            f"- **Candidate:** `{json.dumps(ce.get('candidateOutcome', {}), ensure_ascii=False)}`",
        ])
    return "\n".join(lines)


def _format_status_markdown(archive: Dict[str, Any], cfg: Optional[Dict[str, Any]]) -> str:
    lines = ["### Perf Gym MAP-Elites Status", ""]
    best = archive.get("bestOverall")
    if best:
        lines.append(f"- **Best overall:** `{best['id']}` (`{best['speedup']:.3f}x`, `{best['verdict']}`, cell `{best['cell']}`)")
    else:
        lines.append("- **Best overall:** none yet")
    if cfg and cfg.get("baselineCalibration"):
        bc = cfg["baselineCalibration"]
        lines.append(f"- **Baseline:** `{bc.get('median_ms', 0):.2f} ms` (CV `{bc.get('cv_pct', 0):.1f}%`, RSS `{bc.get('median_mem_kb', 0):.1f} KB`)")
    lines.extend(["", "| diff \\ mem | `lower_mem` | `same_mem` | `tradeoff_mem` |", "| --- | --- | --- | --- |"])
    cells = archive.get("cells") or {}
    for db in ("tiny", "moderate", "structural"):
        row = [f"**{db}**"]
        for mb in ("lower_mem", "same_mem", "tradeoff_mem"):
            c = cells.get(f"{db}:{mb}")
            row.append(f"`{c['id']}` {c['speedup']:.2f}x" if c else "-")
        lines.append("| " + " | ".join(row) + " |")
    cands = archive.get("candidates") or []
    if cands:
        lines.extend(["", "**Recent Candidates:**"])
        for rec in cands[-8:]:
            lines.append(f"- `{rec['id']}` `{rec['verdict']}` speedup=`{rec.get('speedup', 0):.3f}x` lines={rec.get('changedLines', 0)} {rec.get('label', '')}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Subcommand implementations
# ---------------------------------------------------------------------------

def cmd_doctor(args: argparse.Namespace) -> int:
    root = resolve_repo_root(Path(args.repo))
    vg_bin = _resolve_verigate_bin(args.verigate_bin)
    payload = {
        "ok": bool(shutil.which("git")),
        "version": __version__,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "repoRoot": str(root),
        "headSha": resolve_head_sha(root),
        "stateDir": str(state_dir_for_repo(root)),
        "git": shutil.which("git"),
        "node": shutil.which("node"),
        "timeBin": "/usr/bin/time" if Path("/usr/bin/time").is_file() else None,
        "verigate": vg_bin,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Perf Gym {__version__}")
        print(f"Python:   {payload['python']}")
        print(f"Repo:     {payload['repoRoot']} ({payload['headSha']})")
        print(f"State:    {payload['stateDir']}")
        print(f"Time:     {payload['timeBin'] or 'not found'}")
        print(f"Node:     {payload['node'] or 'not found'}")
        print(f"Verigate: {payload['verigate'] or 'not found (install verigate for equiv gating)'}")
    return 0 if payload["ok"] else 1


def cmd_init(args: argparse.Namespace) -> int:
    root = resolve_repo_root(Path(args.repo))
    sdir = state_dir_for_repo(root)
    sdir.mkdir(parents=True, exist_ok=True)
    snap = save_pre_session_snapshot(root, sdir)

    base_dir = sdir / "sandboxes" / "baseline"
    err = extract_git_archive(root, "HEAD", base_dir)
    if err:
        sys.stderr.write(f"perf-gym init: error extracting baseline archive: {err}\n")
        return 2

    if args.setup_cmd:
        rc, out, serr = _run_hook(args.setup_cmd, base_dir, root, timeout=args.timeout)
        if rc != 0:
            sys.stderr.write(f"perf-gym init: setup_cmd failed ({rc}): {(serr or out)[-400:]}\n")
            return 2

    if args.test_cmd:
        rc, out, serr = _run_hook(args.test_cmd, base_dir, root, timeout=args.timeout)
        if rc != 0:
            sys.stderr.write(f"perf-gym init: baseline test_cmd failed ({rc}): {(serr or out)[-400:]}\n")
            return 2

    cal_samples: List[float] = []
    cal_mems: List[float] = []
    for _ in range(max(0, args.warmup)):
        ok, _, _, _, e = _run_bench_once(args.bench_cmd, base_dir, root, timeout=args.timeout)
        if not ok:
            sys.stderr.write(f"perf-gym init: baseline warmup failed: {e}\n")
            return 2
    for _ in range(max(1, args.runs)):
        ok, ems, mk, _, e = _run_bench_once(args.bench_cmd, base_dir, root, timeout=args.timeout)
        if not ok:
            sys.stderr.write(f"perf-gym init: baseline benchmark failed: {e}\n")
            return 2
        cal_samples.append(round(ems, 4))
        cal_mems.append(round(mk, 2))
    cal_summary = summarize_samples(cal_samples, cal_mems)

    cfg: Dict[str, Any] = {
        "repoRoot": str(root),
        "headSha": snap["headSha"],
        "benchCmd": args.bench_cmd,
        "testCmd": args.test_cmd,
        "setupCmd": args.setup_cmd,
        "teardownCmd": args.teardown_cmd,
        "equivFile": args.equiv_file,
        "equivFn": args.equiv_fn,
        "equivArgs": args.equiv_args,
        "equivPrecondition": args.equiv_precondition,
        "equivCases": args.equiv_cases,
        "equivCmd": args.equiv_cmd,
        "verigateBin": args.verigate_bin,
        "warmup": args.warmup,
        "runs": args.runs,
        "minSpeedup": args.min_speedup,
        "alpha": args.alpha,
        "maxCvPct": args.max_cv_pct,
        "maxMemRegressionPct": args.max_mem_regression_pct,
        "maxP95RegressionPct": args.max_p95_regression_pct,
        "timeout": args.timeout,
        "baselineCalibration": cal_summary,
    }
    _write_json(sdir / "config.json", cfg)
    _write_json(sdir / "archive.json", _empty_archive())
    if (sdir / "history.jsonl").exists():
        (sdir / "history.jsonl").unlink()

    if args.json:
        print(json.dumps({"ok": True, "stateDir": str(sdir), "config": cfg}, indent=2))
    else:
        print(f"Initialized perf-gym session at {sdir}")
        print(f"Baseline: median={cal_summary['median_ms']:.2f}ms p95={cal_summary['p95_ms']:.2f}ms cv={cal_summary['cv_pct']:.1f}% rss={cal_summary['median_mem_kb']:.1f}KB")
    return 0


def cmd_profile(args: argparse.Namespace) -> int:
    root = resolve_repo_root(Path(args.repo))
    sdir = state_dir_for_repo(root)
    sdir.mkdir(parents=True, exist_ok=True)
    cmd_parts = shlex.split(args.profile_cmd)
    lang = _detect_profile_lang(cmd_parts, args.lang)
    top_n = max(1, int(args.top))
    prof_out: Dict[str, Any] = {
        "ok": False,
        "lang": lang,
        "command": args.profile_cmd,
        "totalMs": 0.0,
        "hotspotsSelf": [],
        "hotspotsCum": [],
        "topAllocs": [],
        "resources": {},
    }

    if lang == "python":
        wrapper = sdir / "_py_profile_wrapper.py"
        wrapper.write_text(_PY_PROFILE_WRAPPER, encoding="utf-8")
        sub_args = cmd_parts[1:]
        if not sub_args:
            sys.stderr.write("perf-gym profile: python command missing script/-m/-c\n")
            return 2
        if sub_args[0] == "-m" and len(sub_args) >= 2:
            mode, target, rest = f"module:{top_n}", sub_args[1], sub_args[2:]
        elif sub_args[0] == "-c" and len(sub_args) >= 2:
            mode, target, rest = f"code:{top_n}", sub_args[1], sub_args[2:]
        else:
            mode, target, rest = f"script:{top_n}", sub_args[0], sub_args[1:]
        res = subprocess.run(
            [sys.executable, str(wrapper), mode, target, *rest],
            cwd=str(root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=args.timeout,
        )
        marker = "__PERF_GYM_PROF__:"
        idx = res.stderr.rfind(marker)
        if idx < 0:
            sys.stderr.write(f"perf-gym profile: failed to capture python profile: {res.stderr[-400:]}\n")
            return 2
        raw_json = res.stderr[idx + len(marker) :].strip().splitlines()[0]
        parsed = json.loads(raw_json)
        prof_out.update({
            "ok": bool(parsed.get("ok")),
            "error": parsed.get("error"),
            "totalMs": float(parsed.get("total_ms") or 0.0),
            "tracemallocCurrentKb": float(parsed.get("tracemalloc_current_kb") or 0.0),
            "tracemallocPeakKb": float(parsed.get("tracemalloc_peak_kb") or 0.0),
            "hotspotsSelf": parsed.get("hotspots_self") or [],
            "hotspotsCum": parsed.get("hotspots_cum") or [],
            "topAllocs": parsed.get("top_allocs") or [],
        })
    elif lang == "node":
        prof_dir = Path(tempfile.mkdtemp(prefix="perf_gym_node_"))
        try:
            node_cmd = [cmd_parts[0], "--cpu-prof", "--cpu-prof-dir", str(prof_dir), *cmd_parts[1:]]
            t0 = time.perf_counter()
            res = subprocess.run(
                node_cmd,
                cwd=str(root),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=args.timeout,
            )
            wall_ms = (time.perf_counter() - t0) * 1000.0
            profiles = sorted(prof_dir.glob("*.cpuprofile"))
            if not profiles:
                sys.stderr.write(f"perf-gym profile: node produced no .cpuprofile (rc={res.returncode}): {res.stderr[-400:]}\n")
                return 2
            parsed_node = _parse_cpuprofile(profiles[0], top_n)
            prof_out.update({
                "ok": res.returncode == 0,
                "totalMs": parsed_node["total_ms"] or round(wall_ms, 3),
                "hotspotsSelf": parsed_node["hotspots_self"],
            })
        finally:
            shutil.rmtree(prof_dir, ignore_errors=True)
    else:
        ok, ems, mk, resources, err = _run_bench_once(args.profile_cmd, root, root, timeout=args.timeout)
        prof_out.update({
            "ok": ok,
            "error": err or None,
            "totalMs": round(ems, 3),
            "peakMemKb": round(mk, 2),
            "resources": resources,
        })

    _write_json(sdir / "profile.json", prof_out)
    md = _format_profile_markdown(prof_out)
    (sdir / "profile.md").write_text(md + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(prof_out, indent=2))
    else:
        print(md)
    return 0 if prof_out["ok"] else 1


def cmd_bench(args: argparse.Namespace) -> int:
    root = resolve_repo_root(Path(args.repo))
    samples: List[float] = []
    mems: List[float] = []
    for _ in range(max(0, args.warmup)):
        ok, _, _, _, e = _run_bench_once(args.bench_cmd, root, root, timeout=args.timeout)
        if not ok:
            sys.stderr.write(f"perf-gym bench: warmup failed: {e}\n")
            return 1
    for _ in range(max(1, args.runs)):
        ok, ems, mk, _, e = _run_bench_once(args.bench_cmd, root, root, timeout=args.timeout)
        if not ok:
            sys.stderr.write(f"perf-gym bench: run failed: {e}\n")
            return 1
        samples.append(round(ems, 4))
        mems.append(round(mk, 2))
    summary = summarize_samples(samples, mems)
    out = {"ok": True, "samplesMs": samples, "samplesMemKb": mems, **summary}
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"median={summary['median_ms']:.2f}ms p95={summary['p95_ms']:.2f}ms cv={summary['cv_pct']:.1f}% rss={summary['median_mem_kb']:.1f}KB")
    return 0


def cmd_eval_candidate(args: argparse.Namespace) -> int:
    root = resolve_repo_root(Path(args.repo))
    sdir = state_dir_for_repo(root)
    cfg = _read_json(sdir / "config.json")
    if not cfg:
        sys.stderr.write("perf-gym eval-candidate: no session config found; run `perf-gym init` first.\n")
        return 2
    archive = _read_json(sdir / "archive.json") or _empty_archive()
    cand_num = len(archive.get("candidates") or []) + 1
    cand_id = args.id or f"c{cand_num:03d}"

    if args.patch:
        patch_text = Path(args.patch).read_text(encoding="utf-8")
    else:
        patch_text = extract_worktree_patch(root)
    changed_lines = count_patch_lines(patch_text)
    cand_dir_patches = sdir / "candidates"
    cand_dir_patches.mkdir(parents=True, exist_ok=True)
    patch_path = cand_dir_patches / f"{cand_id}.patch"
    patch_path.write_text(patch_text, encoding="utf-8")

    base_dir = sdir / "sandboxes" / "baseline"
    if not base_dir.is_dir():
        extract_git_archive(root, "HEAD", base_dir)
        if cfg.get("setupCmd"):
            _run_hook(cfg["setupCmd"], base_dir, root, timeout=cfg.get("timeout", 120))

    cand_dir = sdir / "sandboxes" / f"cand_{cand_id}"
    err_arch = extract_git_archive(root, "HEAD", cand_dir)
    if err_arch:
        sys.stderr.write(f"perf-gym eval-candidate: archive failed: {err_arch}\n")
        return 2

    if patch_text.strip():
        ap = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", str(patch_path)],
            cwd=str(cand_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        if ap.returncode != 0:
            sys.stderr.write(f"perf-gym eval-candidate: git apply failed: {ap.stderr.strip()}\n")
            return 2

    teardown_cmd = cfg.get("teardownCmd")
    timeout = int(cfg.get("timeout") or 120)
    tests_ok = True
    equiv_ok = True
    bench_ok = True
    reason = ""
    counterexample: Optional[Dict[str, Any]] = None
    bench_res: Dict[str, Any] = {}

    try:
        if cfg.get("setupCmd"):
            rc_s, out_s, err_s = _run_hook(cfg["setupCmd"], cand_dir, root, timeout=timeout)
            if rc_s != 0:
                tests_ok = False
                reason = f"setup_cmd failed ({rc_s}): {(err_s or out_s)[-300:]}"

        # Stage 1: Fast-fail tests
        if tests_ok and cfg.get("testCmd"):
            sys.stderr.write(f"[perf-gym {cand_id}] Stage 1/3: running tests...\n")
            sys.stderr.flush()
            rc_t, out_t, err_t = _run_hook(cfg["testCmd"], cand_dir, root, timeout=timeout)
            if rc_t != 0:
                tests_ok = False
                reason = f"Tests failed ({rc_t}): {(err_t or out_t)[-300:]}"

        # Stage 2: Differential equivalence gate
        if tests_ok and not args.skip_equiv:
            if cfg.get("equivCmd"):
                sys.stderr.write(f"[perf-gym {cand_id}] Stage 2/3: running custom equiv-cmd...\n")
                sys.stderr.flush()
                rc_e, out_e, err_e = _run_hook(
                    cfg["equivCmd"],
                    cand_dir,
                    root,
                    timeout=timeout,
                    extra_env={"PERF_GYM_BASELINE_DIR": str(base_dir), "PERF_GYM_CANDIDATE_DIR": str(cand_dir)},
                )
                if rc_e != 0:
                    equiv_ok = False
                    reason = f"equiv_cmd failed ({rc_e}): {(err_e or out_e)[-300:]}"
            elif cfg.get("equivFile") and cfg.get("equivFn"):
                vg_bin = _resolve_verigate_bin(args.verigate_bin or cfg.get("verigateBin"))
                if not vg_bin:
                    equiv_ok = False
                    reason = "verigate binary not found for equiv check (pass --verigate-bin or --skip-equiv)"
                else:
                    sys.stderr.write(f"[perf-gym {cand_id}] Stage 2/3: running verigate equiv...\n")
                    sys.stderr.flush()
                    eq_rel = str(cfg["equivFile"])
                    eq_cmd = [
                        vg_bin,
                        "equiv",
                        "--repo",
                        str(cand_dir),
                        "--ref-file",
                        str(base_dir / eq_rel),
                        "--cand-file",
                        str(cand_dir / eq_rel),
                        "--fn",
                        str(cfg["equivFn"]),
                        "--cases",
                        str(int(cfg.get("equivCases") or 200)),
                        "--strict",
                        "--json",
                    ]
                    if cfg.get("equivArgs"):
                        eq_cmd.extend(["--args", str(cfg["equivArgs"])])
                    if cfg.get("equivPrecondition"):
                        eq_cmd.extend(["--precondition", str(cfg["equivPrecondition"])])
                    eq_run = subprocess.run(
                        eq_cmd,
                        cwd=str(cand_dir),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=max(60, timeout),
                    )
                    try:
                        eq_data = json.loads(eq_run.stdout)
                    except json.JSONDecodeError:
                        eq_data = {"ok": False, "status": "HARNESS_ERROR", "reason": (eq_run.stderr or eq_run.stdout)[-300:]}
                    if not eq_data.get("ok"):
                        equiv_ok = False
                        reason = f"Equivalence {eq_data.get('status', 'DIVERGED')}: {eq_data.get('reason', '')}"
                        if isinstance(eq_data.get("counterexample"), dict):
                            counterexample = eq_data["counterexample"]

        # Stage 3: Interleaved A/B benchmark
        if tests_ok and equiv_ok:
            if not patch_text.strip():
                bench_res = {
                    "ok": True,
                    "baseline": cfg.get("baselineCalibration") or {},
                    "candidate": cfg.get("baselineCalibration") or {},
                    "speedup": 1.0,
                    "ciLow": 1.0,
                    "ciHigh": 1.0,
                    "pValue": 1.0,
                    "memRatio": 1.0,
                    "memRegressionPct": 0.0,
                }
                reason = "Empty patch (no changes vs baseline)."
            else:
                warmup = args.warmup if args.warmup is not None else int(cfg.get("warmup") or 2)
                runs = args.runs if args.runs is not None else int(cfg.get("runs") or 7)
                sys.stderr.write(f"[perf-gym {cand_id}] Stage 3/3: interleaved A/B bench (warmup={warmup}, runs={runs})...\n")
                sys.stderr.flush()
                bench_res = _run_interleaved_ab(
                    str(cfg["benchCmd"]),
                    base_dir,
                    cand_dir,
                    root,
                    warmup=warmup,
                    runs=runs,
                    timeout=timeout,
                )
                if not bench_res.get("ok"):
                    bench_ok = False
                    reason = str(bench_res.get("error") or "Benchmark failed")
    finally:
        if teardown_cmd:
            _run_hook(teardown_cmd, cand_dir, root, timeout=60)
        shutil.rmtree(cand_dir, ignore_errors=True)

    b_sum = bench_res.get("baseline") or {}
    c_sum = bench_res.get("candidate") or {}
    speedup = float(bench_res.get("speedup") or 0.0)
    ci_low = float(bench_res.get("ciLow") or 0.0)
    ci_high = float(bench_res.get("ciHigh") or 0.0)
    p_val = float(bench_res.get("pValue") or 1.0)
    mem_ratio = float(bench_res.get("memRatio") or 1.0)
    mem_reg_pct = float(bench_res.get("memRegressionPct") or 0.0)
    p95_speedup = float(bench_res.get("p95Speedup") or 1.0)
    p95_ratio = float(bench_res.get("p95Ratio") or 1.0)
    p95_reg_pct = float(bench_res.get("p95RegressionPct") or 0.0)
    base_cv = float(b_sum.get("cv_pct") or 0.0)
    max_mem_reg = float(cfg.get("maxMemRegressionPct") or 20.0)
    max_p95_reg = float(cfg.get("maxP95RegressionPct") or 25.0)

    verdict = classify_perf_verdict(
        tests_ok=tests_ok,
        equiv_ok=equiv_ok,
        bench_ok=bench_ok,
        speedup=speedup,
        ci_low=ci_low,
        ci_high=ci_high,
        p_value=p_val,
        base_cv_pct=base_cv,
        mem_regression_pct=mem_reg_pct,
        min_speedup=float(cfg.get("minSpeedup") or 1.05),
        alpha=float(cfg.get("alpha") or 0.05),
        max_cv_pct=float(cfg.get("maxCvPct") or 15.0),
        max_mem_regression_pct=max_mem_reg,
        p95_regression_pct=p95_reg_pct,
        max_p95_regression_pct=max_p95_reg,
    )
    if verdict == "REGRESSED_TAIL" and not reason:
        reason = (
            f"p95 tail latency regressed {p95_reg_pct:+.1f}% "
            f"(baseline {float(b_sum.get('p95_ms') or 0.0):.2f}ms -> "
            f"candidate {float(c_sum.get('p95_ms') or 0.0):.2f}ms, max +{max_p95_reg:.1f}%)"
        )
    elif verdict == "REGRESSED_MEMORY" and not reason:
        reason = f"median peak memory regressed {mem_reg_pct:+.1f}% (max +{max_mem_reg:.1f}%)"

    rec: Dict[str, Any] = {
        "id": cand_id,
        "label": args.label or "",
        "parent": args.parent or "",
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
        "patchPath": str(patch_path),
        "changedLines": changed_lines,
        "diffBucket": diff_bucket(changed_lines),
        "memBucket": mem_bucket(mem_ratio),
        "verdict": verdict,
        "reason": reason,
        "testsOk": tests_ok,
        "equivOk": equiv_ok,
        "benchOk": bench_ok,
        "speedup": speedup,
        "ciLow": ci_low,
        "ciHigh": ci_high,
        "pValue": p_val,
        "baselineMedianMs": float(b_sum.get("median_ms") or 0.0),
        "baselineP95Ms": float(b_sum.get("p95_ms") or 0.0),
        "baselineP99Ms": float(b_sum.get("p99_ms") or 0.0),
        "baselineCvPct": base_cv,
        "candidateMedianMs": float(c_sum.get("median_ms") or 0.0),
        "candidateP95Ms": float(c_sum.get("p95_ms") or 0.0),
        "candidateP99Ms": float(c_sum.get("p99_ms") or 0.0),
        "p95Speedup": p95_speedup,
        "p95Ratio": p95_ratio,
        "p95RegressionPct": p95_reg_pct,
        "memRatio": mem_ratio,
        "memRegressionPct": mem_reg_pct,
        "counterexample": counterexample,
    }
    _update_archive(archive, rec)
    _write_json(sdir / "archive.json", archive)
    _append_jsonl(sdir / "history.jsonl", rec)

    sys.stderr.write(f"[perf-gym {cand_id}] {verdict} speedup={speedup:.3f}x p={p_val:.4g} p95={p95_reg_pct:+.1f}%\n")
    sys.stderr.flush()
    if args.json:
        print(json.dumps(rec, indent=2))
    else:
        print(_format_eval_markdown(rec))
    return 0 if verdict in ("IMPROVED", "TENTATIVE_IMPROVEMENT", "NEUTRAL") else 1


def cmd_select(args: argparse.Namespace) -> int:
    root = resolve_repo_root(Path(args.repo))
    sdir = state_dir_for_repo(root)
    archive = _read_json(sdir / "archive.json") or _empty_archive()
    prof = _read_json(sdir / "profile.json")
    cells = archive.get("cells") or {}
    strategy = args.strategy

    selected: Optional[Dict[str, Any]] = None
    if cells:
        cell_list = list(cells.items())
        if strategy == "elite":
            cell_list.sort(key=lambda kv: -float(kv[1].get("speedup") or 0.0))
            selected = cell_list[0][1]
        elif strategy == "explore":
            # Favor tiny/lower_mem cells with fewest candidates tried
            cands = archive.get("candidates") or []
            counts: Dict[str, int] = {}
            for c in cands:
                ck = f"{c.get('diffBucket')}:{c.get('memBucket')}"
                counts[ck] = counts.get(ck, 0) + 1
            cell_list.sort(key=lambda kv: (counts.get(kv[0], 0), -float(kv[1].get("speedup") or 0.0)))
            selected = cell_list[0][1]
        else:
            # Balanced: alternate between best overall and most diverse elite
            n = len(archive.get("candidates") or [])
            cell_list.sort(key=lambda kv: -float(kv[1].get("speedup") or 0.0))
            selected = cell_list[0][1] if (n % 2 == 0 or len(cell_list) == 1) else cell_list[1][1]

    graveyard = [
        c for c in (archive.get("candidates") or [])
        if c.get("verdict") in ("BROKEN_TESTS", "BROKEN_EQUIV", "REGRESSED", "REGRESSED_MEMORY", "REGRESSED_TAIL")
    ][-8:]

    lines = ["# Perf Gym Parent Selection Brief", ""]
    if selected:
        lines.append(f"**Selected Parent:** `{selected['id']}` (`{selected['speedup']:.3f}x`, `{selected['verdict']}`, {selected['changedLines']} changed lines)")
    else:
        lines.append("**Selected Parent:** `baseline` (no valid elites yet)")
    if prof and prof.get("hotspotsSelf"):
        lines.extend(["", "## Hotspots (from profile)"])
        for h in prof["hotspotsSelf"][:5]:
            lines.append(f"- `{h.get('function', '?')}` (`{Path(str(h.get('file', '?'))).name}:{h.get('line', 0)}`) — {h.get('self_pct', 0):.1f}% self time")
    if graveyard:
        lines.extend(["", "## Rejected Graveyard (Do Not Repeat)"])
        for g in graveyard:
            extra = ""
            ce = g.get("counterexample")
            if isinstance(ce, dict):
                extra = f" — counterexample: `{ce.get('minimalArgsFormatted', '?')}`"
            lines.append(f"- `{g['id']}` `{g['verdict']}` {g.get('label', '')}: {g.get('reason', '')}{extra}")

    md = "\n".join(lines) + "\n"
    brief_path = sdir / "parent_brief.md"
    brief_path.write_text(md, encoding="utf-8")
    if args.json:
        print(json.dumps({"selected": selected, "briefPath": str(brief_path), "graveyardCount": len(graveyard)}, indent=2))
    else:
        print(md)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    root = resolve_repo_root(Path(args.repo))
    sdir = state_dir_for_repo(root)
    archive = _read_json(sdir / "archive.json") or _empty_archive()
    cfg = _read_json(sdir / "config.json")
    if args.json:
        print(json.dumps({"stateDir": str(sdir), "config": cfg, "archive": archive}, indent=2))
    else:
        print(_format_status_markdown(archive, cfg))
    return 0


def cmd_promote(args: argparse.Namespace) -> int:
    root = resolve_repo_root(Path(args.repo))
    sdir = state_dir_for_repo(root)
    archive = _read_json(sdir / "archive.json") or _empty_archive()
    target = next((c for c in (archive.get("candidates") or []) if c.get("id") == args.id), None)
    if not target:
        sys.stderr.write(f"perf-gym promote: candidate `{args.id}` not found.\n")
        return 1
    if target.get("verdict") in ("BROKEN_TESTS", "BROKEN_EQUIV", "BROKEN_BENCH"):
        sys.stderr.write(f"perf-gym promote: refusing to promote `{args.id}` with verdict `{target['verdict']}`.\n")
        return 1
    patch_path = Path(str(target["patchPath"]))
    if not patch_path.is_file():
        sys.stderr.write(f"perf-gym promote: patch file missing: {patch_path}\n")
        return 1
    patch_text = patch_path.read_text(encoding="utf-8")
    _run_git(root, ["checkout", "--", "."])
    if patch_text.strip():
        ap = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", str(patch_path)],
            cwd=str(root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        if ap.returncode != 0:
            sys.stderr.write(f"perf-gym promote: git apply failed: {ap.stderr.strip()}\n")
            return 1
    if args.json:
        print(json.dumps({"ok": True, "promoted": args.id, "verdict": target["verdict"], "speedup": target["speedup"]}, indent=2))
    else:
        print(f"Promoted `{args.id}` ({target['verdict']}, {target['speedup']:.3f}x) into {root}")
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    root = resolve_repo_root(Path(args.repo))
    sdir = state_dir_for_repo(root)
    snap_dir = sdir / "snapshot"
    meta = _read_json(snap_dir / "meta.json")
    if not meta:
        sys.stderr.write("perf-gym rollback: no pre-session snapshot found.\n")
        return 1
    _run_git(root, ["checkout", "--", "."])
    patch_path = snap_dir / "worktree.patch"
    if meta.get("hadWorktreePatch") and patch_path.is_file():
        ap = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", str(patch_path)],
            cwd=str(root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        if ap.returncode != 0:
            sys.stderr.write(f"perf-gym rollback: failed to reapply pre-session patch: {ap.stderr.strip()}\n")
            return 1
    if args.json:
        print(json.dumps({"ok": True, "restoredHead": meta.get("headSha"), "reappliedPatch": bool(meta.get("hadWorktreePatch"))}, indent=2))
    else:
        print(f"Rolled back {root} to pre-session snapshot ({meta.get('headSha')}).")
    return 0


# ---------------------------------------------------------------------------
# CLI parser
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="perf-gym", description="Profiler-guided, equivalence-checked evolutionary performance optimization.")
    sub = p.add_subparsers(dest="command", required=True)

    doc = sub.add_parser("doctor", help="Check runtime tools and verigate availability.")
    doc.add_argument("--repo", default=".")
    doc.add_argument("--verigate-bin", default=None)
    doc.add_argument("--json", action="store_true")

    ini = sub.add_parser("init", help="Snapshot repo, create isolated baseline sandbox, and calibrate noise floor.")
    ini.add_argument("--repo", default=".")
    ini.add_argument("--bench-cmd", required=True)
    ini.add_argument("--test-cmd", default=None)
    ini.add_argument("--setup-cmd", default=None)
    ini.add_argument("--teardown-cmd", default=None)
    ini.add_argument("--equiv-file", default=None)
    ini.add_argument("--equiv-fn", default=None)
    ini.add_argument("--equiv-args", default=None)
    ini.add_argument("--equiv-precondition", default=None)
    ini.add_argument("--equiv-cases", type=int, default=200)
    ini.add_argument("--equiv-cmd", default=None)
    ini.add_argument("--verigate-bin", default=None)
    ini.add_argument("--warmup", type=int, default=2)
    ini.add_argument("--runs", type=int, default=7)
    ini.add_argument("--min-speedup", type=float, default=1.05)
    ini.add_argument("--alpha", type=float, default=0.05)
    ini.add_argument("--max-cv-pct", type=float, default=15.0)
    ini.add_argument("--max-mem-regression-pct", type=float, default=20.0)
    ini.add_argument("--max-p95-regression-pct", type=float, default=25.0)
    ini.add_argument("--timeout", type=int, default=120)
    ini.add_argument("--json", action="store_true")

    prof = sub.add_parser("profile", help="Profile a workload (cProfile+tracemalloc, V8 cpuprof, or /usr/bin/time).")
    prof.add_argument("--repo", default=".")
    prof.add_argument("--profile-cmd", required=True)
    prof.add_argument("--lang", choices=("auto", "python", "node", "generic"), default="auto")
    prof.add_argument("--top", type=int, default=15)
    prof.add_argument("--timeout", type=int, default=120)
    prof.add_argument("--json", action="store_true")
    prof.add_argument("--markdown", action="store_true")

    bnc = sub.add_parser("bench", help="Run standalone warmup + measured benchmark runs.")
    bnc.add_argument("--repo", default=".")
    bnc.add_argument("--bench-cmd", required=True)
    bnc.add_argument("--warmup", type=int, default=2)
    bnc.add_argument("--runs", type=int, default=7)
    bnc.add_argument("--timeout", type=int, default=120)
    bnc.add_argument("--json", action="store_true")

    ev = sub.add_parser("eval-candidate", help="Evaluate a candidate patch through tests, verigate equiv, and interleaved A/B bench.")
    ev.add_argument("--repo", default=".")
    ev.add_argument("--id", default=None)
    ev.add_argument("--label", default="")
    ev.add_argument("--parent", default="")
    ev.add_argument("--patch", default=None, help="Explicit patch file; defaults to live worktree diff vs HEAD.")
    ev.add_argument("--verigate-bin", default=None)
    ev.add_argument("--skip-equiv", action="store_true")
    ev.add_argument("--warmup", type=int, default=None)
    ev.add_argument("--runs", type=int, default=None)
    ev.add_argument("--json", action="store_true")
    ev.add_argument("--markdown", action="store_true")

    sel = sub.add_parser("select", help="Select next evolutionary parent and write parent_brief.md.")
    sel.add_argument("--repo", default=".")
    sel.add_argument("--strategy", choices=("balanced", "elite", "explore"), default="balanced")
    sel.add_argument("--json", action="store_true")
    sel.add_argument("--markdown", action="store_true")

    st = sub.add_parser("status", help="Show MAP-Elites grid and recent candidate history.")
    st.add_argument("--repo", default=".")
    st.add_argument("--json", action="store_true")
    st.add_argument("--markdown", action="store_true")

    pr = sub.add_parser("promote", help="Apply a validated candidate patch to the live repo.")
    pr.add_argument("--repo", default=".")
    pr.add_argument("--id", required=True)
    pr.add_argument("--json", action="store_true")

    rb = sub.add_parser("rollback", help="Restore the exact pre-session snapshot saved by init.")
    rb.add_argument("--repo", default=".")
    rb.add_argument("--json", action="store_true")

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "doctor": cmd_doctor,
        "init": cmd_init,
        "profile": cmd_profile,
        "bench": cmd_bench,
        "eval-candidate": cmd_eval_candidate,
        "select": cmd_select,
        "status": cmd_status,
        "promote": cmd_promote,
        "rollback": cmd_rollback,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
