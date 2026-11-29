"""Real CLI checks for implicit saved schedules and explicit positive start locks."""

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

    def solve(self, source, backend="cp_sat", lock=None, extra=()):
        path = self.write(source)
        arguments = [str(ORCAS), str(path), "--backend", backend, "--time-limit", "10"]
        if backend in ("cp_sat", "highs", "scip"):
            arguments.extend(("--threads", "1"))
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

    def test_progress_reports_primary_utility_even_when_uniqueness_uses_a_different_objective(self):
        progress, stop = self.folder / "progress", self.folder / "stop"
        source = problem([event(duration=1)], event_maximum_occurrences={"1": 1})
        result, path, _ = self.solve(source, extra=("--progress-file", str(progress),
                                                    "--stop-file", str(stop), "--uniqueness"))
        saved = self.accepted(result, path, 3)
        self.assertEqual(saved["solution"]["uniqueness"]["status"], "multiple")
        stats = json.loads(progress.read_text())
        self.assertEqual((stats["objective"], stats["best_bound"]), (3, 3))
        self.assertGreater(stats["last_improvement_monotonic"], 0)

    def test_requested_stop_recovers_validated_seed_without_inventing_a_bound(self):
        progress, stop = self.folder / "progress", self.folder / "stop"
        stop.touch()
        options = ("--progress-file", str(progress), "--stop-file", str(stop), "--uniqueness")
        source = problem([event(duration=1)], event_maximum_occurrences={"1": 1})
        result, path, original = self.solve(source, extra=options)
        self.rejected(result, path, original, "unknown")
        progress.unlink()
        source["solution"] = {"event_timeline": saved_timeline(2, [[1], [], []])}
        result, path, _ = self.solve(source, extra=options)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        saved = json.loads(path.read_text())["solution"]
        self.assertEqual((saved["status"], saved["objective"], saved["best_bound"]), ("feasible", 3, None))
        self.assertEqual(saved["event_timeline"], source["solution"]["event_timeline"])
        self.assertEqual(saved["uniqueness"]["status"], "not_checked")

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

    def test_problem_without_solution_starts_fresh_on_all_backends(self):
        source = problem(event_maximum_occurrences={"1": 1})
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                # Leave a solved document in the same directory, then submit the
                # original unsolved document. Guidance cannot leak across files.
                first, saved, _ = self.solve(source, backend)
                self.accepted(first, saved, 3)
                again, fresh, _ = self.solve(source, backend)
                self.accepted(again, fresh, 3)
                self.assertNotIn("Embedded solution", again.stdout + again.stderr)
                self.assertNotIn("Hints:", again.stdout)
                self.assertNotIn("Hint completion:", again.stdout)

    def test_infeasible_embedded_schedule_does_not_constrain_main_solve_on_all_backends(self):
        source = problem(event_minimum_occurrences={"1": 1},
                         event_maximum_occurrences={"1": 1},
                         event_start_locks={"1": [1]},
                         solution={"event_timeline": saved_timeline(2, [[1], [], []])})
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result, path, _ = self.solve(source, backend)
                data = self.accepted(result, path, 3)
                self.assertEqual(data["solution"]["event_timeline"]["starts"], [[], [1], []])
                self.assertIn("schedule is not feasible; using starts as guidance", result.stdout)
                self.assertIn("Hint completion: no incumbent", result.stdout)

    def test_nonoptimal_embedded_schedule_improves_on_all_backends(self):
        source = problem([event(utility=-3), event(2, utility=4)],
                         event_maximum_occurrences={"1": 1, "2": 1},
                         solution={"event_timeline": saved_timeline(2, [[1, 2], [], []])})
        # The supplied complete schedule earns 1. Its optional negative-utility
        # event must remain movable/removable rather than becoming a lock.
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result, path, _ = self.solve(source, backend)
                data = self.accepted(result, path, 4)
                timeline = data["solution"]["event_timeline"]["starts"]
                self.assertNotIn(1, [identifier for slot in timeline for identifier in slot])
                self.assertNotIn("event_start_locks", data)
                self.assertIn("Embedded solution: validated candidate, objective 1", result.stdout)
                self.assertNotIn("Hint completion:", result.stdout)

    def test_saved_metadata_and_resource_levels_are_recomputed_on_all_backends(self):
        source = problem([event(utility=3, duration=1, resource_use={"1": [-1, 1]})],
                         event_maximum_occurrences={"1": 1},
                         solution={"event_timeline": saved_timeline(2, [[1], [], []]),
                                   "status": "optimal", "objective": 999, "best_bound": 999,
                                   "backend": "obsolete-backend", "solver_version": "obsolete",
                                   "settings": {"threads": 999, "random_seed": 999,
                                                "time_limit_seconds": 999},
                                   "timing_seconds": {"build": 999, "solve": 999, "check": 999},
                                   "resource_timeline": {"simulation_duration": 2,
                                                         "levels": {"1": [999] * 4}},
                                   "uniqueness": {"status": "unique", "elapsed_seconds": 999}})
        source["resource_dictionary"] = {"resources": [
            {"id": 1, "name": "Resource 1", "min": 0, "max": 1}]}
        source["initial_resource_levels"] = {"1": 1}
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result, path, _ = self.solve(source, backend)
                solution = self.accepted(result, path, 3)["solution"]
                self.assertIn("Embedded solution: validated candidate, objective 3", result.stdout)
                self.assertNotIn("Hint completion:", result.stdout)
                self.assertEqual(solution["backend"], backend)
                self.assertNotEqual(solution["solver_version"], "obsolete")
                self.assertEqual(solution["settings"]["time_limit_seconds"], 10)
                self.assertEqual(solution["settings"]["threads"],
                                 1 if backend in ("cp_sat", "scip", "highs") else None)
                self.assertEqual(solution["settings"]["random_seed"], 1 if backend == "cp_sat" else None)
                self.assertNotIn("uniqueness", solution)
                self.assertTrue(all(value < 999 for value in solution["timing_seconds"].values()))
                starts = solution["event_timeline"]["starts"]
                tick = next(index for index, entries in enumerate(starts) if 1 in entries)
                expected_levels = [1, 0, 1, 1] if tick == 0 else [1, 1, 0, 1]
                self.assertEqual(solution["resource_timeline"]["levels"], {"1": expected_levels})

    def test_saved_schedule_replays_utility_caps_and_batch_sequence_constraints_on_all_backends(self):
        capped = event(1, utility=4, duration=1)
        capped["max_utility"] = 5  # Two occurrences still earn only one whole reward of 4.
        source = problem([capped, event(2, utility=0, duration=1), event(3, utility=1, duration=1)],
                         duration=3, event_minimum_occurrences={"1": 2},
                         event_batch_starts=[[1, 2]], event_batch_sequences=[[1, 3]])
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                first, path, _ = self.solve(source, backend)
                saved = self.accepted(first, path, 6)
                saved["solution"]["objective"] = 999
                saved["solution"]["best_bound"] = 999
                again, path, _ = self.solve(saved, backend)
                data = self.accepted(again, path, 6)
                self.assertIn("Embedded solution: validated candidate, objective 6", again.stdout)
                self.assertNotIn("Hint completion:", again.stdout)
                starts = data["solution"]["event_timeline"]["starts"]
                occurrences = {identifier: [tick for tick, entries in enumerate(starts)
                                             if identifier in entries]
                               for identifier in (1, 2, 3)}
                self.assertEqual(occurrences[1], [0, 1])
                self.assertEqual(occurrences[2], occurrences[1])
                self.assertEqual(occurrences[3], [tick + 1 for tick in occurrences[1]])
                # Synthetic resources used for batch compilation must not leak
                # into the public problem or its replayed resource timeline.
                self.assertEqual(data["resource_dictionary"], {"resources": []})
                self.assertEqual(data["solution"]["resource_timeline"]["levels"], {})

    def test_changed_resources_do_not_retain_an_infeasible_old_answer_on_all_backends(self):
        source = problem([event(utility=9, duration=1, resource_use={"1": [-1, 0]}),
                          event(2, utility=4)],
                         event_maximum_occurrences={"1": 1, "2": 1},
                         solution={"event_timeline": saved_timeline(2, [[1], [], []]),
                                   "status": "optimal", "objective": 9, "best_bound": 9})
        source["resource_dictionary"] = {"resources": [
            {"id": 1, "name": "Resource 1", "min": 0, "max": 1}]}
        source["initial_resource_levels"] = {"1": 0}
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result, path, _ = self.solve(source, backend)
                solution = self.accepted(result, path, 4)["solution"]
                self.assertNotIn(1, [identifier for slot in solution["event_timeline"]["starts"]
                                     for identifier in slot])
                self.assertEqual(solution["resource_timeline"]["levels"], {"1": [0, 0, 0, 0]})
                self.assertNotIn("Embedded solution: validated candidate", result.stdout)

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

    def test_instantaneous_forbidden_window_includes_start_and_excludes_end(self):
        source = problem(duration=4, event_time_restrictions={
            "1": {"forbidden_run_intervals": [[2, 4]]}})
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result, path, _ = self.solve(source, backend)
                data = self.accepted(result, path, 9)
                self.assertEqual(data["solution"]["event_timeline"]["starts"],
                                 [[1], [1], [], [], [1]])
                for start in (2, 3):
                    result, path, original = self.solve(
                        source, backend, lock=[{"event_id": 1, "time": start}])
                    self.rejected(result, path, original, "No solution saved")

    def test_pruned_embedded_start_is_ignored(self):
        source = problem(event_time_restrictions={
            "1": {"forbidden_run_intervals": [[0, 2]]}},
            event_maximum_occurrences={"1": 1},
            solution={"event_timeline": saved_timeline(2, [[], [1], []])})
        result, path, _ = self.solve(source)
        self.accepted(result, path, 3)
        self.assertIn("1 impossible starts ignored", result.stdout)

    def test_empty_embedded_schedule_is_a_valid_candidate_not_a_fixed_answer(self):
        source = problem(event_maximum_occurrences={"1": 1},
                         solution={"event_timeline": saved_timeline(2, [[], [], []])})
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result, path, _ = self.solve(source, backend)
                self.accepted(result, path, 3)
                self.assertIn("Embedded solution: validated candidate, objective 0", result.stdout)
                self.assertIn("Hints: 3 decisions", result.stdout)
                self.assertNotIn("Hint completion:", result.stdout)

    def test_complete_lock_imports_only_positive_starts(self):
        # An empty complete schedule passed as locks commits no starts or zeroes.
        source = problem(event_minimum_occurrences={"1": 1}, event_maximum_occurrences={"1": 1})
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

    def test_embedded_schedule_zeros_yield_to_mandatory_locks(self):
        source = problem(event_start_locks={"1": [1]}, event_maximum_occurrences={"1": 1})
        source["solution"] = {"event_timeline": saved_timeline(2, [[], [], []])}
        result, path, _ = self.solve(source)
        data = self.accepted(result, path, 3)
        self.assertEqual(data["solution"]["event_timeline"]["starts"], [[], [1], []])
        self.assertIn("1 superseded by locks", result.stdout)

    def test_malformed_lock_guidance_rejects_and_preserves_input(self):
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
            with self.subTest(value=value):
                result, path, original = self.solve(problem(), lock=value)
                self.rejected(result, path, original, "No solution saved")

    def test_malformed_or_incompatible_optional_schedule_does_not_block_a_valid_problem(self):
        unusable = ({}, {"event_timeline": None}, {"event_timeline": []},
                    {"event_timeline": {"solution": {
                        "event_timeline": saved_timeline(2, [[1], [], []])}}},
                    {"event_timeline": saved_timeline(1, [[], []])},
                    {"event_timeline": saved_timeline(2, [[404], [], []])},
                    {"event_timeline": saved_timeline(2, [[1.5], [], []])},
                    {"event_timeline": saved_timeline(2, [[True], [], []])},
                    {"event_timeline": saved_timeline(2, [[1, 1], [], []])},
                    {"event_timeline": saved_timeline(2, [[], []])},
                    {"event_timeline": saved_timeline(2, [[], [], [1]])})
        for previous in unusable:
            with self.subTest(solution=previous):
                source = problem([event(duration=1)], event_maximum_occurrences={"1": 1},
                                 solution=previous)
                result, path, _ = self.solve(source)
                self.accepted(result, path, 3)
                self.assertIn("Embedded solution ignored:", result.stdout + result.stderr)
                self.assertNotIn("Embedded solution: validated candidate", result.stdout)

    def test_incompatible_embedded_schedule_is_skipped_on_all_backends(self):
        for backend in BACKENDS:
            for previous in (saved_timeline(1, [[], []]), saved_timeline(2, [[404], [], []])):
                with self.subTest(backend=backend, timeline=previous):
                    source = problem(event_maximum_occurrences={"1": 1},
                                     solution={"event_timeline": previous})
                    result, path, _ = self.solve(source, backend)
                    self.accepted(result, path, 3)
                    self.assertIn("Embedded solution ignored:", result.stdout + result.stderr)

    def test_removing_solution_from_a_saved_document_requests_a_fresh_solve(self):
        first, path, _ = self.solve(problem(event_maximum_occurrences={"1": 1}))
        saved = self.accepted(first, path, 3)
        continued, path, _ = self.solve(saved)
        self.accepted(continued, path, 3)
        self.assertIn("Embedded solution: validated candidate", continued.stdout)
        del saved["solution"]
        fresh, path, _ = self.solve(saved)
        self.accepted(fresh, path, 3)
        self.assertNotIn("Embedded solution", fresh.stdout + fresh.stderr)
        self.assertNotIn("Hints:", fresh.stdout)

    def test_removed_hint_switch_is_rejected_without_changing_input(self):
        for extra in (("--hint", "absent.json"), ("--hint=absent.json",), ("--hint",)):
            with self.subTest(extra=extra):
                result, path, original = self.solve(problem(), extra=extra)
                self.rejected(result, path, original, "--hint has been removed")
                self.assertIn("solution.event_timeline", result.stderr)
        result = subprocess.run([str(ORCAS), "--help"], capture_output=True, text=True, timeout=10)
        self.assertNotIn("--hint", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
