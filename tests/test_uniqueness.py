"""Public CLI behavior and persistence for optional uniqueness analysis."""
import json
import math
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
            "event_dictionary": {"events": [{"id": 1, "name": "Event 1",
                "duration": 1, "utility": 10, "resource_use": {}}]},
            "initial_resource_levels": {},
            "event_maximum_occurrences": {"1": 1},
        }

    def run_saved(self, backend="cp_sat", extra=()):
        arguments = [str(ORCAS), str(self.path), "--backend", backend, "--time-limit", "5"]
        if backend in ("cp_sat", "highs", "scip"):
            arguments.extend(("--threads", "1"))
        return subprocess.run([*arguments, *extra], capture_output=True, text=True, timeout=15)

    def run_solver(self, backend="cp_sat", extra=()):
        self.path.write_text(json.dumps(self.source))
        return self.run_saved(backend, extra)

    def check_saved(self, result, uniqueness=None):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        saved = json.loads(self.path.read_text())
        solution = saved["solution"]
        keys = {"status", "objective", "best_bound", "backend", "solver_version", "settings",
                "timing_seconds", "event_timeline", "resource_timeline"}
        if uniqueness is not None:
            keys.add("uniqueness")
        self.assertEqual(set(solution), keys)
        self.assertEqual(solution["status"], "optimal")
        self.assertEqual(solution["settings"]["time_limit_seconds"], 5)
        settings_keys = {"threads", "random_seed", "time_limit_seconds", "relative_gap"}
        if solution["backend"] in ("cp_sat", "highs"):
            settings_keys.add("absolute_gap")
        self.assertEqual(set(solution["settings"]), settings_keys)
        self.assertEqual(set(solution["timing_seconds"]), {"build", "solve", "check"})
        self.assertEqual(solution["best_bound"], solution["objective"])
        if uniqueness is not None:
            report = solution["uniqueness"]
            self.assertIsInstance(report, dict)
            allowed = {uniqueness} if isinstance(uniqueness, str) else set(uniqueness)
            self.assertIn(report["status"], allowed)
            self.assertIn(report["status"], {"unique", "multiple", "undetermined", "not_checked", "error"})
            report_keys = {"status", "elapsed_seconds"}
            if report["status"] == "multiple":
                report_keys.add("alternative_event_timeline")
            self.assertEqual(set(report), report_keys)
            elapsed = report["elapsed_seconds"]
            self.assertIn(type(elapsed), (int, float))
            self.assertTrue(math.isfinite(elapsed))
            self.assertGreaterEqual(elapsed, 0)
            self.assertIn("Uniqueness: " + report["status"], result.stdout)
            self.assertLess(result.stdout.index("with validated solution"),
                            result.stdout.index("Uniqueness:"))
        return saved

    def assert_fixture_schedule(self, timeline, objective):
        self.assertEqual(set(timeline), {"simulation_duration", "starts"})
        self.assertEqual(timeline["simulation_duration"], 3)
        self.assertIs(type(timeline["simulation_duration"]), int)
        starts = timeline["starts"]
        self.assertIsInstance(starts, list)
        self.assertEqual(len(starts), 4)
        occurrences = []
        for time, slot in enumerate(starts):
            self.assertIsInstance(slot, list)
            self.assertLessEqual(len(slot), 1)
            for identifier in slot:
                self.assertIs(type(identifier), int)
                self.assertEqual(identifier, 1)
                self.assertLessEqual(time + 1, 3)  # A duration-one event must finish in the horizon.
                occurrences.append(time)
        self.assertLessEqual(len(occurrences), 1)  # The fixture's occurrence cap.
        self.assertEqual(len(occurrences) * 10, objective)
        return occurrences

    def test_analysis_is_opt_in(self):
        result = self.run_solver()
        self.check_saved(result)
        self.assertNotIn("Uniqueness:", result.stdout)

    def test_multiple_with_changed_starts_on_all_backends(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result = self.run_solver(backend, ("--uniqueness-time-limit", "2"))
                solution = self.check_saved(result, "multiple")["solution"]
                self.assertEqual(solution["objective"], 10)
                primary = solution["event_timeline"]
                alternative = solution["uniqueness"]["alternative_event_timeline"]
                self.assert_fixture_schedule(primary, solution["objective"])
                self.assert_fixture_schedule(alternative, solution["objective"])
                self.assertNotEqual(primary, alternative)
                self.assertIn("Uniqueness: multiple", result.stdout)
                self.assertIn("remove t=", result.stdout)
                self.assertIn("add    t=", result.stdout)

    def test_unlimited_analysis_finds_an_alternative_on_all_backends(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result = self.run_solver(backend, ("--uniqueness",))
                solution = self.check_saved(result, "multiple")["solution"]
                self.assertEqual(solution["objective"], 10)
                primary = solution["event_timeline"]
                alternative = solution["uniqueness"]["alternative_event_timeline"]
                self.assert_fixture_schedule(primary, 10)
                self.assert_fixture_schedule(alternative, 10)
                self.assertNotEqual(primary, alternative)

    def test_unlimited_analysis_handles_unique_and_empty_schedules(self):
        for empty in (False, True):
            if empty:
                self.source.pop("event_start_locks", None)
                self.source["event_maximum_occurrences"] = {"1": 0}
            else:
                self.source["event_start_locks"] = {"1": [1]}
            for backend in BACKENDS:
                with self.subTest(backend=backend, empty=empty):
                    result = self.run_solver(backend, ("--uniqueness",))
                    expected = {"unique", "error"} if backend == "glpk" and not empty else "unique"
                    solution = self.check_saved(result, expected)["solution"]
                    self.assertEqual(solution["objective"], 0 if empty else 10)
                    self.assertEqual(solution["event_timeline"]["starts"],
                                     [[], [], [], []] if empty else [[], [1], [], []])
                    self.assertNotIn("alternative_event_timeline", solution["uniqueness"])

    def test_locks_remain_part_of_uniqueness(self):
        self.source["event_start_locks"] = {"1": [1]}
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result = self.run_solver(backend, ("--uniqueness-time-limit=2",))
                # Pinned GLPK can return ABNORMAL instead of an infeasibility proof.
                expected = {"unique", "error"} if backend == "glpk" else "unique"
                saved = self.check_saved(result, expected)
                self.assertEqual(saved["solution"]["event_timeline"]["starts"], [[], [1], [], []])
                self.assertEqual(saved["solution"]["objective"], 10)
                self.assertEqual(saved["event_start_locks"], {"1": [1]})
                self.assertNotIn("alternative_event_timeline", saved["solution"]["uniqueness"])
                self.assertNotIn("equally valuable alternative", result.stdout)

    def test_only_empty_public_schedule_is_unique(self):
        self.source["event_maximum_occurrences"] = {"1": 0}
        result = self.run_solver(extra=("--uniqueness-time-limit", "2"))
        self.assertEqual(self.check_saved(result, "unique")["solution"]["objective"], 0)
        self.assertIn("Uniqueness: unique (only the empty event schedule is possible)", result.stdout)

    def test_guided_solve_can_be_analyzed(self):
        self.source["solution"] = {"event_timeline": {
            "simulation_duration": 3, "starts": [[], [1], [], []]}}
        result = self.run_solver(extra=("--uniqueness-time-limit", "2"))
        solution = self.check_saved(result, "multiple")["solution"]
        self.assertEqual(solution["objective"], 10)
        self.assert_fixture_schedule(solution["uniqueness"]["alternative_event_timeline"], 10)
        self.assertIn("Uniqueness: multiple", result.stdout)

    def test_report_is_removed_when_saved_input_is_resolved_without_analysis(self):
        result = self.run_solver(extra=("--uniqueness-time-limit", "2"))
        self.check_saved(result, "multiple")
        # Reuse the actual saved model; run_saved deliberately does not rewrite it.
        again = self.run_saved()
        saved = self.check_saved(again)
        self.assertEqual(saved["solution"]["objective"], 10)
        self.assertNotIn("Uniqueness:", again.stdout)

    def test_saved_analysis_can_be_used_as_guidance_without_trusting_its_metadata(self):
        result = self.run_solver(extra=("--uniqueness-time-limit", "2"))
        original = self.check_saved(result, "multiple")
        original["solution"]["objective"] = 999
        original["solution"]["best_bound"] = 999
        self.path.write_text(json.dumps(original))
        result = self.run_saved(extra=("--uniqueness-time-limit", "2"))
        solution = self.check_saved(result, "multiple")["solution"]
        self.assertEqual(solution["objective"], 10)
        self.assert_fixture_schedule(solution["event_timeline"], 10)
        alternative = solution["uniqueness"]["alternative_event_timeline"]
        self.assert_fixture_schedule(alternative, 10)
        self.assertNotEqual(alternative, solution["event_timeline"])
        self.assertIn("Embedded solution: validated candidate, objective 10", result.stdout)

    def test_invalid_budgets_preserve_input(self):
        for arguments in (("--uniqueness-time-limit",), ("--uniqueness-time-limit", "0"),
                ("--uniqueness-time-limit=-1",), ("--uniqueness-time-limit=0.5",),
                ("--uniqueness-time-limit=2147483648",),
                ("--uniqueness-time-limit=1", "--uniqueness-time-limit=2")):
            with self.subTest(arguments=arguments):
                result = self.run_solver(extra=arguments)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(json.loads(self.path.read_text()), self.source)

    def test_conflicting_or_repeated_uniqueness_options_preserve_input(self):
        for arguments in (("--uniqueness", "--uniqueness"),
                ("--uniqueness", "--uniqueness-time-limit", "2"),
                ("--uniqueness-time-limit=2", "--uniqueness"),
                ("--uniqueness=1",)):
            with self.subTest(arguments=arguments):
                result = self.run_solver(extra=arguments)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(json.loads(self.path.read_text()), self.source)


if __name__ == "__main__":
    unittest.main()
