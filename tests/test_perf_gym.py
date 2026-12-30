"""Unit and end-to-end tests for perf-gym."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List


REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_PERF_GYM = REPO_ROOT / "bin" / "perf-gym"
SCRIPT_PATH = REPO_ROOT / "skills" / "perf-gym" / "scripts" / "perf_gym.py"

_spec = importlib.util.spec_from_file_location("perf_gym", str(SCRIPT_PATH))
assert _spec and _spec.loader
pg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pg)


def _run_cli(args: List[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(BIN_PERF_GYM), *args],
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=120,
    )


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )


def _init_git_repo(files: Dict[str, str]) -> tempfile.TemporaryDirectory:
    tmp = tempfile.TemporaryDirectory()
    repo = Path(tmp.name)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Perf Gym Test")
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return tmp


_BASE_ALGO = """from typing import List

def unique_count(xs: List[int]) -> int:
    seen = []
    for x in xs:
        if x not in seen:
            seen.append(x)
    return len(seen)
"""

_BASE_TEST = """import unittest
from algo import unique_count

class TestAlgo(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(unique_count([1, 2, 2, 3, 1]), 3)
        self.assertEqual(unique_count([]), 0)
"""

_BASE_BENCH = """import json, time
from algo import unique_count

data = [i % 400 for i in range(4000)]
t0 = time.perf_counter()
res = unique_count(data)
elapsed_ms = (time.perf_counter() - t0) * 1000.0
assert res == 400
print("PERF_GYM_METRIC:" + json.dumps({"elapsed_ms": elapsed_ms, "peak_mem_kb": 1000.0}))
"""


class PerfGymTests(unittest.TestCase):
    def test_01_doctor_and_manifest_version_parity(self) -> None:
        r = _run_cli(["doctor", "--repo", str(REPO_ROOT), "--json"], cwd=REPO_ROOT)
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["version"], pg.__version__)

        manifests = (
            "plugin.json",
            ".claude-plugin/plugin.json",
            ".claude-plugin/marketplace.json",
            ".cursor-plugin/plugin.json",
            ".copilot-plugin/plugin.json",
            ".codex-plugin/plugin.json",
        )
        for rel in manifests:
            m = json.loads((REPO_ROOT / rel).read_text(encoding="utf-8"))
            if rel.endswith("marketplace.json"):
                self.assertEqual(m["plugins"][0]["version"], pg.__version__, rel)
            else:
                self.assertEqual(m["version"], pg.__version__, rel)

    def test_02_init_and_baseline_calibration(self) -> None:
        with _init_git_repo({"algo.py": _BASE_ALGO, "test_algo.py": _BASE_TEST, "bench.py": _BASE_BENCH}) as tmp:
            repo = Path(tmp)
            r = _run_cli(
                [
                    "init", "--repo", str(repo),
                    "--bench-cmd", f"{sys.executable} bench.py",
                    "--test-cmd", f"{sys.executable} -m unittest test_algo.py",
                    "--warmup", "1", "--runs", "5", "--json",
                ],
                cwd=repo,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            d = json.loads(r.stdout)
            self.assertTrue(d["ok"])
            self.assertGreater(d["config"]["baselineCalibration"]["median_ms"], 0.0)

    def test_03_profile_python_cprofile_and_tracemalloc(self) -> None:
        with _init_git_repo({"algo.py": _BASE_ALGO, "bench.py": _BASE_BENCH}) as tmp:
            repo = Path(tmp)
            r = _run_cli(
                ["profile", "--repo", str(repo), "--profile-cmd", f"{sys.executable} bench.py", "--top", "5", "--json"],
                cwd=repo,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            d = json.loads(r.stdout)
            self.assertTrue(d["ok"])
            self.assertEqual(d["lang"], "python")
            self.assertGreater(d["tracemallocPeakKb"], 0.0)
            fns = [h["function"] for h in d["hotspotsSelf"]]
            self.assertTrue(any("unique_count" in fn for fn in fns), fns)

    def test_04_profile_node_cpu_prof(self) -> None:
        if not shutil.which("node"):
            self.skipTest("node not installed")
        js = (
            "function busyLoop() {\n"
            "  let s = 0;\n"
            "  for (let i = 0; i < 4000000; i++) s += i % 7;\n"
            "  return s;\n"
            "}\n"
            "console.log(busyLoop());\n"
        )
        with _init_git_repo({"work.mjs": js}) as tmp:
            repo = Path(tmp)
            r = _run_cli(
                ["profile", "--repo", str(repo), "--profile-cmd", "node work.mjs", "--top", "5", "--json"],
                cwd=repo,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            d = json.loads(r.stdout)
            self.assertEqual(d["lang"], "node")
            self.assertTrue(d["ok"])

    def test_05_eval_candidate_broken_tests_fast_fails(self) -> None:
        with _init_git_repo({"algo.py": _BASE_ALGO, "test_algo.py": _BASE_TEST, "bench.py": _BASE_BENCH}) as tmp:
            repo = Path(tmp)
            _run_cli(
                [
                    "init", "--repo", str(repo),
                    "--bench-cmd", f"{sys.executable} bench.py",
                    "--test-cmd", f"{sys.executable} -m unittest test_algo.py",
                    "--warmup", "1", "--runs", "3",
                ],
                cwd=repo,
            )
            (repo / "algo.py").write_text("from typing import List\ndef unique_count(xs: List[int]) -> int:\n    return 0\n", encoding="utf-8")
            r = _run_cli(["eval-candidate", "--repo", str(repo), "--label", "broken return 0", "--json"], cwd=repo)
            self.assertEqual(r.returncode, 1)
            d = json.loads(r.stdout)
            self.assertEqual(d["verdict"], "BROKEN_TESTS")
            self.assertFalse(d["testsOk"])

    def test_06_eval_candidate_broken_equiv_captures_shrunk_counterexample(self) -> None:
        with _init_git_repo({"algo.py": _BASE_ALGO, "test_algo.py": _BASE_TEST, "bench.py": _BASE_BENCH}) as tmp:
            repo = Path(tmp)
            r_ini = _run_cli(
                [
                    "init", "--repo", str(repo),
                    "--bench-cmd", f"{sys.executable} bench.py",
                    "--test-cmd", f"{sys.executable} -m unittest test_algo.py",
                    "--equiv-file", "algo.py",
                    "--equiv-fn", "unique_count",
                    "--equiv-args", "list[int(-5..20)]",
                    "--equiv-cases", "120",
                    "--warmup", "1", "--runs", "3",
                ],
                cwd=repo,
            )
            self.assertEqual(r_ini.returncode, 0, r_ini.stderr)
            # Passes basic unit test [1,2,2,3,1] and [] but fails on 17!
            (repo / "algo.py").write_text(
                "from typing import List\n"
                "def unique_count(xs: List[int]) -> int:\n"
                "    s = set(xs)\n"
                "    s.discard(17)\n"
                "    return len(s)\n",
                encoding="utf-8",
            )
            r = _run_cli(["eval-candidate", "--repo", str(repo), "--label", "buggy discard 17", "--json"], cwd=repo)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            d = json.loads(r.stdout)
            self.assertEqual(d["verdict"], "BROKEN_EQUIV")
            self.assertTrue(d["testsOk"])
            self.assertFalse(d["equivOk"])
            self.assertIsInstance(d["counterexample"], dict)
            self.assertEqual(d["counterexample"]["minimalArgs"], [[17]])

    def test_07_eval_candidate_improved_interleaved_ab_and_stats(self) -> None:
        with _init_git_repo({"algo.py": _BASE_ALGO, "test_algo.py": _BASE_TEST, "bench.py": _BASE_BENCH}) as tmp:
            repo = Path(tmp)
            _run_cli(
                [
                    "init", "--repo", str(repo),
                    "--bench-cmd", f"{sys.executable} bench.py",
                    "--test-cmd", f"{sys.executable} -m unittest test_algo.py",
                    "--equiv-file", "algo.py",
                    "--equiv-fn", "unique_count",
                    "--equiv-cases", "80",
                    "--warmup", "1", "--runs", "7",
                    "--max-cv-pct", "50.0",
                ],
                cwd=repo,
            )
            (repo / "algo.py").write_text(
                "from typing import List\n"
                "def unique_count(xs: List[int]) -> int:\n"
                "    return len(set(xs))\n",
                encoding="utf-8",
            )
            r = _run_cli(["eval-candidate", "--repo", str(repo), "--label", "use set()", "--json"], cwd=repo)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            d = json.loads(r.stdout)
            self.assertEqual(d["verdict"], "IMPROVED", d)
            self.assertGreater(d["speedup"], 5.0)
            self.assertGreater(d["ciLow"], 1.0)
            self.assertLessEqual(d["pValue"], 0.05)

    def test_08_memory_regression_guard_rejects_bloated_candidate(self) -> None:
        bench_mem = (
            "import json\n"
            "from algo import compute\n"
            "val, mem = compute()\n"
            "print('PERF_GYM_METRIC:' + json.dumps({'elapsed_ms': 10.0 if mem < 5000 else 2.0, 'peak_mem_kb': mem}))\n"
        )
        algo_base = "def compute():\n    return 1, 1000.0\n"
        with _init_git_repo({"algo.py": algo_base, "bench.py": bench_mem}) as tmp:
            repo = Path(tmp)
            _run_cli(
                [
                    "init", "--repo", str(repo),
                    "--bench-cmd", f"{sys.executable} bench.py",
                    "--warmup", "0", "--runs", "5",
                    "--max-mem-regression-pct", "20.0",
                ],
                cwd=repo,
            )
            (repo / "algo.py").write_text("def compute():\n    return 1, 10000.0\n", encoding="utf-8")
            r = _run_cli(["eval-candidate", "--repo", str(repo), "--skip-equiv", "--label", "huge cache", "--json"], cwd=repo)
            self.assertEqual(r.returncode, 1)
            d = json.loads(r.stdout)
            self.assertEqual(d["verdict"], "REGRESSED_MEMORY")

    def test_09_map_elites_grid_diversity_and_select_dossier(self) -> None:
        bench_m = (
            "import json\n"
            "from algo import run\n"
            "ms, mem = run()\n"
            "print('PERF_GYM_METRIC:' + json.dumps({'elapsed_ms': ms, 'peak_mem_kb': mem}))\n"
        )
        algo_base = "def run():\n    return 20.0, 1000.0\n"
        with _init_git_repo({"algo.py": algo_base, "bench.py": bench_m}) as tmp:
            repo = Path(tmp)
            _run_cli(
                ["init", "--repo", str(repo), "--bench-cmd", f"{sys.executable} bench.py", "--warmup", "0", "--runs", "5"],
                cwd=repo,
            )
            # Candidate 1: tiny + lower_mem
            (repo / "algo.py").write_text("def run():\n    return 10.0, 500.0\n", encoding="utf-8")
            _run_cli(["eval-candidate", "--repo", str(repo), "--skip-equiv", "--label", "tiny lower mem"], cwd=repo)

            # Candidate 2: moderate (>15 lines) + same_mem
            pad = "\n".join(f"# opt line {i}" for i in range(20))
            (repo / "algo.py").write_text(f"{pad}\ndef run():\n    return 5.0, 1000.0\n", encoding="utf-8")
            _run_cli(["eval-candidate", "--repo", str(repo), "--skip-equiv", "--label", "moderate faster"], cwd=repo)

            st = json.loads(_run_cli(["status", "--repo", str(repo), "--json"], cwd=repo).stdout)
            cells = st["archive"]["cells"]
            self.assertIn("tiny:lower_mem", cells)
            self.assertIn("moderate:same_mem", cells)
            self.assertEqual(st["archive"]["bestOverall"]["id"], "c002")

            sel = json.loads(_run_cli(["select", "--repo", str(repo), "--strategy", "explore", "--json"], cwd=repo).stdout)
            self.assertTrue(Path(sel["briefPath"]).is_file())
            self.assertIn("Selected Parent", Path(sel["briefPath"]).read_text(encoding="utf-8"))

    def test_10_promote_and_rollback_restore_exact_state(self) -> None:
        with _init_git_repo({"algo.py": _BASE_ALGO, "test_algo.py": _BASE_TEST, "bench.py": _BASE_BENCH}) as tmp:
            repo = Path(tmp)
            _run_cli(
                [
                    "init", "--repo", str(repo),
                    "--bench-cmd", f"{sys.executable} bench.py",
                    "--test-cmd", f"{sys.executable} -m unittest test_algo.py",
                    "--warmup", "1", "--runs", "3",
                ],
                cwd=repo,
            )
            fast_code = "from typing import List\ndef unique_count(xs: List[int]) -> int:\n    return len(set(xs))\n"
            (repo / "algo.py").write_text(fast_code, encoding="utf-8")
            _run_cli(["eval-candidate", "--repo", str(repo), "--id", "winner", "--skip-equiv", "--label", "set"], cwd=repo)
            # Reset worktree manually, then promote `winner`
            _git(repo, "checkout", "--", "algo.py")
            self.assertEqual((repo / "algo.py").read_text(encoding="utf-8"), _BASE_ALGO)
            rp = _run_cli(["promote", "--repo", str(repo), "--id", "winner", "--json"], cwd=repo)
            self.assertEqual(rp.returncode, 0, rp.stderr)
            self.assertEqual((repo / "algo.py").read_text(encoding="utf-8"), fast_code)
            # Rollback restores exact base
            rb = _run_cli(["rollback", "--repo", str(repo), "--json"], cwd=repo)
            self.assertEqual(rb.returncode, 0, rb.stderr)
            self.assertEqual((repo / "algo.py").read_text(encoding="utf-8"), _BASE_ALGO)

    def test_11_teardown_hook_and_setup_cmd_in_isolated_sandbox(self) -> None:
        with _init_git_repo({"algo.py": _BASE_ALGO, "bench.py": _BASE_BENCH}) as tmp:
            repo = Path(tmp)
            setup_log = repo.parent / "pg_setup.log"
            td_log = repo.parent / "pg_td.log"
            try:
                setup_cmd = f"{sys.executable} -c \"import os; open(r'{setup_log}', 'a').write(os.environ['PERF_GYM_SANDBOX_DIR']+'\\n')\""
                td_cmd = f"{sys.executable} -c \"import os; open(r'{td_log}', 'a').write(os.environ['PERF_GYM_SANDBOX_DIR']+'\\n')\""
                _run_cli(
                    [
                        "init", "--repo", str(repo),
                        "--bench-cmd", f"{sys.executable} bench.py",
                        "--setup-cmd", setup_cmd,
                        "--teardown-cmd", td_cmd,
                        "--warmup", "0", "--runs", "2",
                    ],
                    cwd=repo,
                )
                (repo / "algo.py").write_text("from typing import List\ndef unique_count(xs: List[int]) -> int:\n    return len(set(xs))\n", encoding="utf-8")
                _run_cli(["eval-candidate", "--repo", str(repo), "--skip-equiv", "--label", "hook test"], cwd=repo)
                self.assertTrue(setup_log.is_file())
                self.assertTrue(td_log.is_file())
                self.assertIn("cand_c001", td_log.read_text(encoding="utf-8"))
            finally:
                setup_log.unlink(missing_ok=True)
                td_log.unlink(missing_ok=True)

    def test_12_statistics_unit_invariants(self) -> None:
        # macOS time -l parsing (bytes -> KB)
        mac_stderr = (
            "        0.03 real         0.01 user         0.00 sys\n"
            "             9060352  maximum resident set size\n"
            "           175386566  instructions retired\n"
            "             5980568  peak memory footprint\n"
        )
        parsed = pg.parse_time_resources(mac_stderr, platform_name="darwin")
        self.assertAlmostEqual(parsed["peak_rss_kb"], 9060352 / 1024.0, places=1)
        self.assertEqual(parsed["instructions"], 175386566)

        # Linux time -v parsing (already kbytes)
        lin_stderr = "\tMaximum resident set size (kbytes): 12345\n\tUser time (seconds): 0.42\n"
        parsed_lin = pg.parse_time_resources(lin_stderr, platform_name="linux")
        self.assertEqual(parsed_lin["peak_rss_kb"], 12345.0)
        self.assertEqual(parsed_lin["user_s"], 0.42)

        # Permutation p-value & bootstrap CI
        base = [20.0, 21.0, 19.5, 20.5, 20.2, 19.8, 20.1]
        cand = [10.0, 10.2, 9.8, 10.1, 10.0, 9.9, 10.3]
        p = pg.paired_permutation_pvalue(base, cand)
        self.assertLess(p, 0.02)
        sp, lo, hi = pg.bootstrap_speedup_ci(base, cand)
        self.assertGreater(sp, 1.9)
        self.assertGreater(lo, 1.8)
        self.assertLess(hi, 2.2)

        # Identical samples -> p = 1.0, NEUTRAL
        self.assertEqual(pg.paired_permutation_pvalue(base, base), 1.0)
        self.assertEqual(
            pg.classify_perf_verdict(True, True, True, 1.0, 0.99, 1.01, 1.0, 2.0, 0.0),
            "NEUTRAL",
        )
        # Noisy speedup -> TENTATIVE_IMPROVEMENT
        self.assertEqual(
            pg.classify_perf_verdict(True, True, True, 1.3, 0.9, 1.8, 0.12, 25.0, 0.0),
            "TENTATIVE_IMPROVEMENT",
        )
        # Fast median but regressed p95 tail -> REGRESSED_TAIL
        self.assertEqual(
            pg.classify_perf_verdict(True, True, True, 2.0, 1.8, 2.2, 0.01, 2.0, 0.0, p95_regression_pct=30.0, max_p95_regression_pct=25.0),
            "REGRESSED_TAIL",
        )
        s = pg.summarize_samples([5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 40.0])
        self.assertIn("p99_ms", s)
        self.assertGreater(s["p99_ms"], s["p95_ms"])

    def test_13_tail_latency_regression_guard_rejects_spiky_candidate(self) -> None:
        with _init_git_repo({
            "algo.py": "def run():\n    return 'base'\n",
            "bench.py": (
                "import json, pathlib\n"
                "from algo import run\n"
                "mode = run()\n"
                "if mode == 'base':\n"
                "    ms = 10.0\n"
                "else:\n"
                "    cf = pathlib.Path('.cand_count')\n"
                "    n = int(cf.read_text()) + 1 if cf.exists() else 1\n"
                "    cf.write_text(str(n))\n"
                "    ms = 40.0 if n == 7 else 5.0\n"
                "print('PERF_GYM_METRIC:' + json.dumps({'elapsed_ms': ms, 'peak_mem_kb': 1000.0}))\n"
            ),
        }) as tmp:
            repo = Path(tmp)
            _run_cli(
                [
                    "init", "--repo", str(repo),
                    "--bench-cmd", f"{sys.executable} bench.py",
                    "--warmup", "0", "--runs", "7",
                    "--max-p95-regression-pct", "25.0",
                ],
                cwd=repo,
            )
            (repo / "algo.py").write_text("def run():\n    return 'spiky'\n", encoding="utf-8")
            r = _run_cli(["eval-candidate", "--repo", str(repo), "--skip-equiv", "--label", "spiky gc cache", "--json"], cwd=repo)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            d = json.loads(r.stdout)
            self.assertEqual(d["verdict"], "REGRESSED_TAIL", d)
            self.assertGreater(d["p95RegressionPct"], 25.0)
            self.assertGreater(d["candidateP95Ms"], d["baselineP95Ms"])
            self.assertIn("REGRESSED_TAIL", pg._format_eval_markdown(d))

            st = json.loads(_run_cli(["status", "--repo", str(repo), "--json"], cwd=repo).stdout)
            self.assertEqual(st["archive"]["cells"], {})

            sel_md = _run_cli(["select", "--repo", str(repo), "--markdown"], cwd=repo).stdout
            self.assertIn("REGRESSED_TAIL", sel_md)


if __name__ == "__main__":
    unittest.main()
