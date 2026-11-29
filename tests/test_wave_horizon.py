"""Horizon changes preserve absolute windows or report unsupported cases."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import wave_model


ROOT = Path(__file__).resolve().parents[1]


def model(duration=0, windows=None):
    value = {
        "simulation_duration": 4,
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

    def test_preview_identifies_unsupported_horizon_without_writing_outputs(self):
        study = {"experiment": [{"simulation_durations": [2]}]}
        process, report, scenarios = self.run_study(model(windows=[[1, 4]]), study, preview=True)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertIn("Unsupported:", process.stdout)
        self.assertIn("new final tick 2", process.stdout)
        self.assertIsNone(report)
        self.assertEqual(scenarios, {})

    def test_forbidden_new_final_tick_is_unsupported_without_hiding_other_cases(self):
        for interval in ([1, 4], [2, 4]):
            with self.subTest(interval=interval):
                study = {"experiment": [{"name": "horizon", "simulation_durations": [2, 5]}],
                         "target": 3}
                process, report, scenarios = self.run_study(model(windows=[interval]), study, save=True)
                self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
                self.assertEqual([case["status"] for case in report["cases"]],
                                 ["optimal", "unsupported", "optimal"])
                case = report["cases"][1]
                for field in ("objective", "best_bound", "utility_interval", "delta_interval"):
                    self.assertIsNone(case[field])
                self.assertEqual(case["delta_status"], "not_comparable")
                self.assertEqual(case["target_status"], "unsupported")
                self.assertEqual(case["preservation_status"], "unsupported")
                self.assertIn("instantaneous event 1", case["diagnostic"])
                self.assertIn("new final tick 2", process.stderr)
                self.assertNotIn("scenario_file", case)
                self.assertEqual(set(scenarios), {"baseline.json", "case-002.json"})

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
        for interval in ([2, 2], [5, 5], [3, 1], [-1, 1], [3, 5]):
            with self.subTest(interval=interval):
                study = {"experiment": [{"simulation_durations": [2]}]}
                process, report, scenarios = self.run_study(model(windows=[interval]), study, save=True)
                self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
                self.assertIn("invalid input model", process.stderr)
                self.assertIsNone(report)
                self.assertEqual(scenarios, {})

    def test_invalid_authored_alternatives_are_not_repaired_or_mislabeled_unsupported(self):
        invalid = [[[2, 2]], [[5, 5]], [[3, 1]], [[-1, 1]], [[3, 5]], [[1, 4], [2, 2]]]
        study = {
            "experiment": [
                {"name": "short", "simulation_durations": [2]},
                {"name": "windows", "event_id": 1, "forbidden_intervals": invalid}
            ],
            "combine": [["short", "windows"]]
        }
        process, report, _ = self.run_study(model(), study)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual([case["status"] for case in report["cases"][:2]], ["optimal", "optimal"])
        self.assertEqual([case["status"] for case in report["cases"][2:]], ["invalid_model"] * 12)
        for case in report["cases"][2:]:
            self.assertIn("forbidden interval", case["diagnostic"])
            self.assertIsNone(case["objective"])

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
                self.assertIn("unsupported_reason", horizon_only)
                combined = cases[-1]
                self.assertNotIn("unsupported_reason", combined)
                self.assertEqual(combined["model"]["event_time_restrictions"]["1"]
                                 ["forbidden_run_intervals"], [[1, 2]])


if __name__ == "__main__":
    unittest.main()
