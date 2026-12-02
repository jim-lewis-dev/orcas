"""Benchmark conclusions must distinguish measured proofs from censored runs."""

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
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
        "connection_losses": 0, "time_limit_reached": False, "progress": [],
        "workers": [worker] if mode == "single" else ["a", "b"],
        "sharing_telemetry_available": True, "sharing_rejections": 0,
        "participant_health_available": True,
        "native_imports": {"imported_solutions": 1, "imported_bounds": 0, "imported_cutoffs": 0}
    }


class CooperativeBenchmarkTests(unittest.TestCase):
    def staged(self, stage, *extra):
        flags = ["--stage", stage, "--workers", "a", "b", *extra]
        args = benchmark.parser().parse_args(flags)
        benchmark.trials.configure(args, set(flags))
        return args

    def test_screen_plans_12_isolated_policies_and_matched_solo_commands(self):
        args = self.staged("screen")
        specs = [{"name": s} for s in ("one", "two", "three")]
        waves = benchmark.make_plan(args, specs)
        cap = sum(max(c["time_limit"] for c in wave) for wave in waves)
        self.assertEqual(cap, 3 * 13 * 300 + 4 * 30)
        measured = [case for wave in waves for case in wave if not case["warmup"]]
        self.assertEqual(len(measured), 3 * (2 + 12))
        for spec in specs:
            cases = [c for c in measured if c["model"] == spec["name"]]
            self.assertCountEqual([c["mode"] for c in cases], ["single", "single", *benchmark.SCREEN_MODES])
            solos = {c["worker"]: c for c in cases if c["mode"] == "single"}
            self.assertEqual(solos["a"]["requested_seed"], 1)
            self.assertEqual(solos["b"]["requested_seed"], 104730)
            self.assertTrue(all(c["qualification"] for c in solos.values()))
        self.assertEqual(waves, benchmark.make_plan(args, specs))

    def test_solo_and_cooperative_commands_request_same_presolve_and_peer_search_seeds(self):
        args = self.staged("screen")
        args.presolve_seed = 2
        solo = benchmark.command(args, "m.json", "single", "b", 104731, "out.json")
        self.assertEqual(solo[solo.index("--presolve-seed")+1], "2")
        self.assertEqual(solo[solo.index("--seed")+1], "104731")
        shared = benchmark.command(args, "m.json", "domains", "a", 2, "out.json")
        self.assertNotIn("--presolve-seed", shared)
        self.assertEqual(shared[shared.index("--seed")+1], "2")

    def test_qualification_detects_uninformative_pairs_but_keeps_partial_evidence(self):
        records = [dict(qualification=True, model="one", seed=1, objective=None) for _ in range(2)]
        self.assertIn("neither solo", benchmark.trials.qualification_results(records)[0])
        records[0]["objective"] = 1
        self.assertEqual(benchmark.trials.qualification_results(records), [])
        for row in records:
            row["too_fast_for_performance"] = True
        self.assertIn("under five", benchmark.trials.qualification_results(records)[0])

    def test_confirmation_budget_repeats_and_no_unmatched_seeds(self):
        args = self.staged("confirm", "--candidate", "domains")
        specs = [{"name": s} for s in ("four", "five", "six")]
        waves = benchmark.make_plan(args, specs)
        measured = [c for wave in waves for c in wave if not c["warmup"]]
        blocks = {(c["model"], c["seed"], c["repeat"]) for c in measured}
        self.assertEqual(len(blocks), 12)
        for block in blocks:
            members = [c["mode"] for c in measured if (c["model"], c["seed"], c["repeat"]) == block]
            self.assertCountEqual(members, ["portfolio", "domains", "single", "single"])
        self.assertEqual(sum(max(c["time_limit"] for c in w) for w in waves), 9 * 3600 + 120)
        pairs = []
        for repeat in (1, 2):
            for mode in ("portfolio", "domains"):
                row = record(mode, status="optimal", proof=150)
                row.update(stage="confirm", repeat=repeat, time_limit=900, reported_active_seconds=150,
                           worker_seeds={"a": 1, "b": 104730}, objective=400)
                pairs.append(row)
        self.assertEqual(len(benchmark.comparisons(pairs)), 2)
        pairs[-1]["worker_seeds"] = {"a": 1, "b": 1}
        self.assertFalse(benchmark.comparisons(pairs)[1]["valid_pair"])

    def test_screen_gate_rejects_worker_missing_requested_capability(self):
        import remote
        args = self.staged("screen")
        with patch.object(remote, "connection", return_value=contextlib.nullcontext((object(), None))), \
             patch.object(remote, "request", side_effect=[{"cooperative_modes": ["domains"]}, {"cooperative_modes": []}]), \
             patch("remote_config.resolve_remote", return_value=("nats://test", "a")):
            with self.assertRaisesRegex(ValueError, "b lacks trial modes: domains"):
                benchmark.trials.check_workers(args, ["domains"])

    def test_fresh_trial_waits_for_unrelated_work_without_blocking_receipted_resume(self):
        import remote
        args = self.staged("screen")
        hello = {"cooperative_modes": ["portfolio"], "job_counts": {"queued": 1}}
        with patch.object(remote, "connection", return_value=contextlib.nullcontext((object(), None))), \
             patch.object(remote, "request", return_value=hello), \
             patch("remote_config.resolve_remote", return_value=("nats://test", "a")):
            with self.assertRaisesRegex(ValueError, "already has runnable work"):
                benchmark.trials.check_workers(args, ["portfolio"], require_idle=True)
            self.assertEqual(len(benchmark.trials.check_workers(args, ["portfolio"], require_idle=False)), 2)

    def test_screen_gate_detects_client_worker_revision_mismatch(self):
        import remote
        args = self.staged("screen")
        with patch.object(remote, "connection", return_value=contextlib.nullcontext((object(), None))), \
             patch.object(remote, "request", return_value={"cooperative_modes": ["portfolio"], "trial_revision": "worker-rev"}), \
             patch("remote_config.resolve_remote", return_value=("nats://test", "a")):
            with self.assertRaisesRegex(ValueError, "reports revision worker-rev"):
                benchmark.trials.check_workers(args, ["portfolio"], "client-rev")

    def test_isolated_domain_channel_rejects_cross_channel_clause(self):
        row = record("domains")
        counters = {**dict.fromkeys(benchmark.TRIAL_IMPORT_KEYS, 0), "imported_clauses": 1,
                    "rejected": 0, "rejected_envelopes": 0}
        row.update(stage="screen", metadata={"cooperative": {"sharing": counters,
                   "participants": {"a": {"sharing": counters}, "b": {"sharing": counters}}}})
        benchmark.finish_record(row)
        self.assertTrue(row["sharing_telemetry_available"])
        self.assertIn("selected sharing mode", row["validation_error"])

    def test_worker_receipt_must_match_requested_solver_seed(self):
        row = record("single", worker="b", status="feasible")
        row.update(stage="screen", terminal_state="succeeded", requested_seed=104730, time_limit=300, threads=8,
                   requested_settings={"seed": 1, "backend": "cp_sat", "threads": 8, "time_limit": 300})
        benchmark.finish_record(row)
        self.assertIn("receipt", row["validation_error"])

    def test_best_of_solos_uses_faster_host_and_requires_both_valid_proofs(self):
        cases = [record("single", "a", status="optimal", proof=40),
                 record("single", "b", status="optimal", proof=70), record(status="optimal", proof=20)]
        for run in cases:
            run["objective"] = 50
        matched = benchmark.fastest_solo_proofs(benchmark.comparisons(cases), 2)
        self.assertEqual((matched[0]["fastest_solo"], matched[0]["observed_proof_ratio"]), ("a", 2))
        cases[1]["status"] = "feasible"
        self.assertIsNone(benchmark.fastest_solo_proofs(benchmark.comparisons(cases), 2)[0]["observed_proof_ratio"])

    def test_capped_proof_metric_includes_full_budget_without_a_schedule(self):
        baseline = record("portfolio", status="unknown")
        shared = record("bounds", status="optimal", proof=200.5)
        baseline.update(time_limit=300, time_limit_reached=True)
        shared.update(time_limit=300, reported_active_seconds=200.0, objective=400)
        pair = benchmark.comparisons([baseline, shared])[0]
        self.assertIsNone(pair["observed_proof_speedup"])
        self.assertEqual(pair["fixed_budget"]["capped_proof_active_seconds_saved"], 100)
        self.assertEqual(benchmark.repeated_comparisons([pair])[0]["mean_capped_proof_active_seconds_saved"], 100)

    def test_timeout_does_not_become_a_speedup(self):
        single = record("single", status="feasible")
        shared = record(status="optimal", proof=90)
        single["objective"], shared["objective"] = 200, 400
        result = benchmark.comparisons([single, shared])[0]
        self.assertFalse(result["paired_proofs_complete"])
        self.assertIsNone(result["observed_proof_speedup"])
        self.assertEqual(result["proof_outcome"], "shared_only")
        self.assertTrue(result["valid_pair"])

    def test_zero_import_runs_remain_in_policy_effectiveness_comparisons(self):
        baseline = record("portfolio", status="optimal", proof=180)
        shared = record(status="optimal", proof=120)
        baseline["objective"] = shared["objective"] = 400
        shared["native_imports"] = dict.fromkeys(benchmark.IMPORT_KEYS, 0)
        pair = benchmark.comparisons([baseline, shared])[0]
        self.assertTrue(pair["valid_pair"])
        self.assertFalse(pair["native_imports_observed"])
        self.assertEqual(pair["observed_proof_speedup"], 1.5)
        self.assertEqual(benchmark.repeated_comparisons([pair])[0]["zero_import_pairs"], 1)

    def test_screen_skips_only_failed_qualification_case_and_saves_reason(self):
        args = self.staged("screen", "--modes", "portfolio", "domains", "--warmup-seconds", "0")
        specs = [{"name": "empty"}, {"name": "informative"}]
        plan = benchmark.make_plan(args, specs)
        self.assertTrue(all(c["qualification"] for wave in plan[:2] for c in wave))
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            inputs = []
            for spec in specs:
                name = spec["name"]
                path = folder / f"{name}.input.json"
                path.write_bytes(b"{}")
                inputs.append({**spec, "prepared_model": str(path), "sha256": benchmark.hashlib.sha256(b"{}").hexdigest()})
            report = {"models": inputs, "plan": plan, "cases": [], "warmups": [], "configuration": {"stage": "screen"}}
            calls = []
            def complete(_args, wave, _specs, _folder, saved):
                calls.extend(wave)
                records = []
                for c in wave:
                    row = record(mode=c["mode"], worker=c["worker"], status="feasible")
                    row.update(c, case_number=c["number"], objective=5 if c["model"] == "informative" else None,
                               completed=True)
                    records.append(row)
                    benchmark.put_record(saved, row)
                return records, False
            with patch.object(benchmark.trials, "check_workers", return_value={}), \
                 patch.object(benchmark, "execute_wave", side_effect=complete), \
                 patch.object(benchmark, "write_summary"), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(benchmark.run_plan(args, report, folder), 0)
        self.assertCountEqual([c["mode"] for c in calls if c["model"] == "empty"], ["single", "single"])
        self.assertCountEqual([c["mode"] for c in calls if c["model"] == "informative"],
                              ["single","single","portfolio","domains"])
        self.assertEqual({v["mode"] for v in report["skipped_cases"].values()}, {"portfolio", "domains"})

    def test_target_comparison_retains_all_censoring_patterns(self):
        baseline = record("portfolio", status="feasible")
        shared = record(status="feasible")
        baseline.update(targets=[100, 200, 300, 400], target_observed_seconds={"100": 10, "200": 20},
                        objective=200, upper_bound=500, time_limit_reached=True)
        shared.update(targets=[100, 200, 300, 400], target_observed_seconds={"100": 5, "200": 25, "300": 30},
                      objective=300, upper_bound=400, time_limit_reached=True)
        pair = benchmark.comparisons([baseline, shared])[0]
        self.assertEqual({key: item["outcome"] for key, item in pair["target_outcomes"].items()},
                         {"100": "both", "200": "both", "300": "shared_only", "400": "neither"})
        self.assertEqual(pair["fixed_budget"]["objective_difference"], 100)
        self.assertEqual(pair["fixed_budget"]["upper_bound_difference"], -100)
        summary = benchmark.repeated_comparisons([pair])[0]
        self.assertEqual(summary["target_pairs"]["400"]["outcomes"]["neither"], 1)
        self.assertEqual(summary["proof_outcomes"]["neither"], 1)
        self.assertEqual(summary["fixed_budget"]["upper_bound_comparison"]["shared_tighter"], 1)
        baseline["target_observed_seconds"]["400"] = 50
        baseline["objective"] = 400
        self.assertEqual(benchmark.comparisons([baseline, shared])[0]["target_outcomes"]["400"]["outcome"], "baseline_only")

    def test_timeout_without_incumbent_is_a_valid_budget_outcome(self):
        baseline = record("portfolio", status="unknown")
        shared = record(status="feasible")
        baseline.update(time_limit_reached=True, returncode=1, upper_bound=400)
        shared.update(time_limit_reached=True, objective=300, upper_bound=400)
        pair = benchmark.comparisons([baseline, shared])[0]
        self.assertTrue(pair["valid_pair"])
        self.assertTrue(pair["fixed_budget"]["available"])
        self.assertEqual(pair["fixed_budget"]["incumbents"], "shared_only")
        self.assertIsNone(pair["fixed_budget"]["objective_difference"])
        shared["time_limit_reached"] = False
        self.assertFalse(benchmark.comparisons([baseline, shared])[0]["fixed_budget"]["available"])

    def test_fast_success_keeps_proof_and_target_counts(self):
        baseline = record("portfolio", status="optimal", proof=180)
        shared = record(status="optimal", proof=2)
        for run in (baseline, shared):
            run.update(objective=400, targets=[400], target_observed_seconds={"400": run["proof_observed_seconds"]})
        shared["too_fast_for_performance"] = True
        pair = benchmark.comparisons([baseline, shared])[0]
        self.assertTrue(pair["valid_pair"])
        self.assertTrue(pair["paired_proofs_complete"])
        self.assertEqual(pair["proof_outcome"], "both")
        self.assertIsNone(pair["observed_proof_speedup"])
        self.assertEqual(pair["target_outcomes"]["400"]["outcome"], "both")
        summary = benchmark.repeated_comparisons([pair])[0]
        self.assertEqual(summary["completed_proof_pairs"], 1)
        self.assertEqual(summary["proof_ratio_pairs"], 0)

    def test_completion_denominators_do_not_drop_hard_seeds(self):
        samples = []
        for seed in (1, 2, 3):
            baseline = record("portfolio", status="optimal", proof=180)
            shared = record(status="optimal" if seed < 3 else "feasible", proof=120 if seed < 3 else None)
            baseline.update(seed=seed, objective=400)
            shared.update(seed=seed, objective=400 if seed < 3 else 300, time_limit_reached=seed == 3)
            samples.extend([baseline, shared])
        summary = benchmark.repeated_comparisons(benchmark.comparisons(samples))[0]
        self.assertEqual(summary["valid_pairs"], 3)
        self.assertEqual(summary["proof_outcomes"], {"both": 2, "baseline_only": 1, "shared_only": 0, "neither": 0})
        self.assertEqual(summary["median_completed_proof_ratio"], 1.5)

    def test_recovered_participant_failure_invalidates_timing_even_if_parent_stayed_connected(self):
        baseline = record("portfolio", status="optimal", proof=180)
        shared = record(status="optimal", proof=120)
        baseline["objective"] = shared["objective"] = 400
        shared["participant_health"] = {"b": {"attempts_total": 2, "unavailable": False, "search_restarts": 1}}
        pair = benchmark.comparisons([baseline, shared])[0]
        self.assertFalse(pair["valid_pair"])
        self.assertIn("participant", pair["exclusion"])
        self.assertIsNone(pair["observed_proof_speedup"])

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
            "received": 20, "imported_solutions": 3, "imported_bounds": 2,
            "imported_cutoffs": 0, "rejected": 1, "rejected_envelopes": 0
        }}}
        benchmark.finish_record(run)
        self.assertEqual(run["worker_active_seconds"], 170)
        self.assertEqual(sum(run["native_imports"].values()), 5)
        self.assertEqual(run["sharing_rejections"], 1)

    def test_terminal_health_evidence_survives_report_ingestion(self):
        run = record()
        run.update(log="case_001.log", report="case_001.report.json")
        health = dict.fromkeys(benchmark.HEALTH_COUNTERS, 0)
        health.update(version=1, unavailable=False, attempts_total=1)
        counters = dict.fromkeys((*benchmark.IMPORT_KEYS, "rejected", "rejected_envelopes"), 0)
        report = {"version": 1, "job": {"state": "succeeded", "outcome": "optimal", "best_score": 400,
            "cooperative": {"sharing": counters}, "participants": {
                name: {"sharing": counters, "health": health} for name in ("a", "b")}}}
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / run["report"]).write_text(json.dumps(report))
            benchmark.read_terminal_report(run, folder)
        benchmark.finish_record(run)
        self.assertTrue(run["participant_health_available"])
        self.assertIsNone(benchmark.performance_issue(run))
        run["participant_health"]["b"]["connection_interruptions"] = 1
        self.assertIn("participant", benchmark.performance_issue(run))

    def test_missing_health_is_not_mistaken_for_no_incidents(self):
        run = record()
        benchmark.finish_record(run)
        self.assertFalse(run["participant_health_available"])

    def test_missing_participant_health_stops_suite_before_more_runs(self):
        run = record(status="optimal", proof=10)
        run.update(objective=400, returncode=0, participant_health_available=False)
        self.assertTrue(run["sharing_telemetry_available"])
        self.assertIn("update all workers", benchmark.case_error(run))
        run["participant_health_available"] = True
        run["participant_health"] = {"b": {"attempts_total": 1, "connection_interruptions": 1, "unavailable": False}}
        self.assertIsNone(benchmark.case_error(run))
        self.assertIsNotNone(benchmark.performance_issue(run))

    def test_final_bound_cannot_be_below_incumbent_or_known_optimum(self):
        for objective, optimum in ((400, None), (300, 400)):
            with self.subTest(objective=objective, optimum=optimum):
                run = record()
                run.update(objective=objective, known_optimum=optimum, upper_bound=350)
                benchmark.finish_record(run)
                self.assertIn("upper bound", run["validation_error"])

    def test_sharing_rejections_prevent_performance_claim(self):
        single = record("single", status="optimal", proof=180)
        shared = record(status="optimal", proof=120)
        single["objective"] = shared["objective"] = 400
        shared["sharing_rejections"] = 1
        self.assertIsNone(benchmark.comparisons([single, shared])[0]["observed_proof_speedup"])

    def test_actual_plan_freezes_reproducible_randomized_complete_blocks(self):
        args = benchmark.parser().parse_args(["model.json", "--workers", "a", "b", "--seeds", "1", "2",
                                              "--order-seed", "7", "--warmup-seconds", "0"])
        specifications = [{"name": "alpha"}, {"name": "beta"}]
        plan = benchmark.make_plan(args, specifications)
        self.assertEqual(plan, benchmark.make_plan(args, specifications))
        self.assertEqual([(plan[index][0]["model"], plan[index][0]["seed"]) for index in range(0, 20, 5)],
                         [("beta", 2), ("alpha", 2), ("alpha", 1), ("beta", 1)])
        self.assertEqual([wave[0]["mode"] for wave in plan[:5]], ["portfolio", "bounds", "solutions", "shared", "single"])
        for index in range(0, len(plan), 5):
            block = plan[index:index + 5]
            self.assertEqual({wave[0]["mode"] for wave in block}, {"single", "portfolio", "solutions", "bounds", "shared"})
            self.assertEqual({wave[0]["block"] for wave in block}, {index // 5 + 1})
            self.assertEqual([wave[0]["wave_position"] for wave in block], list(range(1, 6)))
            for wave in block:
                if wave[0]["mode"] == "single":
                    self.assertEqual([case["worker"] for case in wave], ["a", "b"])
                else:
                    self.assertEqual(len(wave), 1)
        self.assertEqual([case["number"] for wave in plan for case in wave], list(range(1, 25)))
        args.order_seed = 8
        self.assertNotEqual(plan, benchmark.make_plan(args, specifications))

    def test_command_comparison_uses_equal_threads_and_budget(self):
        args = benchmark.parser().parse_args(["model.json", "--workers", "a", "b"])
        single = benchmark.command(args, "frozen.json", "single", "a", 2, "out.json")
        shared = benchmark.command(args, "frozen.json", "shared", "a", 2, "out.json")
        self.assertEqual(single[single.index("--threads") + 1], shared[shared.index("--threads") + 1])
        self.assertEqual(single[single.index("--time-limit") + 1], "900")
        self.assertEqual(shared[shared.index("--cooperative-strategy") + 1], "shared")
        self.assertEqual(args.modes, ["portfolio", "solutions", "bounds", "shared"])
        self.assertEqual(args.threads, 8)
        self.assertNotEqual(single[single.index("--report-file") + 1], single[single.index("-o") + 1])

    def test_current_timestamped_monitoring_events_are_counted(self):
        run = record()
        benchmark.observe(run, "[2026-12-01 20:45:43] Monitoring interrupted: worker unavailable", 20)
        benchmark.observe(run, "[2026-12-01 20:45:45] Monitoring resumed: same worker session", 22)
        benchmark.observe(run, "Best score: 300  Upper bound: 400", 23)
        self.assertEqual(run["connection_losses"], 1)
        self.assertEqual(run["monitoring_recoveries"], 1)

    def test_missing_import_telemetry_is_not_zero(self):
        run = record(status="unknown")
        benchmark.finish_record(run)
        self.assertIsNone(run["native_imports"]["imported_solutions"])
        self.assertIsNone(run["sharing_rejections"])
        self.assertFalse(run["sharing_telemetry_available"])

    def test_terminal_report_retains_imports_without_a_feasible_result(self):
        run = record(status="unknown")
        run.update(log="case_001.log", report="case_001.report.json")
        counters = {"imported_solutions": 0, "imported_bounds": 2, "imported_cutoffs": 0,
                    "rejected": 0, "rejected_envelopes": 0}
        report = {"version": 1, "worker": "a", "instance": "original-session", "job": {
            "state": "failed", "outcome": "unknown", "stop_reason": "time_limit", "active_seconds": 60,
            "cooperative": {"sharing": counters, "worker_active_seconds": 120},
            "participants": {name: {"sharing": counters} for name in ("a", "b")}
        }, "monitoring": {"interruptions": 1, "recoveries": 1}}
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / run["report"]).write_text(json.dumps(report))
            benchmark.read_terminal_report(run, folder)
        benchmark.finish_record(run)
        self.assertEqual(run["native_imports"]["imported_bounds"], 2)
        self.assertTrue(run["sharing_telemetry_available"])
        self.assertTrue(run["time_limit_reached"])
        self.assertEqual(run["connection_losses"], 1)

    def test_terminal_report_preserves_applied_solver_settings(self):
        run = record("single")
        run.update(log="case_001.log", metadata={"settings": {"applied_threads": 8}})
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "case_001.report.json").write_text(json.dumps({"version": 1, "job": {"settings": {"threads": 16}}}))
            benchmark.read_terminal_report(run, folder)
        self.assertEqual(run["metadata"]["settings"], {"applied_threads": 8})
        self.assertEqual(run["requested_settings"], {"threads": 16})

    def test_unintended_channel_imports_invalidate_a_mode(self):
        run = record(mode="bounds")
        run["metadata"] = {"cooperative": {"sharing": {"imported_solutions": 1}}}
        benchmark.finish_record(run)
        self.assertIn("selected sharing mode", run["validation_error"])

    def test_fast_or_interrupted_runs_cannot_claim_speedup(self):
        baseline = record("single", status="optimal", proof=20)
        shared = record(status="optimal", proof=10)
        baseline["objective"] = shared["objective"] = 400
        for field, value in (("too_fast_for_performance", True), ("connection_losses", 1),
                             ("resumed", True), ("sharing_telemetry_available", False)):
            changed = dict(shared)
            changed[field] = value
            self.assertIsNone(benchmark.comparisons([baseline, changed])[0]["observed_proof_speedup"])

    def test_thread_counts_cannot_be_mixed_into_a_pair(self):
        baseline = record("single", status="optimal", proof=20)
        shared = record(status="optimal", proof=10)
        baseline.update(objective=400, threads=8)
        shared.update(objective=400, threads=16)
        self.assertEqual(benchmark.comparisons([baseline, shared]), [])

    def test_plan_has_parallel_singles_separate_modes_and_measured_warmups(self):
        args = benchmark.parser().parse_args(["model.json", "--workers", "a", "b", "--seeds", "1"])
        plan = benchmark.make_plan(args, [{"name": "test"}])
        self.assertEqual(len(plan), 9)
        self.assertEqual(len(plan[0]), 2)
        self.assertTrue(all(case["warmup"] for wave in plan[:4] for case in wave))
        self.assertTrue(all(not case["warmup"] for wave in plan[4:] for case in wave))
        self.assertEqual([case["number"] for wave in plan for case in wave], list(range(1, 14)))
        self.assertEqual(sum(max(case["time_limit"] for case in wave) for wave in plan), 4620)
        self.assertEqual({case["mode"] for wave in plan[4:] for case in wave}, {"single", "portfolio", "solutions", "bounds", "shared"})
        for repeat, wave in enumerate(plan[:3], 1):
            self.assertEqual([case["worker"] for case in wave], ["a", "b"])
            self.assertTrue(all(case["mode"] == "single" and case["seed"] == 1 and case["time_limit"] == 30
                                and case["warmup_repeat"] == repeat for case in wave))
        self.assertEqual(plan[3][0]["mode"], "shared")

    def test_full_suite_plan_retains_every_case_mode_and_seed(self):
        args = benchmark.parser().parse_args(["--suite", "--workers", "a", "b"])
        plan = benchmark.make_plan(args, benchmark.selected_specs(args))
        warmups = [wave for wave in plan if wave[0]["warmup"]]
        comparisons = [wave for wave in plan if not wave[0]["warmup"]]
        self.assertEqual(len(warmups), 4)
        self.assertEqual(sum(map(len, warmups)), 7)
        self.assertEqual(len(comparisons), 75)
        self.assertEqual(sum(map(len, comparisons)), 90)
        self.assertEqual(sum(max(case["time_limit"] for case in wave) for wave in plan), 67620)
        self.assertEqual({case["model"] for wave in comparisons for case in wave}, {
            "satellite", "production", "furnished_room", "furnished_room_hard", "furnished_room_rewards"
        })

    def test_warmup_repeats_validate_and_zero_seconds_disables_all_warmups(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            benchmark.parser().parse_args(["model.json", "--warmup-repeats", "0"])
        args = benchmark.parser().parse_args(["model.json", "--workers", "a", "b", "--warmup-seconds", "0"])
        self.assertFalse(any(case["warmup"] for wave in benchmark.make_plan(args, [{"name": "test"}]) for case in wave))

    def test_warmup_report_compares_matched_repeats_without_inventing_missing_targets(self):
        initial = record("single")
        initial.update(case_number=1, warmup_repeat=1, seed=1, threads=8, time_limit=30,
                       wall_elapsed_seconds=33, reported_active_seconds=30, first_running_observed_seconds=1,
                       first_feasible_observed_seconds=5, objective=100, upper_bound=400,
                       targets=[100, 200], target_observed_seconds={"100": 5})
        repeat = dict(initial, case_number=3, warmup_repeat=2, wall_elapsed_seconds=32,
                      first_feasible_observed_seconds=4, first_running_observed_seconds=0.5, objective=200,
                      target_observed_seconds={"100": 4, "200": 20})
        for run in (initial, repeat):
            benchmark.finish_record(run)
        measurements = benchmark.warmup_comparisons([repeat, initial])[0]
        self.assertTrue(measurements["initial_available"])
        self.assertEqual([run["repeat"] for run in measurements["runs"]], [1, 2])
        self.assertEqual(measurements["runs"][0]["non_active_wall_seconds"], 3)
        self.assertEqual(measurements["runs"][1]["difference_from_initial"]["wall_elapsed_seconds"], -1)
        self.assertEqual(measurements["runs"][0]["target_outcomes"]["200"], "censored")
        self.assertNotIn("200", measurements["runs"][0]["target_observed_seconds"])

    def test_wall_checkpoints_use_observations_and_only_carry_forward_proofs(self):
        run = record("single")
        run.update(time_limit=900, wall_elapsed_seconds=350, progress=[
            {"observed_seconds": 10, "objective": 100, "upper_bound": 500},
            {"observed_seconds": 100, "objective": 200, "upper_bound": 400}])
        points = benchmark.wall_checkpoints(run)
        self.assertEqual(points["60"]["objective"], 100)
        self.assertEqual(points["300"]["objective"], 200)
        self.assertFalse(points["600"]["observed"])
        self.assertIsNone(points["600"]["objective"])
        run.update(status="optimal", proof_observed_seconds=340, objective=400)
        points = benchmark.wall_checkpoints(run)
        self.assertEqual(points["300"]["objective"], 200)
        self.assertTrue(points["600"]["proved"])
        self.assertEqual(points["900"]["objective"], 400)
        self.assertEqual(points["900"]["upper_bound"], 400)

    def test_wall_checkpoint_pairs_report_differences_at_the_same_observed_time(self):
        baseline = record("portfolio")
        shared = record()
        for run, score, bound in ((baseline, -38, -32), (shared, -36, -34)):
            run.update(time_limit=600, wall_elapsed_seconds=610,
                       progress=[{"observed_seconds": 30, "objective": score, "upper_bound": bound}])
        pair = benchmark.comparisons([baseline, shared])[0]
        self.assertEqual(set(pair["wall_checkpoints"]), {"60", "300", "600"})
        self.assertEqual(pair["wall_checkpoints"]["300"]["objective_difference"], 2)
        self.assertEqual(pair["wall_checkpoints"]["300"]["upper_bound_difference"], -2)

    def test_single_baselines_actually_overlap_and_keep_unique_records(self):
        args = benchmark.parser().parse_args(["model.json", "--workers", "a", "b"])
        barrier = threading.Barrier(2)
        def fake_run(_args, _spec, mode, worker, _seed, _folder, number, *_rest):
            barrier.wait(timeout=2)
            result = record(mode, worker)
            result.update(case_number=number, completed=True, interrupted=False, returncode=0,
                          warmup=False, log=f"case_{number:03d}.log")
            benchmark.finish_record(result)
            return result
        wave = [{"number": number, "model": "test", "mode": "single", "worker": worker,
                 "seed": 1, "time_limit": 60, "warmup": False} for number, worker in enumerate(("a", "b"), 1)]
        report = {"cases": [], "warmups": []}
        with tempfile.TemporaryDirectory() as directory, patch.object(benchmark, "run_case", side_effect=fake_run):
            completed, interrupted = benchmark.execute_wave(args, wave, {"test": {}}, Path(directory), report)
            saved = json.loads((Path(directory) / "results.json").read_text())
        self.assertFalse(interrupted)
        self.assertEqual(len(completed), 2)
        self.assertEqual([item["case_number"] for item in saved["cases"]], [1, 2])

    def test_reattachment_requires_original_instance_and_never_runs_again(self):
        args = benchmark.parser().parse_args([])
        receipt = {"instance": "old-session", "job": {"name": "model-00001"}}
        argv = benchmark.result_command(args, receipt, "a", "shared", Path("case_001.result.json"))
        self.assertIn("result", argv)
        self.assertNotIn("run", argv)
        self.assertEqual(argv[argv.index("--expected-instance") + 1], "old-session")
        with self.assertRaisesRegex(ValueError, "worker session"):
            benchmark.result_command(args, {"job": receipt["job"]}, "a", "shared", Path("case_001.result.json"))

    def test_reanalysis_corrects_old_outage_counts_without_submitting(self):
        run = record("single", status="optimal", proof=302)
        run.update(log="case_001.log", objective=400, threads=16, reported_active_seconds=302)
        benchmark.finish_record(run)
        before = dict(run["target_observed_seconds"])
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()), \
                patch.object(benchmark.subprocess, "Popen", side_effect=AssertionError("must not submit")):
            folder = Path(directory)
            (folder / "results.json").write_text(json.dumps({"cases": [run]}))
            (folder / run["log"]).write_text("[2026-12-01 20:45:43] Monitoring interrupted: delayed\\n"
                                             "[2026-12-01 20:45:45] Monitoring resumed: same session\\n".replace("\\n", "\n"))
            self.assertEqual(benchmark.reanalyze(folder), 0)
            updated = json.loads((folder / "results.json").read_text())["cases"][0]
        self.assertEqual(updated["connection_losses"], 1)
        self.assertEqual(updated["threads"], 16)
        self.assertEqual(updated["proof_observed_seconds"], 302)
        self.assertEqual(updated["target_observed_seconds"], before)

    def test_resume_rejects_changed_or_unverifiable_revision_before_clients_start(self):
        for original, current, code in (("old", "new", 0), ("old", "", 1), (None, "new", 0)):
            with self.subTest(original=original, current=current), tempfile.TemporaryDirectory() as directory, \
                    contextlib.redirect_stderr(io.StringIO()), \
                    patch.object(benchmark.subprocess, "run", return_value=SimpleNamespace(returncode=code, stdout=current)), \
                    patch.object(benchmark.subprocess, "Popen") as launch:
                folder = Path(directory)
                (folder / "results.json").write_text(json.dumps({
                    "format_version": 2, "plan": [[{}]], "revision": original
                }))
                self.assertEqual(benchmark.main(["--resume", str(folder)]), 1)
                launch.assert_not_called()

    def test_resume_allows_same_revision(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(benchmark.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="same\n")), \
                patch.object(benchmark, "restore_records"), patch.object(benchmark, "run_plan", return_value=0) as execute:
            folder = Path(directory)
            (folder / "results.json").write_text(json.dumps({
                "format_version": 2, "plan": [[{}]], "revision": "same", "configuration": {},
                "cases": [], "warmups": []
            }))
            self.assertEqual(benchmark.main(["--resume", str(folder)]), 0)
            execute.assert_called_once()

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
