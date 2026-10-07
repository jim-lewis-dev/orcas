"""Public CLI behavior for optional, separately budgeted uniqueness analysis."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
ORCAS = ROOT / "bin/orcas"
BACKENDS = ("cp_sat", "cbc", "highs", "glpk", "scip")


class UniquenessCLI(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="orcas-unique-")
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "problem.json"
        self.source = {
            "simulation_duration": 3,
            "resource_dictionary": {"resources": []},
            "event_dictionary": {"events": [{"id": 1, "name": "Job",
                "duration": 1, "utility": 10, "resource_use": {}}]},
            "initial_resource_levels": {},
            "event_maximum_occurrences": {"1": 1},
        }

    def run_solver(self, backend="cp_sat", extra=()):
        self.path.write_text(json.dumps(self.source))
        return subprocess.run([str(ORCAS), str(self.path), "--backend", backend,
            "--time-limit", "5", *extra], capture_output=True, text=True, timeout=15)

    def check_saved(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["solution"]["status"], "optimal")
        self.assertNotIn("uniqueness", saved["solution"])
        self.assertEqual(saved["solution"]["settings"]["time_limit_seconds"], 5)
        return saved

    def test_analysis_is_opt_in(self):
        result = self.run_solver()
        self.check_saved(result)
        self.assertNotIn("Uniqueness:", result.stdout)

    def test_multiple_with_changed_starts_on_all_backends(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result = self.run_solver(backend, ("--uniqueness-time-limit", "2"))
                self.assertEqual(self.check_saved(result)["solution"]["objective"], 10)
                self.assertIn("Uniqueness: multiple", result.stdout)
                self.assertIn("remove t=", result.stdout)
                self.assertIn("add    t=", result.stdout)
                self.assertLess(result.stdout.index("with validated solution"),
                                result.stdout.index("Uniqueness:"))

    def test_locks_remain_part_of_uniqueness(self):
        self.source["event_start_locks"] = {"1": [1]}
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result = self.run_solver(backend, ("--uniqueness-time-limit=2",))
                saved = self.check_saved(result)
                self.assertEqual(saved["solution"]["event_timeline"]["starts"], [[], [1], [], []])
                # Pinned GLPK can return ABNORMAL instead of a proof of infeasibility.
                expected = r"Uniqueness: (unique|undetermined)" if backend == "glpk" else "Uniqueness: unique"
                self.assertRegex(result.stdout, expected)
                self.assertNotIn("equally valuable alternative", result.stdout)

    def test_only_empty_public_schedule_is_unique(self):
        self.source["event_maximum_occurrences"] = {"1": 0}
        result = self.run_solver(extra=("--uniqueness-time-limit", "2"))
        self.assertEqual(self.check_saved(result)["solution"]["objective"], 0)
        self.assertIn("Uniqueness: unique (only the empty event schedule is possible)", result.stdout)

    def test_guided_solve_can_be_analyzed(self):
        hint = self.path.parent / "hint.json"
        hint.write_text('[{"event_id":1,"time":1}]')
        result = self.run_solver(extra=("--hint", str(hint), "--uniqueness-time-limit", "2"))
        self.check_saved(result)
        self.assertIn("Uniqueness: multiple", result.stdout)

    def test_invalid_budgets_preserve_input(self):
        for arguments in (("--uniqueness-time-limit",), ("--uniqueness-time-limit", "0"),
                ("--uniqueness-time-limit=-1",), ("--uniqueness-time-limit=0.5",),
                ("--uniqueness-time-limit=2147483648",),
                ("--uniqueness-time-limit=1", "--uniqueness-time-limit=2")):
            with self.subTest(arguments=arguments):
                result = self.run_solver(extra=arguments)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(json.loads(self.path.read_text()), self.source)


if __name__ == "__main__":
    unittest.main()
