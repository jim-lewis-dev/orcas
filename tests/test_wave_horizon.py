"""Horizon changes preserve forbidden running intervals and instantaneous ticks."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import wave_model


ROOT = Path(__file__).resolve().parents[1]


def model(duration=0, windows=None, horizon=4):
    value = {
        "simulation_duration": horizon,
        "resource_dictionary": {"resources": []},
        "initial_resource_levels": {},
        "event_dictionary": {"events": [{
            "id": 1, "name": "Event", "duration": duration,
            "utility": 1, "resource_use": {}
        }]}
    }
    if windows is not None:
        value["event_time_restrictions"] = {"1": {"forbidden_run_intervals": windows}}
    return value


class WaveHorizonTests(unittest.TestCase):
    def run_study(self, source, study, save=False, preview=False):
        with tempfile.TemporaryDirectory(prefix="orcas-wave-horizon-") as directory:
            folder = Path(directory)
            model_path = folder / "model.json"
            study_path = folder / "study.json"
            report_path = folder / "report.json"
            scenarios_path = folder / "scenarios"
            model_bytes = json.dumps(source).encode()
            study_bytes = json.dumps(study).encode()
            model_path.write_bytes(model_bytes)
            study_path.write_bytes(study_bytes)
            command = [sys.executable, str(ROOT / "wave.py"), str(model_path), str(study_path),
                       "--threads", "1", "--time-limit", "1", "--budget", "10"]
            command += ["--preview"] if preview else ["-o", str(report_path)]
            if save:
                command += ["--save-scenarios", str(scenarios_path)]
            process = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=20)
            report = json.loads(report_path.read_text()) if report_path.exists() else None
            scenarios = {path.name: json.loads(path.read_text())
                         for path in scenarios_path.glob("*.json")}
            self.assertEqual(model_path.read_bytes(), model_bytes)
            self.assertEqual(study_path.read_bytes(), study_bytes)
            return process, report, scenarios

    def test_preview_lists_point_window_horizon_cases_without_writing_outputs(self):
        study = {"experiment": [{"simulation_durations": [3, 2, 1]}]}
        process, report, scenarios = self.run_study(model(windows=[[2, 5]]), study, preview=True)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertIn("1 baseline + 3 individual alternatives", process.stdout)
        self.assertIn("case-003:", process.stdout)
        self.assertIsNone(report)
        self.assertEqual(scenarios, {})

    def test_point_windows_keep_new_final_ticks_forbidden_and_export_every_case(self):
        study = {"experiment": [{"name": "horizon", "simulation_durations": [3, 2, 1]}]}
        for horizon in (4, 5):
            with self.subTest(horizon=horizon):
                process, report, scenarios = self.run_study(
                    model(windows=[[2, 5]], horizon=horizon), study, save=True)
                self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
                self.assertEqual([case["status"] for case in report["cases"]], ["optimal"] * 4)
                self.assertEqual(set(scenarios), {"baseline.json", "case-001.json",
                                                  "case-002.json", "case-003.json"})
                windows = [[[2, 5]], [[2, 4]], [[2, 3]], []]
                baseline_starts = [0, 1] if horizon == 4 else [0, 1, 5]
                for case, expected_windows, starts in zip(
                        report["cases"], windows, [baseline_starts, [0, 1], [0, 1], [0, 1]]):
                    scenario = scenarios[case["id"] + ".json"]
                    self.assertEqual(scenario["event_time_restrictions"]["1"]
                                     ["forbidden_run_intervals"], expected_windows)
                    timeline = scenario["solution"]["event_timeline"]["starts"]
                    self.assertEqual([tick for tick, events in enumerate(timeline) if 1 in events], starts)
                    self.assertEqual(case["objective"], len(starts))
                    self.assertEqual(case["best_bound"], len(starts))
                    self.assertEqual(case["utility_interval"], {"lower": len(starts), "upper": len(starts)})
                    self.assertIn("scenario_file", case)

    def test_explicit_point_windows_combine_with_shorter_horizons(self):
        study = {"experiment": [
            {"name": "short", "simulation_durations": [3, 2, 1]},
            {"name": "window", "event_id": 1, "forbidden_intervals": [[[2, 5]]]}
        ], "combine": [["short", "window"]]}
        for horizon in (4, 5):
            with self.subTest(horizon=horizon):
                process, report, scenarios = self.run_study(model(horizon=horizon), study, save=True)
                self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
                self.assertEqual([case["status"] for case in report["cases"]], ["optimal"] * 8)
                for case in report["cases"]:
                    if "window" not in case["changes"]:
                        continue
                    changed_horizon = case["changes"].get("short", horizon)
                    expected = [[2, min(5, changed_horizon + 1)]] if changed_horizon >= 2 else []
                    self.assertEqual(scenarios[case["id"] + ".json"]["event_time_restrictions"]["1"]
                                     ["forbidden_run_intervals"], expected)
                    self.assertEqual(case["objective"], 3 if changed_horizon == 5 else 2)

    def test_safe_clipping_drops_empty_intersections_and_preserves_legal_final_ticks(self):
        for duration, interval, expected, remaining in (
            (1, [2, 4], 2, []),
            (0, [1, 2], 2, [[1, 2]]),
            (0, [3, 4], 3, [])
        ):
            with self.subTest(duration=duration, interval=interval):
                study = {"experiment": [{"simulation_durations": [2]}]}
                process, report, scenarios = self.run_study(
                    model(duration, [interval]), study, save=True)
                self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
                self.assertEqual([case["status"] for case in report["cases"]], ["optimal", "optimal"])
                self.assertEqual(report["cases"][1]["objective"], expected)
                self.assertEqual(scenarios["case-001.json"]["event_time_restrictions"]["1"]
                                 ["forbidden_run_intervals"], remaining)

    def test_invalid_authored_baseline_windows_are_rejected_before_clipping(self):
        for duration in (0, 1):
            invalid = [[2, 2], [5, 5], [3, 1], [-1, 1], [3, 6 if duration == 0 else 5]]
            for interval in invalid:
                with self.subTest(duration=duration, interval=interval):
                    study = {"experiment": [{"simulation_durations": [2]}]}
                    process, report, scenarios = self.run_study(
                        model(duration, [interval]), study, save=True)
                    self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
                    self.assertIn("invalid input model", process.stderr)
                    self.assertIsNone(report)
                    self.assertEqual(scenarios, {})

    def test_invalid_authored_alternatives_are_not_repaired_by_shortening(self):
        for duration in (0, 1):
            with self.subTest(duration=duration):
                invalid = [[[2, 2]], [[5, 5]], [[3, 1]], [[-1, 1]],
                           [[3, 6 if duration == 0 else 5]], [[1, 4], [2, 2]]]
                study = {
                    "experiment": [
                        {"name": "short", "simulation_durations": [2]},
                        {"name": "windows", "event_id": 1, "forbidden_intervals": invalid}
                    ],
                    "combine": [["short", "windows"]]
                }
                process, report, _ = self.run_study(model(duration), study)
                self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
                self.assertEqual([case["status"] for case in report["cases"][:2]], ["optimal", "optimal"])
                self.assertEqual([case["status"] for case in report["cases"][2:]], ["invalid_model"] * 12)
                for case in report["cases"][2:]:
                    self.assertIn("forbidden interval", case["diagnostic"])
                    self.assertIsNone(case["objective"])

    def test_duration_change_clips_inherited_point_window_at_unchanged_horizon(self):
        study = {"experiment": [{"event_id": 1, "event_alternatives": [
            {"duration": 1, "resource_use": {}}]}]}
        for interval, remaining, objective in (([4, 5], [], 4), ([2, 5], [[2, 4]], 2)):
            with self.subTest(interval=interval):
                process, report, scenarios = self.run_study(model(windows=[interval]), study, save=True)
                self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
                self.assertEqual([case["status"] for case in report["cases"]], ["optimal", "optimal"])
                self.assertEqual(report["cases"][1]["objective"], objective)
                self.assertEqual(scenarios["case-001.json"]["event_time_restrictions"]["1"]
                                 ["forbidden_run_intervals"], remaining)

    def test_explicit_final_point_window_is_invalid_for_positive_duration(self):
        window = {"name": "window", "event_id": 1, "forbidden_intervals": [[[4, 5]]]}
        duration = {"name": "duration", "event_id": 1,
                    "event_alternatives": [{"duration": 1, "resource_use": {}}]}
        process, report, _ = self.run_study(model(1), {"experiment": [window]})
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual([case["status"] for case in report["cases"]], ["optimal", "invalid_model"])
        for experiments in ([duration, window], [window, duration]):
            with self.subTest(experiments=experiments):
                study = {"experiment": experiments, "combine": [["duration", "window"]]}
                process, report, _ = self.run_study(model(), study)
                self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
                self.assertEqual([case["status"] for case in report["cases"]],
                                 ["optimal", "optimal", "optimal", "invalid_model"])
                self.assertIn("forbidden interval", report["cases"][-1]["diagnostic"])

    def test_clipping_uses_final_event_duration_independently_of_experiment_order(self):
        short = {"name": "short", "simulation_durations": [2]}
        duration = {"name": "duration", "event_id": 1,
                    "event_alternatives": [{"duration": 1, "resource_use": {}}]}
        source = model(windows=[[1, 4]])
        for experiments in ([short, duration], [duration, short]):
            with self.subTest(experiments=experiments):
                study = {"experiment": experiments, "combine": [["short", "duration"]]}
                cases = wave_model.generate_cases(source, wave_model.prepare_study(source, study))
                horizon_only = next(case for case in cases if case["changes"] == {"short": 2})
                self.assertEqual(horizon_only["model"]["event_time_restrictions"]["1"]
                                 ["forbidden_run_intervals"], [[1, 3]])
                combined = cases[-1]
                self.assertEqual(combined["model"]["event_time_restrictions"]["1"]
                                 ["forbidden_run_intervals"], [[1, 2]])


if __name__ == "__main__":
    unittest.main()
