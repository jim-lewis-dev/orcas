"""Benchmark conclusions must distinguish measured proofs from censored runs."""

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from benchmarks.models import production
from tools import benchmark_cooperative as benchmark


def record(mode="shared", worker="a", status=None, proof=None):
    return {
        "model": "test", "seed": 1, "mode": mode, "worker": worker, "status": status,
        "objective": None, "upper_bound": None, "known_optimum": None,
        "targets": [-38, -36, -34], "first_feasible_observed_seconds": None,
        "proof_observed_seconds": proof, "target_observed_seconds": {},
        "reported_active_seconds": None, "reported_elapsed_seconds": None,
        "connection_losses": 0, "time_limit_reached": False, "progress": []
    }


class CooperativeBenchmarkTests(unittest.TestCase):
    def test_timeout_does_not_become_a_speedup(self):
        single = record("single", status="feasible")
        shared = record(status="optimal", proof=90)
        single["objective"], shared["objective"] = 200, 400
        result = benchmark.comparisons([single, shared])[0]
        self.assertFalse(result["paired_proofs_complete"])
        self.assertIsNone(result["observed_proof_speedup"])

    def test_paired_completed_proofs_have_measured_time_ratio(self):
        single = record("single", status="optimal", proof=180)
        shared = record(status="optimal", proof=120)
        single["objective"] = shared["objective"] = 400
        pair = benchmark.comparisons([single, shared])[0]
        self.assertTrue(pair["paired_proofs_complete"])
        self.assertEqual(pair["observed_proof_speedup"], 1.5)
        shared["validation_error"] = "bad schedule"
        self.assertIsNone(benchmark.comparisons([single, shared])[0]["observed_proof_speedup"])

    def test_negative_scores_reach_only_achieved_targets(self):
        run = record()
        benchmark.observe(run, "Best score: -38  Upper bound: -32", 10)
        benchmark.observe(run, "Best score: -36  Upper bound: -34", 30)
        benchmark.observe(run, "Time limit reached (900 s active).", 901)
        benchmark.observe(run, "feasible: utility -36", 902)
        benchmark.observe(run, "Active: 900.050 s; Elapsed: 950.250 s", 903)
        benchmark.finish_record(run)
        self.assertEqual(run["first_feasible_observed_seconds"], 10)
        self.assertEqual(run["target_observed_seconds"], {"-38": 10, "-36": 30})
        self.assertTrue(run["target_censored"]["-34"])
        self.assertTrue(run["proof_censored"])
        self.assertIsNone(run["proof_observed_seconds"])
        self.assertEqual(run["reported_active_seconds"], 900.05)
        self.assertEqual(run["reported_elapsed_seconds"], 950.25)
        self.assertTrue(run["time_limit_reached"])

    def test_bound_updates_do_not_claim_a_feasible_schedule(self):
        run = record()
        benchmark.observe(run, "Upper bound: 400", 5)
        self.assertIsNone(run["first_feasible_observed_seconds"])
        self.assertIsNone(run["objective"])
        self.assertEqual(run["upper_bound"], 400)

    def test_known_optimum_is_checked_not_treated_as_proof(self):
        run = record(status="feasible")
        run.update(known_optimum=400, objective=400)
        benchmark.finish_record(run)
        self.assertTrue(run["proof_censored"])
        run["status"], run["objective"] = "optimal", 300
        benchmark.finish_record(run)
        self.assertIn("validation_error", run)

    def test_proved_unreachable_target_is_not_a_timeout(self):
        run = record(status="optimal")
        run.update(objective=1280, targets=[1300])
        benchmark.finish_record(run)
        self.assertEqual(run["target_outcomes"], {"1300": "proved_unreachable"})
        self.assertFalse(run["target_censored"]["1300"])

    def test_sharing_metadata_is_preserved(self):
        run = record()
        run["metadata"] = {"cooperative": {"worker_active_seconds": 170, "sharing": {
            "received": 20, "imported_solutions": 3, "imported_bounds": 2, "rejected": 1
        }}}
        benchmark.finish_record(run)
        self.assertEqual(run["worker_active_seconds"], 170)
        self.assertEqual(sum(run["native_imports"].values()), 5)
        self.assertEqual(run["sharing_rejections"], 1)

    def test_sharing_rejections_prevent_performance_claim(self):
        single = record("single", status="optimal", proof=180)
        shared = record(status="optimal", proof=120)
        single["objective"] = shared["objective"] = 400
        shared["sharing_rejections"] = 1
        self.assertIsNone(benchmark.comparisons([single, shared])[0]["observed_proof_speedup"])

    def test_full_rotation_balances_run_position(self):
        orders = [benchmark.case_order(["a", "b"], ["portfolio", "shared"], "a", i) for i in range(4)]
        for position in range(4):
            self.assertEqual(len({order[position] for order in orders}), 4)

    def test_command_comparison_uses_equal_threads_and_budget(self):
        args = benchmark.parser().parse_args(["model.json", "--workers", "a", "b"])
        single = benchmark.command(args, "frozen.json", "single", "a", 2, "out.json")
        shared = benchmark.command(args, "frozen.json", "shared", "a", 2, "out.json")
        self.assertEqual(single[single.index("--threads") + 1], shared[shared.index("--threads") + 1])
        self.assertEqual(single[single.index("--time-limit") + 1], "900")
        self.assertEqual(shared[shared.index("--cooperative-strategy") + 1], "shared")
        self.assertEqual(args.modes, ["portfolio", "shared"])

    def test_prepare_strips_hint_without_altering_original(self):
        model, witness = production()
        model["solution"] = {"event_timeline": witness}
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            original = folder / "original.json"
            text = json.dumps(model)
            original.write_text(text)
            spec = {"name": "test", "path": str(original)}
            prepared = benchmark.prepare_model(spec, folder, False)
            frozen = json.loads(Path(prepared["prepared_model"]).read_text())
            self.assertNotIn("solution", frozen)
            self.assertEqual(original.read_text(), text)
            first_hash = prepared["sha256"]
            self.assertEqual(benchmark.prepare_model(spec, folder, False)["sha256"], first_hash)
            retained = benchmark.prepare_model(spec, folder, True)
            self.assertTrue(retained["submitted_hint"])
            self.assertEqual(json.loads(Path(retained["prepared_model"]).read_text())["solution"], model["solution"])

    def test_finished_run_keeps_measurements_and_discards_schedule(self):
        args = benchmark.parser().parse_args(["model.json", "--workers", "a", "b"])
        spec = {"name": "test", "prepared_model": "frozen.json", "sha256": "checked",
                "targets": [100, 200], "optimum": 200}
        def fake_command(_args, _model, _mode, _worker, _seed, output):
            saved = {"solution": {"status": "optimal", "objective": 200, "best_bound": 200}}
            code = ("from pathlib import Path; "
                    f"Path({str(output)!r}).write_text({json.dumps(saved)!r}); "
                    "print('Best score: 100  Upper bound: 200'); "
                    "print('optimal: utility 200'); "
                    "print('Active: 20.000 s; Elapsed: 20.100 s')")
            return [sys.executable, "-c", code]
        with tempfile.TemporaryDirectory() as directory, patch.object(benchmark, "command", side_effect=fake_command), \
                contextlib.redirect_stdout(io.StringIO()):
            folder = Path(directory)
            run = benchmark.run_case(args, spec, "single", "a", 1, folder, 1)
            self.assertFalse((folder / "case_001.result.json").exists())
            self.assertTrue((folder / "case_001.log").exists())
        self.assertEqual(run["objective"], 200)
        self.assertFalse(run["proof_censored"])
        self.assertIsNotNone(run["proof_observed_seconds"])
        self.assertEqual(run["worker_active_seconds"], 20)
        self.assertIsNone(run["result"])

    def test_production_witness_obeys_resources_windows_and_precedence(self):
        model, witness = production()
        events = {event["id"]: event for event in model["event_dictionary"]["events"]}
        occurrences = {}
        levels = dict(model["initial_resource_levels"])
        capacities = {str(resource["id"]): resource["max"] for resource in model["resource_dictionary"]["resources"]}
        deltas = [{} for _ in witness["starts"]]
        utility = 0
        for start, ids in enumerate(witness["starts"]):
            for event_id in ids:
                event = events[event_id]
                self.assertNotIn(event_id, occurrences)
                occurrences[event_id] = start
                finish = start + event["duration"]
                self.assertLessEqual(finish, model["simulation_duration"])
                for begin, end in model["event_time_restrictions"].get(str(event_id), {}).get("forbidden_run_intervals", []):
                    self.assertTrue(finish <= begin or start >= end)
                for rule in model["event_order_precedences"].get(str(event_id), {}).get("precedences", []):
                    predecessor = rule["antecedent"]
                    self.assertLessEqual(occurrences[predecessor] + events[predecessor]["duration"], start)
                for resource, profile in event["resource_use"].items():
                    for offset, value in enumerate(profile):
                        deltas[start + offset][resource] = deltas[start + offset].get(resource, 0) + value
                utility += event["utility"]
        for tick in deltas:
            for resource, value in tick.items():
                levels[resource] += value
                self.assertGreaterEqual(levels[resource], 0)
                self.assertLessEqual(levels[resource], capacities[resource])
        self.assertEqual(utility, 80)
        self.assertEqual(levels, model["initial_resource_levels"])
        self.assertEqual(len(events), 54)


if __name__ == "__main__":
    unittest.main()
