"""WAVE CLI experiments use fresh solves without changing their input models."""

import json
import contextlib
import importlib.util
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
WAVE = ROOT / "wave.py"
ECHO = ROOT / "bin/echo"
BACKENDS = ("cp_sat", "cbc", "highs", "glpk", "scip")


def complementary_resources():
    return {
        "simulation_duration": 2,
        "resource_dictionary": {"resources": [
            {"id": 1, "name": "R", "min": 0, "max": 5},
            {"id": 2, "name": "S", "min": 0, "max": 5},
        ]},
        "event_dictionary": {"events": [{
            "id": 1, "name": "Joint production", "duration": 1, "utility": 10,
            "resource_use": {"1": [-2, 0], "2": [-2, 0]},
        }]},
        "initial_resource_levels": {"1": 1, "2": 1},
        "event_maximum_occurrences": {"1": 1},
        "solution": {"status": "optimal", "objective": 999,
                     "note": "This old result must neither be trusted nor overwritten."},
    }


def complementary_study():
    return {
        "experiment": [
            {"name": "left", "resource_id": 1, "initial_levels": [2]},
            {"name": "right", "resource_id": 2, "initial_levels": [2]},
        ],
        "combine": [["left", "right"]],
        "target": 10,
    }


def alternative_event_model():
    source = complementary_resources()
    source["initial_resource_levels"] = {"1": 2, "2": 3}
    source["event_dictionary"]["events"][0]["resource_use"] = {"1": [-3, 0], "2": [-4, 0]}
    return source


def event_alternatives():
    return [
        {"duration": 2, "resource_use": {"1": [-2, 0, 0], "2": [-5, 0, 0]}},
        {"duration": 2, "resource_use": {"1": [-4, 0, 0], "2": [-3, 0, 0]}},
    ]


class WaveCLI(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="orcas-wave-")
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.model = self.folder / "problem with spaces.json"
        self.study = self.folder / "study.json"
        self.report = self.folder / "report.json"
        self.write(self.model, complementary_resources())
        self.write(self.study, complementary_study())

    @staticmethod
    def write(path, data):
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    @staticmethod
    def load_wave_module():
        spec = importlib.util.spec_from_file_location("orcas_wave_cli_test", WAVE)
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: module}), patch.object(sys, "path", [str(ROOT), *sys.path]):
            spec.loader.exec_module(module)
        return module

    def run_wave(self, backend="cp_sat", extra=(), source=None, output=None):
        arguments = [sys.executable, str(WAVE), str(source or self.model), str(self.study),
                     "-o", str(output or self.report), "--backend", backend,
                     "--time-limit", "5", "--budget", "30"]
        return subprocess.run([*arguments, *map(str, extra)], capture_output=True,
                              text=True, timeout=45)

    def accepted(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertIsInstance(report, dict)
        self.assertTrue(report["cases"])
        self.assertEqual(report["cases"][0]["id"], "baseline")
        return report

    @staticmethod
    def by_changes(report):
        return {tuple(sorted(case["changes"].items())): case for case in report["cases"]}

    def rejected_without_clobber(self, result, original_model, original_study, report_bytes):
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.model.read_bytes(), original_model)
        self.assertEqual(self.study.read_bytes(), original_study)
        self.assertEqual(self.report.read_bytes(), report_bytes)
        self.assertTrue(result.stderr.strip(), "rejected request has no diagnostic")

    def test_complementarity_uses_fresh_baseline_on_all_backends_without_editing_inputs(self):
        original_model, original_study = self.model.read_bytes(), self.study.read_bytes()
        expected = {(): 0, (("left", 2),): 0, (("right", 2),): 0,
                    (("left", 2), ("right", 2)): 10}
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result = self.run_wave(backend)
                report = self.accepted(result)
                self.assertEqual(report["study"], complementary_study())
                cases = self.by_changes(report)
                self.assertEqual(set(cases), set(expected))
                for changes, objective in expected.items():
                    case = cases[changes]
                    self.assertEqual(case["status"], "optimal")
                    self.assertEqual(case["objective"], objective)
                    self.assertEqual(case["best_bound"], objective)
                    self.assertGreaterEqual(case["elapsed_seconds"], 0)
                    self.assertEqual(case["utility_interval"]["lower"], objective)
                    self.assertEqual(case["utility_interval"]["upper"], objective)
                    self.assertEqual(case["delta_interval"]["lower"], objective)
                    self.assertEqual(case["delta_interval"]["upper"], objective)
                self.assertEqual(len(report["interactions"]), 1)
                interaction = report["interactions"][0]
                self.assertEqual(set(interaction["dimensions"]), {"left", "right"})
                self.assertEqual(interaction["status"], "positive")
                self.assertEqual(interaction["interaction_interval"], {"lower": 10, "upper": 10})
                self.assertEqual(self.model.read_bytes(), original_model)
                self.assertEqual(self.study.read_bytes(), original_study)
                self.assertEqual({path.name for path in self.folder.iterdir()},
                                 {self.model.name, self.study.name, self.report.name})

    def test_bundled_constraint_study_has_consistent_bounds_on_all_backends(self):
        source = ROOT / "problems/wave/model.json"
        study = ROOT / "problems/wave/constraint_study.json"
        original_model, original_study = source.read_bytes(), study.read_bytes()
        self.study.write_bytes(original_study)
        objectives = [10, 10, 0, 10, 10, 0, None, 10, 10, None, 0,
                      10, 10, 10, 10, 0, 10, 0, 10, None, 10, 25]
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                report = self.accepted(self.run_wave(backend, source=source))
                self.assertEqual(len(report["cases"]), len(objectives))
                for case, objective in zip(report["cases"], objectives):
                    with self.subTest(case=case["id"]):
                        self.assertEqual(case["status"],
                                         "infeasible" if objective is None else "optimal")
                        self.assertEqual(case["objective"], objective)
                        self.assertEqual(case["best_bound"], objective)
                        expected_interval = (None if objective is None else
                                             {"lower": objective, "upper": objective})
                        self.assertEqual(case["utility_interval"], expected_interval)
                self.assertEqual(source.read_bytes(), original_model)
                self.assertEqual(study.read_bytes(), original_study)

    def test_profiles_are_independent_until_combined_and_event_alternatives_stay_together(self):
        self.write(self.model, alternative_event_model())
        study = {"experiment": [
            {"name": "R use", "event_id": 1, "resource_id": 1,
             "resource_use_profiles": [[-2, 0], [-4, 0]]},
            {"name": "S use", "event_id": 1, "resource_id": 2,
             "resource_use_profiles": [[-3, 0], [-5, 0]]},
        ]}
        self.write(self.study, study)
        independent = self.accepted(self.run_wave())
        self.assertEqual(len(independent["cases"]), 5)
        self.assertEqual([case["objective"] for case in independent["cases"]], [0] * 5)

        study["combine"] = [["R use", "S use"]]
        self.write(self.study, study)
        combined = self.accepted(self.run_wave())
        self.assertEqual(len(combined["cases"]), 9)
        winners = [case for case in combined["cases"] if case["objective"] == 10]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0]["changes"], {"R use": [-2, 0], "S use": [-3, 0]})

        self.write(self.study, {"experiment": [
            {"event_id": 1, "event_alternatives": event_alternatives()},
        ]})
        bundled = self.accepted(self.run_wave())
        self.assertEqual(len(bundled["cases"]), 3)
        # The cheaper R=2/S=3 mixture is not one of the two supplied designs.
        self.assertEqual([case["objective"] for case in bundled["cases"]], [0, 0, 0])
        self.assertEqual([next(iter(case["changes"].values())) for case in bundled["cases"][1:]],
                         event_alternatives())
        self.assertEqual(bundled["study"], {"experiment": [
            {"event_id": 1, "event_alternatives": event_alternatives()},
        ]})

    def test_event_alternatives_combine_with_initial_levels_on_every_backend(self):
        self.write(self.model, alternative_event_model())
        study = {"experiment": [
            {"name": "Design", "event_id": 1, "event_alternatives": event_alternatives()},
            {"name": "R stock", "resource_id": 1, "initial_levels": [4]},
        ], "combine": [["Design", "R stock"]]}
        self.write(self.study, study)
        original_model, original_study = self.model.read_bytes(), self.study.read_bytes()
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                report = self.accepted(self.run_wave(backend))
                self.assertEqual([case["objective"] for case in report["cases"]], [0, 0, 0, 0, 0, 10])
                self.assertEqual([case["status"] for case in report["cases"]], ["optimal"] * 6)
                self.assertEqual(report["cases"][-1]["changes"],
                                 {"Design": event_alternatives()[1], "R stock": 4})
                self.assertEqual(report["study"], study)
                self.assertEqual(self.model.read_bytes(), original_model)
                self.assertEqual(self.study.read_bytes(), original_study)

    def test_preview_lists_exact_cases_without_solver_or_outputs(self):
        module = self.load_wave_module()
        original_model, original_study = self.model.read_bytes(), self.study.read_bytes()
        output, error = io.StringIO(), io.StringIO()
        with patch.object(module, "ORCAS", self.folder / "missing-solver"), \
                patch.object(module, "execute_case", side_effect=AssertionError("preview launched a case")), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            code = module.main([str(self.model), str(self.study), "--preview"])
        self.assertEqual(code, 0, error.getvalue())
        self.assertIn("1 baseline + 2 individual alternatives + 1 combination = 4 cases", output.getvalue())
        self.assertIn('case-003: "left"=2, "right"=2', output.getvalue())
        self.assertIn("not been validated or solved", output.getvalue())
        self.assertEqual(self.model.read_bytes(), original_model)
        self.assertEqual(self.study.read_bytes(), original_study)
        self.assertEqual({path.name for path in self.folder.iterdir()}, {self.model.name, self.study.name})

    def test_preview_rejects_result_outputs_and_enforces_case_limit(self):
        module = self.load_wave_module()
        self.report.write_bytes(b"prior report")
        exports = self.folder / "exports"
        for extra in (["-o", str(self.report)], ["--save-scenarios", str(exports)],
                      ["--max-cases", "3"]):
            output, error = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
                code = module.main([str(self.model), str(self.study), "--preview", *extra])
            self.assertNotEqual(code, 0)
            self.assertTrue(error.getvalue().strip())
            self.assertEqual(self.report.read_bytes(), b"prior report")
            self.assertFalse(exports.exists())

    def test_progress_is_flushed_before_each_case_and_after_each_result(self):
        module = self.load_wave_module()

        class LiveOutput(io.StringIO):
            def __init__(self):
                super().__init__()
                self.flushed = []

            def flush(self):
                self.flushed.append(self.getvalue())

        output, error = LiveOutput(), io.StringIO()
        visited = []

        def solve(case, args, workspace, deadline, baseline):
            visited.append(case["id"])
            self.assertIn("Plan: 1 baseline", output.flushed[-1])
            self.assertIn(f'[{len(visited)}/4] {case["id"]}:', output.flushed[-1])
            if len(visited) > 1:
                self.assertIn("optimal; utility 0; 0.010000 s", output.flushed[-2])
            return {"id": case["id"], "changes": case["changes"], "status": "optimal",
                    "objective": 0, "best_bound": 0, "elapsed_seconds": 0.01}, None

        with patch.object(module, "execute_case", side_effect=solve), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            code = module.main([str(self.model), str(self.study)])
        self.assertEqual(code, 0, error.getvalue())
        self.assertEqual(visited, ["baseline", "case-001", "case-002", "case-003"])
        self.assertIn("optimal; utility 0; 0.010000 s", output.flushed[-1])

    def test_explicitly_saved_scenarios_are_native_sonar_inputs(self):
        directory = self.folder / "selected scenarios"
        result = self.run_wave(extra=("--save-scenarios", directory))
        report = self.accepted(result)
        expected_files = {case["id"] + ".json" for case in report["cases"]}
        self.assertEqual({path.name for path in directory.iterdir()}, expected_files)
        for case in report["cases"]:
            path = directory / (case["id"] + ".json")
            scenario = json.loads(path.read_text(encoding="utf-8"))
            solution = scenario["solution"]
            self.assertEqual(solution["status"], case["status"])
            self.assertEqual(solution["objective"], case["objective"])
            self.assertIsInstance(solution["event_timeline"], dict)
            self.assertIsInstance(solution["resource_timeline"], dict)
            self.assertNotIn("note", solution)
        joint = next(case for case in report["cases"] if len(case["changes"]) == 2)
        # Exercise the real plot reader against a generated native scenario.
        plot = subprocess.run([
            sys.executable, "-c",
            "import sys; from pathlib import Path; import matplotlib; matplotlib.use('Agg'); "
            "import sonar; figure=sonar.plot_objective(Path(sys.argv[1])); "
            "figure.savefig(sys.argv[2])",
            str(directory / (joint["id"] + ".json")), str(self.folder / "objective.png"),
        ], cwd=ROOT, capture_output=True, text=True, timeout=20)
        self.assertEqual(plot.returncode, 0, plot.stdout + plot.stderr)
        self.assertGreater((self.folder / "objective.png").stat().st_size, 1000)

    def test_echo_model_is_supported_and_left_unchanged(self):
        echo_file = self.folder / "authored.echo"
        conversion = subprocess.run([str(ECHO), "--from-json", str(self.model), "-o", str(echo_file)],
                                    capture_output=True, text=True, timeout=10)
        self.assertEqual(conversion.returncode, 0, conversion.stderr)
        original_echo, original_json = echo_file.read_bytes(), self.model.read_bytes()
        report = self.accepted(self.run_wave(source=echo_file))
        self.assertEqual(self.by_changes(report)[(("left", 2), ("right", 2))]["objective"], 10)
        self.assertEqual(echo_file.read_bytes(), original_echo)
        self.assertEqual(self.model.read_bytes(), original_json)

    def test_invalid_transformation_and_infeasible_requirement_have_distinct_statuses(self):
        self.write(self.study, {"experiment": [
            {"name": "outside_bound", "resource_id": 1, "initial_levels": [6]},
            {"name": "required", "event_id": 1, "minimum_occurrences": [1]},
        ]})
        before = self.model.read_bytes()
        report = self.accepted(self.run_wave())
        cases = self.by_changes(report)
        self.assertEqual(cases[()]["status"], "optimal")
        self.assertEqual(cases[(("outside_bound", 6),)]["status"], "invalid_model")
        self.assertEqual(cases[(("required", 1),)]["status"], "infeasible")
        for changes in ((("outside_bound", 6),), (("required", 1),)):
            self.assertIsNone(cases[changes]["objective"])
        self.assertEqual(self.model.read_bytes(), before)

    def test_threshold_reports_nearest_tested_improvement_without_claiming_a_global_search(self):
        source = complementary_resources()
        source["initial_resource_levels"]["2"] = 2
        self.write(self.model, source)
        self.write(self.study, {"experiment": [
            {"name": "left", "resource_id": 1, "initial_levels": [0, 2, 3]},
        ], "target": 10})
        report = self.accepted(self.run_wave())
        threshold = report["thresholds"]["left"]
        self.assertEqual(threshold["scope"], "explicit_single_dimension_samples")
        first = threshold["increase"]["nearest_proven_improvement"]
        self.assertEqual(first["value"], 2)
        self.assertEqual(first["delta_interval"], {"lower": 10, "upper": 10})
        self.assertEqual(threshold["increase"]["unresolved_nearer_points"], [])
        self.assertIsNone(threshold["decrease"]["nearest_proven_improvement"])

    def test_invalid_studies_do_not_overwrite_existing_report(self):
        valid = complementary_study()
        duplicate = json.dumps(valid)[:-1] + ', "target": 9}'
        rounded_fraction = json.dumps(valid).replace('"target": 10', '"target": 1.0000000000000001')
        unknown = {**valid, "experimant": []}
        obsolete = {"dimensions": [
            {"name": "left", "kind": "resource_initial", "resource_id": 1, "values": [2]},
        ]}
        invalid_documents = [duplicate, rounded_fraction, json.dumps(unknown), json.dumps(obsolete)]
        for document in invalid_documents:
            with self.subTest(document=document):
                self.study.write_text(document, encoding="utf-8")
                self.report.write_bytes(b"existing report must survive\n")
                original_model, original_study = self.model.read_bytes(), self.study.read_bytes()
                report_bytes = self.report.read_bytes()
                self.rejected_without_clobber(self.run_wave(), original_model, original_study, report_bytes)

    def test_invalid_original_model_does_not_overwrite_report(self):
        valid = complementary_resources()
        unknown = {**valid, "event_maximum_occurences": {"1": 0}}
        rounded = json.dumps(valid).replace('"simulation_duration": 2',
                                           '"simulation_duration": 2.0000000000000001')
        duplicate = json.dumps(valid)[:-1] + ', "simulation_duration": 2}'
        for document in (json.dumps(unknown), rounded, duplicate):
            with self.subTest(document=document):
                self.model.write_text(document, encoding="utf-8")
                self.report.write_bytes(b"prior report\n")
                original_model, original_study = self.model.read_bytes(), self.study.read_bytes()
                self.rejected_without_clobber(self.run_wave(), original_model, original_study, b"prior report\n")

    def test_colliding_output_and_nonempty_scenario_directory_are_rejected(self):
        hardlink = self.folder / "model-alias.json"
        hardlink.hardlink_to(self.model)
        for destination in (self.model, self.study, hardlink):
            with self.subTest(destination=destination.name):
                before_model, before_study = self.model.read_bytes(), self.study.read_bytes()
                result = self.run_wave(output=destination)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.model.read_bytes(), before_model)
                self.assertEqual(self.study.read_bytes(), before_study)
        directory = self.folder / "occupied"
        directory.mkdir()
        sentinel = directory / "keep.txt"
        sentinel.write_bytes(b"keep this file")
        self.report.write_bytes(b"keep prior report")
        result = self.run_wave(extra=("--save-scenarios", directory))
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(sentinel.read_bytes(), b"keep this file")
        self.assertEqual(self.report.read_bytes(), b"keep prior report")
        new_directory = self.folder / "new scenarios"
        result = self.run_wave(extra=("--save-scenarios", new_directory),
                               output=new_directory / "baseline.json")
        self.assertNotEqual(result.returncode, 0, "report was allowed to overwrite a native scenario")

    def test_case_limit_and_unsupported_solver_options_fail_before_output(self):
        for backend, extra in (("cp_sat", ("--max-cases", "3")),
                               ("cbc", ("--threads", "1")),
                               ("highs", ("--seed", "7")),
                               ("cp_sat", ("--time-limit", "0"))):
            with self.subTest(backend=backend, extra=extra):
                self.report.write_bytes(b"previous report")
                before_model, before_study = self.model.read_bytes(), self.study.read_bytes()
                self.rejected_without_clobber(self.run_wave(backend, extra), before_model, before_study,
                                             b"previous report")

    def test_exhausted_total_budget_reports_not_run_without_inventing_scores(self):
        before_model, before_study = self.model.read_bytes(), self.study.read_bytes()
        report = self.accepted(self.run_wave(extra=("--budget", "1e-12")))
        self.assertEqual(len(report["cases"]), 4)
        for case in report["cases"]:
            self.assertEqual(case["status"], "not_run")
            self.assertIsNone(case["objective"])
            self.assertIsNone(case["best_bound"])
            interval = case["utility_interval"]
            self.assertTrue(interval is None or interval == {"lower": None, "upper": None})
        self.assertEqual(self.model.read_bytes(), before_model)
        self.assertEqual(self.study.read_bytes(), before_study)

    def test_missing_engine_has_clear_error_and_keeps_existing_report(self):
        module = self.load_wave_module()
        self.report.write_bytes(b"existing report")
        output, error = io.StringIO(), io.StringIO()
        with patch.object(module, "ORCAS", self.folder / "missing-orcas"), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            code = module.main([str(self.model), str(self.study), "-o", str(self.report)])
        self.assertNotEqual(code, 0)
        self.assertTrue(error.getvalue().strip())
        self.assertIn("make", error.getvalue())
        self.assertEqual(self.report.read_bytes(), b"existing report")

    def test_budget_expiring_between_validation_and_launch_is_not_run(self):
        module = self.load_wave_module()
        workspace = self.folder / "workspace"
        workspace.mkdir()
        exports = self.folder / "exports"
        exports.mkdir()
        args = module.parser().parse_args([str(self.model), str(self.study),
                                           "--save-scenarios", str(exports)])
        model = complementary_resources()
        model.pop("solution")
        case = {"id": "case-001", "changes": {"left": 2}, "model": model}
        valid = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        with patch.object(module, "run_process", side_effect=[valid, module.NOT_STARTED]) as runner:
            record, solution = module.execute_case(case, args, workspace,
                                                   module.time.monotonic() + 30, None)
        self.assertEqual(runner.call_count, 2)
        self.assertEqual(record["status"], "not_run")
        self.assertIsNone(record["objective"])
        self.assertIsNone(record["best_bound"])
        self.assertIsNone(solution)
        self.assertEqual(list(exports.iterdir()), [])
        self.assertNotIn("scenario_file", record)
        # A launched solve that times out has a different, inconclusive status.
        args.save_scenarios = None
        with patch.object(module, "run_process", side_effect=[valid, None]):
            record, solution = module.execute_case(case, args, workspace,
                                                   module.time.monotonic() + 30, None)
        self.assertEqual(record["status"], "unknown")
        self.assertIsNone(record["objective"])
        self.assertIsNone(solution)

    def test_baseline_candidate_is_embedded_without_old_result_metadata_or_hint_file(self):
        module = self.load_wave_module()
        workspace = self.folder / "workspace"
        workspace.mkdir()
        exports = self.folder / "exports"
        exports.mkdir()
        args = module.parser().parse_args([str(self.model), str(self.study),
                                           "--save-scenarios", str(exports)])
        model = complementary_resources()
        before = json.dumps(model, sort_keys=True)
        case = {"id": "case-001", "changes": {}, "model": model}
        baseline = {"status": "optimal", "objective": 999, "best_bound": 999,
                    "event_timeline": {"simulation_duration": 4,
                                       "starts": [[1], [404], [1], [], [1]]}}
        sent = []

        def run(command, deadline):
            document = json.loads((workspace / "case-001.json").read_text())
            sent.append((command, document))
            if command[0] == str(module.ECHO):
                return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")
            return None

        with patch.object(module, "run_process", side_effect=run):
            record, solution = module.execute_case(case, args, workspace,
                                                   module.time.monotonic() + 30, baseline)
        expected = {"event_timeline": {"simulation_duration": 2,
                                        "starts": [[1], [], []]}}
        self.assertEqual(sent[1][1]["solution"], expected)
        self.assertNotIn("--hint", sent[1][0])
        self.assertEqual({path.name for path in workspace.iterdir()}, {"case-001.json"})
        self.assertEqual(json.dumps(model, sort_keys=True), before)
        self.assertEqual(baseline["objective"], 999)
        self.assertEqual(record["status"], "unknown")
        self.assertIsNone(record["objective"])
        self.assertIsNone(solution)
        exported = json.loads((exports / "case-001.json").read_text())
        self.assertNotIn("solution", exported)

    def test_unchanged_embedded_candidate_never_counts_as_a_case_result(self):
        module = self.load_wave_module()
        workspace = self.folder / "workspace"
        workspace.mkdir()
        args = module.parser().parse_args([str(self.model), str(self.study)])
        case = {"id": "case-001", "changes": {}, "model": complementary_resources()}
        baseline = {"status": "optimal", "objective": 999,
                    "event_timeline": {"simulation_duration": 2, "starts": [[1], [], []]}}
        valid = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        failed = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"Status: unknown\n")
        for result, expected in ((None, "unknown"), (module.NOT_STARTED, "not_run"),
                                 (failed, "unknown"), (valid, "error")):
            with self.subTest(expected=expected), \
                    patch.object(module, "run_process", side_effect=[valid, result]):
                record, solution = module.execute_case(case, args, workspace,
                                                       module.time.monotonic() + 30, baseline)
            self.assertEqual(record["status"], expected)
            self.assertIsNone(record["objective"])
            self.assertIsNone(record["best_bound"])
            self.assertIsNone(solution)

    def test_case_without_baseline_solution_starts_without_a_solution(self):
        module = self.load_wave_module()
        workspace = self.folder / "workspace"
        workspace.mkdir()
        args = module.parser().parse_args([str(self.model), str(self.study)])
        case = {"id": "baseline", "changes": {}, "model": complementary_resources()}
        sent = []

        def run(command, deadline):
            sent.append(json.loads((workspace / "baseline.json").read_text()))
            if command[0] == str(module.ECHO):
                return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")
            return None

        with patch.object(module, "run_process", side_effect=run):
            record, solution = module.execute_case(case, args, workspace,
                                                   module.time.monotonic() + 30, None)
        self.assertTrue(all("solution" not in document for document in sent))
        self.assertEqual(record["status"], "unknown")
        self.assertIsNone(solution)

    def test_native_solution_preserves_fractional_bounds(self):
        module = self.load_wave_module()
        path = self.folder / "native.json"
        for objective, bound in ((10, 10.000000000000002), (10, 10.5),
                                 (10, 10.999999999999998), (-11, -10.000000000000002)):
            with self.subTest(objective=objective, bound=bound):
                self.write(path, {"solution": {
                    "status": "feasible", "objective": objective, "best_bound": bound,
                    "event_timeline": {"starts": []}}})
                result = module.read_solution(path)
                self.assertEqual(result["objective"], objective)
                self.assertEqual(result["best_bound"], bound)
                self.assertNotEqual(result["best_bound"], objective)

    def test_native_solution_rejects_even_adjacent_contradictory_bounds(self):
        module = self.load_wave_module()
        path = self.folder / "native.json"
        for status in ("feasible", "optimal"):
            for bound in (9.999999999999998, 9, True, float("nan"), float("inf")):
                with self.subTest(status=status, bound=bound):
                    self.write(path, {"solution": {
                        "status": status, "objective": 10, "best_bound": bound,
                        "event_timeline": {"starts": []}}})
                    with self.assertRaisesRegex(ValueError, "invalid objective bound"):
                        module.read_solution(path)

    def test_malformed_native_output_raises_value_error_instead_of_attribute_error(self):
        module = self.load_wave_module()
        path = self.folder / "native.json"
        malformed = [[], None, "not an object"]
        for timeline in (None, [], {"starts": "not an array"}):
            malformed.append({"solution": {"status": "optimal", "objective": 0,
                                           "event_timeline": timeline}})
        malformed.append({"solution": {"status": "optimal", "objective": True,
                                        "event_timeline": {"starts": []}}})
        for value in malformed:
            with self.subTest(value=value):
                self.write(path, value)
                with self.assertRaises(ValueError):
                    module.read_solution(path)


if __name__ == "__main__":
    unittest.main()
