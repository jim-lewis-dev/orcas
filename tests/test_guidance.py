"""Real CLI checks for soft schedule hints and persistent positive start locks."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
ORCAS = ROOT / "bin/orcas"
ECHO = ROOT / "bin/echo"
BACKENDS = ("cp_sat", "cbc", "highs", "glpk", "scip")


def event(identifier=1, utility=3, duration=0, resource_use=None):
    return {"id": identifier, "name": f"Event {identifier}", "duration": duration,
            "utility": utility, "resource_use": resource_use or {}}


def problem(events=None, duration=2, **fields):
    return {"simulation_duration": duration,
            "resource_dictionary": {"resources": []},
            "event_dictionary": {"events": events or [event()]},
            "initial_resource_levels": {}, **fields}


def saved_timeline(duration, starts):
    return {"simulation_duration": duration, "starts": starts}


class GuidanceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="orcas-guidance-")
        self.addCleanup(self.directory.cleanup)
        self.folder = Path(self.directory.name)
        self.counter = 0

    def write(self, value, name="problem"):
        self.counter += 1
        path = self.folder / f"{name}-{self.counter}.json"
        path.write_text(json.dumps(value, indent=2) + "\n")
        return path

    def solve(self, source, backend="cp_sat", hint=None, lock=None, extra=()):
        path = self.write(source)
        arguments = [str(ORCAS), str(path), "--backend", backend, "--time-limit", "10"]
        if backend in ("cp_sat", "highs", "scip"):
            arguments.extend(("--threads", "1"))
        if hint is not None:
            arguments.extend(("--hint", str(self.write(hint, "hint"))))
        if lock is not None:
            arguments.extend(("--lock", str(self.write(lock, "lock"))))
        arguments.extend(extra)
        original = path.read_bytes()
        result = subprocess.run(arguments, capture_output=True, text=True, timeout=20)
        return result, path, original

    def accepted(self, result, path, objective):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = json.loads(path.read_text())
        self.assertEqual(data["solution"]["objective"], objective)
        self.assertEqual(data["solution"]["status"], "optimal")
        self.assertEqual(data["solution"]["best_bound"], objective)
        return data

    def rejected(self, result, path, original, diagnostic=None):
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(path.read_bytes(), original)
        if diagnostic:
            self.assertIn(diagnostic, result.stdout + result.stderr)

    def test_negative_lock_is_required_persisted_and_survives_echo_on_all_backends(self):
        source = problem([event(utility=-3, duration=1)],
                         event_maximum_occurrences={"1": 1})
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result, path, _ = self.solve(source, backend, lock=[{"event_id": 1, "time": 1}])
                data = self.accepted(result, path, -3)
                self.assertEqual(data["event_start_locks"], {"1": [1]})
                self.assertEqual(data["solution"]["event_timeline"]["starts"], [[], [1], []])
                authored = subprocess.run([str(ECHO), "--from-json", str(path)],
                                          capture_output=True, text=True, timeout=10)
                self.assertEqual(authored.returncode, 0, authored.stderr)
                self.assertIn('lock "Event 1" at 1', authored.stdout)
                parsed = subprocess.run([str(ECHO), "-"], input=authored.stdout,
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(parsed.returncode, 0, parsed.stderr)
                self.assertEqual(json.loads(parsed.stdout)["event_start_locks"], {"1": [1]})
                # Re-solving the saved file without --lock must preserve the commitment.
                again = subprocess.run([str(ORCAS), str(path), "--backend", backend,
                                        "--time-limit", "10"],
                                       capture_output=True, text=True, timeout=20)
                self.accepted(again, path, -3)

    def test_infeasible_hint_does_not_constrain_main_solve_on_all_backends(self):
        source = problem(event_minimum_occurrences={"1": 1},
                         event_maximum_occurrences={"1": 1},
                         event_start_locks={"1": [1]})
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result, path, _ = self.solve(source, backend, hint=[{"event_id": 1, "time": 0}])
                data = self.accepted(result, path, 3)
                self.assertEqual(data["solution"]["event_timeline"]["starts"], [[], [1], []])
                self.assertIn("Hint completion: no incumbent", result.stdout)

    def test_nonoptimal_guided_schedule_improves_on_all_backends(self):
        source = problem([event(utility=-3), event(2, utility=4)],
                         event_maximum_occurrences={"1": 1, "2": 1})
        # The cost is optional; fixing it for completion produces utility 1.
        # The free main solve must drop it and reach 4.
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result, path, _ = self.solve(source, backend,
                                            hint={"starts": [{"event_id": 1, "time": 0}]})
                data = self.accepted(result, path, 4)
                timeline = data["solution"]["event_timeline"]["starts"]
                self.assertNotIn(1, [identifier for slot in timeline for identifier in slot])
                self.assertIn("Hint completion: validated incumbent", result.stdout)

    def test_simultaneous_conversion_locks_preserve_net_resource_semantics(self):
        source = problem([event(1, utility=1, resource_use={"1": [-1], "2": [1]}),
                          event(2, utility=1, resource_use={"2": [-1], "3": [1]})], duration=1,
                         event_maximum_occurrences={"1": 1, "2": 1},
                         final_resource_levels={"1": 0, "2": 0, "3": 1})
        source["resource_dictionary"] = {"resources": [
            {"id": 1, "name": "X", "min": 0, "max": 1},
            {"id": 2, "name": "Y", "min": 0, "max": 1},
            {"id": 3, "name": "Z", "min": 0, "max": 1}]}
        source["initial_resource_levels"] = {"1": 1, "2": 0, "3": 0}
        locks = [{"event_id": 1, "time": 0}, {"event_id": 2, "time": 0}]
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result, path, _ = self.solve(source, backend, lock=locks)
                data = self.accepted(result, path, 2)
                self.assertEqual(data["solution"]["event_timeline"]["starts"], [[1, 2], []])
                levels = data["solution"]["resource_timeline"]["levels"]
                self.assertEqual(levels, {"1": [1, 0, 0], "2": [0, 0, 0], "3": [0, 1, 1]})

    def test_pruned_lock_is_infeasible_and_leaves_file_unchanged(self):
        source = problem(event_time_restrictions={
            "1": {"forbidden_run_intervals": [[0, 2]]}})
        # A zero-duration event strictly inside this forbidden interval is pruned.
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result, path, original = self.solve(source, backend,
                                                   lock=[{"event_id": 1, "time": 1}])
                self.rejected(result, path, original, "No solution saved")
                self.assertRegex(result.stderr, r"Status: (infeasible|error)")

    def test_pruned_soft_start_is_ignored(self):
        source = problem(event_time_restrictions={
            "1": {"forbidden_run_intervals": [[0, 2]]}},
            event_maximum_occurrences={"1": 1})
        result, path, _ = self.solve(source, hint=[{"event_id": 1, "time": 1}])
        self.accepted(result, path, 3)
        self.assertIn("1 impossible starts ignored", result.stdout)

    def test_complete_saved_zeros_and_sparse_missing_decisions_differ_only_in_completion(self):
        source = problem(event_maximum_occurrences={"1": 1})
        complete = saved_timeline(2, [[], [], []])
        result, path, _ = self.solve(source, hint=complete)
        self.accepted(result, path, 3)
        self.assertIn("Hints: 3 decisions", result.stdout)
        self.assertIn("Hint completion: validated incumbent, objective 0", result.stdout)
        result, path, _ = self.solve(source, hint=[])
        self.accepted(result, path, 3)
        self.assertIn("Hints: 0 decisions", result.stdout)
        self.assertNotIn("Hint completion:", result.stdout)

    def test_saved_metadata_is_not_trusted_and_complete_lock_imports_only_positive_starts(self):
        source = problem(event_maximum_occurrences={"1": 1})
        timeline = saved_timeline(2, [[1], [], []])
        saved = {"solution": {"event_timeline": timeline,
                              "status": "optimal", "objective": 999, "best_bound": 999}}
        result, path, _ = self.solve(source, hint=saved)
        self.accepted(result, path, 3)
        self.assertNotEqual(json.loads(path.read_text())["solution"]["best_bound"], 999)
        # An empty complete schedule passed as locks commits no starts or zeroes.
        source["event_minimum_occurrences"] = {"1": 1}
        result, path, _ = self.solve(source, lock=saved_timeline(2, [[], [], []]))
        self.accepted(result, path, 3)
        self.assertNotIn("event_start_locks", json.loads(path.read_text()))

    def test_empty_lock_file_does_not_write_null_and_existing_locks_merge(self):
        source = problem(event_maximum_occurrences={"1": 1})
        result, path, _ = self.solve(source, lock=[])
        data = self.accepted(result, path, 3)
        self.assertNotIn("event_start_locks", data)
        source["event_start_locks"] = {"1": [1]}
        result, path, _ = self.solve(source, lock=[{"event_id": 1, "time": 1}])
        self.assertEqual(self.accepted(result, path, 3)["event_start_locks"], {"1": [1]})

    def test_full_hint_zeros_yield_to_mandatory_locks(self):
        source = problem(event_start_locks={"1": [1]}, event_maximum_occurrences={"1": 1})
        result, path, _ = self.solve(source, hint=saved_timeline(2, [[], [], []]))
        data = self.accepted(result, path, 3)
        self.assertEqual(data["solution"]["event_timeline"]["starts"], [[], [1], []])
        self.assertIn("1 superseded by locks", result.stdout)

    def test_malformed_guidance_rejects_and_preserves_input(self):
        malformed = ([{"event_id": 1, "time": -1}],
                     [{"event_id": 1, "time": 0.5}],
                     [{"event_id": True, "time": 0}],
                     [{"event_id": 404, "time": 0}],
                     [{"event_id": 1, "time": 3}],
                     [{"event_id": 1, "time": 0}, {"event_id": 1, "time": 0}],
                     [{"event_id": 1, "time": 0, "value": 0}],
                     saved_timeline(1, [[], []]),
                     saved_timeline(2, [[1.5], [], []]))
        for value in malformed:
            for mode in ("hint", "lock"):
                with self.subTest(mode=mode, value=value):
                    result, path, original = self.solve(problem(), **{mode: value})
                    self.rejected(result, path, original, "No solution saved")


if __name__ == "__main__":
    unittest.main()
