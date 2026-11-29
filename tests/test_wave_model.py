"""WAVE transformation tests; native model validity is tested by the CLI suite."""

from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import wave_model as wave


def model():
    return {
        "simulation_duration": 6,
        "resource_dictionary": {"resources": [
            {"id": 1, "name": "fuel", "min": 0, "max": 10},
            {"id": 2, "name": "other", "min": -2, "max": 8}]},
        "event_dictionary": {"events": [
            {"id": 1, "name": "use", "duration": 2, "utility": 10, "resource_use": {"1": [-1, 0, 0]}},
            {"id": 2, "name": "instant", "duration": 0, "utility": 3}]},
        "initial_resource_levels": {"1": 2, "2": 0},
        "final_resource_min_levels": {"1": 0},
        "final_resource_max_levels": {"1": 8},
        "final_resource_levels": {"1": 4},
        "event_minimum_occurrences": {"{2, 1,1}": 2},
        "event_maximum_occurrences": {"1": 2},
        "event_time_restrictions": {"1": {"forbidden_run_intervals": [[1, 3], [4, 6]]}},
        "event_order_precedences": {"2": {"precedences": [{"antecedent": 1}]}},
        "event_start_locks": {"1": [4]},
    }


def experiment(name, field, values=None, **selectors):
    result = {"name": name, **selectors}
    if values is not None:
        result[field] = values
    return result


class WaveModelTests(unittest.TestCase):
    def setUp(self):
        self.base = model()

    def cases(self, *dimensions, interactions=None, base=None, **kwargs):
        source = self.base if base is None else base
        study = {"experiment": list(dimensions), "combine": interactions or []}
        return wave.generate_cases(source, wave.prepare_study(source, study), **kwargs)

    def test_strict_load_preserves_decimal_information(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.json"
            path.write_text('{"a":1.0,"b":10e-1,"c":1.0000000000000001,"d":1e-9999}', encoding="utf-8")
            loaded = wave.load_json(path)
        self.assertIs(type(loaded["a"]), int)
        self.assertEqual(loaded["b"], 1)
        self.assertEqual(loaded["c"], Decimal("1.0000000000000001"))
        self.assertEqual(loaded["d"], Decimal("1e-9999"))

    def test_strict_load_rejects_duplicates_nonfinite_and_bad_unicode(self):
        invalid = [b'{"a":1,"a":2}', b'{"a":1,"\\u0061":2}', b'{"a":{"x":1,"x":2}}',
                   b'NaN', b'Infinity', b'-Infinity', b'"\\uD800"', b'"\\uDC00"',
                   b'"\xc0\x80"', b'"\xed\xa0\x80"', b'"\xf4\x90\x80\x80"', b'{"a":']
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.json"
            for text in invalid:
                with self.subTest(text=text):
                    path.write_bytes(text)
                    with self.assertRaises(ValueError):
                        wave.load_json(path)
            path.write_bytes(b'"\\uD83D\\uDE00"')
            self.assertEqual(wave.load_json(path), "😀")

    def test_solution_is_discarded_before_integrality_validation(self):
        self.base["solution"] = {"objective": Decimal("1.25"), "solve_time": Decimal("1e-9999")}
        snapshot = deepcopy(self.base)
        normalized = wave.normalize_model(self.base)
        self.assertNotIn("solution", normalized)
        self.assertEqual(self.base, snapshot)
        self.base["simulation_duration"] = Decimal("6.0000000000000001")
        with self.assertRaises(ValueError):
            wave.normalize_model(self.base)

    def test_normalize_rejects_nonobject_solution_and_out_of_range_model_numbers(self):
        for solution in [None, [], "metadata"]:
            with self.subTest(solution=solution), self.assertRaises(ValueError):
                wave.normalize_model({**self.base, "solution": solution})
        with self.assertRaises(ValueError):
            wave.normalize_model({**self.base, "simulation_duration": Decimal("1e99999999")})
        with self.assertRaises(ValueError):
            wave.normalize_model([])

    def test_order_case_ids_and_isolation(self):
        snapshot = deepcopy(self.base)
        cases = self.cases(experiment("fuel", "initial_levels", [2, 3, 4], resource_id=1),
                           experiment("other", "initial_levels", [1, 2], resource_id=2),
                           interactions=[["other", "fuel"]])
        self.assertEqual([case["id"] for case in cases], ["baseline"] + [f"case-{n:03d}" for n in range(1, 9)])
        self.assertEqual(cases[1]["changes"], {"fuel": 3})
        self.assertEqual(cases[5]["changes"], {"fuel": 3, "other": 1})
        cases[1]["model"]["initial_resource_levels"]["1"] = 99
        self.assertEqual(cases[2]["model"]["initial_resource_levels"]["1"], 4)
        self.assertEqual(self.base, snapshot)

    def test_only_requested_pairs_are_generated_never_triples(self):
        cases = self.cases(experiment("a", "initial_levels", [3], resource_id=1),
                           experiment("b", "initial_levels", [1], resource_id=2),
                           experiment("c", "simulation_durations", [7]), interactions=[["a", "b"]])
        self.assertEqual(len(cases), 5)
        self.assertEqual([len(case["changes"]) for case in cases], [0, 1, 1, 1, 2])

    def test_case_limit_checked_before_materialization(self):
        study = wave.prepare_study(self.base, {"experiment": [experiment("a", "simulation_durations", [5, 7, 8])]})
        with patch.object(wave, "_index", side_effect=AssertionError("case materialized")):
            with self.assertRaisesRegex(ValueError, "4 cases"):
                wave.generate_cases(self.base, study, max_cases=3)
        self.assertEqual(len(wave.generate_cases(self.base, study, max_cases=4)), 4)
        with self.assertRaises(ValueError):
            wave.generate_cases(self.base, study, max_cases=True)

    def test_explicit_alternatives_required_and_baseline_only_values(self):
        for entry in [{"resource_id": 1}, {"event_id": 1}, {},
                      experiment("fuel", "initial_levels", resource_id=1),
                      experiment("unset", "final_levels", resource_id=2)]:
            with self.subTest(entry=entry), self.assertRaisesRegex(ValueError, "exactly one alternatives field"):
                self.cases(entry)
        self.assertEqual(len(self.cases(experiment("none", "simulation_durations", []))), 1)
        self.assertEqual(len(self.cases(experiment("same", "simulation_durations", [6]))), 1)
        for alternatives in [None, 3, True, "2, 3", {"start": 1, "end": 3}]:
            with self.subTest(alternatives=alternatives), self.assertRaisesRegex(ValueError, "expected an array"):
                self.cases({"resource_id": 1, "initial_levels": alternatives})

    def test_numeric_boundaries_no_fraction_or_boolean_coercion(self):
        self.base["initial_resource_levels"]["1"] = wave.INT_MAX
        study = wave.prepare_study(self.base, {"experiment": [
            experiment("boundary", "initial_levels", [wave.INT_MIN, wave.INT_MAX - 1, wave.INT_MAX], resource_id=1)]})
        self.assertEqual(study["dimensions"][0]["values"], [wave.INT_MIN, wave.INT_MAX - 1, wave.INT_MAX])
        self.assertEqual(len(wave.generate_cases(self.base, study)), 3)
        for value in [True, Decimal("1.0000000000000001"), Decimal("1e-9999"), wave.INT_MAX + 1, 1.0]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.cases(experiment("bad", "initial_levels", [value], resource_id=1))

    def test_set_selectors_find_alias_baseline_and_replace_it(self):
        study = wave.prepare_study(self.base, {"experiment": [
            experiment("set", "minimum_occurrences", [3], event_ids=[2, 1])]})
        self.assertEqual(study["dimensions"][0]["event_ids"], [1, 2])
        self.assertEqual(study["dimensions"][0]["baseline_value"], 2)
        case = wave.generate_cases(self.base, study)[1]["model"]
        self.assertEqual(case["event_minimum_occurrences"], {"{1,2}": 3})
        self.base["event_minimum_occurrences"]["{1,2}"] = 1
        with self.assertRaises(ValueError):
            wave.normalize_model(self.base)

    def test_null_removes_only_selected_constraint(self):
        dims = [experiment("minimum", "final_minimum_levels", [None], resource_id=1),
                experiment("maximum", "final_maximum_levels", [None], resource_id=1),
                experiment("exact", "final_levels", [None], resource_id=1),
                experiment("count", "maximum_occurrences", [None], event_id=1)]
        cases = self.cases(*dims)
        for case, field in zip(cases[1:], ["final_resource_min_levels", "final_resource_max_levels",
                                        "final_resource_levels", "event_maximum_occurrences"]):
            self.assertNotIn("1", case["model"][field])
            self.assertEqual(case["model"]["initial_resource_levels"], self.base["initial_resource_levels"])
        with self.assertRaises(ValueError):
            self.cases(experiment("min", "minimum_occurrences", [None], event_id=1))

    def test_delta_changes_one_offset_including_end_boundary(self):
        cases = self.cases(experiment("end", "resource_deltas", [5], event_id=1, resource_id=1, offset=2))
        event = cases[1]["model"]["event_dictionary"]["events"][0]
        self.assertEqual(event["resource_use"], {"1": [-1, 0, 5]})
        with self.assertRaisesRegex(ValueError, "existing resource profile"):
            self.cases(experiment("new", "resource_deltas", [-2], event_id=1, resource_id=2, offset=0))
        added = self.cases(experiment("new", "resource_use_profiles", [[-2, 0, 0]], event_id=1, resource_id=2))[1]
        self.assertEqual(added["model"]["event_dictionary"]["events"][0]["resource_use"]["2"], [-2, 0, 0])
        with self.assertRaises(ValueError):
            self.cases(experiment("past-end", "resource_deltas", [1], event_id=1, resource_id=1, offset=3))

    def test_profile_and_duration_are_explicit_replacements(self):
        profile = self.cases(experiment("profile", "resource_use_profiles", [[-2, 1, 0]], event_id=1, resource_id=1))[1]
        self.assertEqual(profile["model"]["event_dictionary"]["events"][0]["resource_use"]["1"], [-2, 1, 0])
        removed = self.cases(experiment("remove", "resource_use_profiles", [None], event_id=1, resource_id=1))[1]
        self.assertEqual(removed["model"]["event_dictionary"]["events"][0]["resource_use"], {})
        changed = self.cases(experiment("duration", "event_alternatives", [{"duration": 0, "resource_use": {"2": [1]}}], event_id=1))[1]
        event = changed["model"]["event_dictionary"]["events"][0]
        self.assertEqual(event["duration"], 0)
        self.assertEqual(event["resource_use"], {"2": [1]})
        self.assertEqual(event["utility"], 10)
        cleared = self.cases(experiment("duration", "event_alternatives", [{"duration": 3, "resource_use": {}}], event_id=1))[1]
        self.assertEqual(cleared["model"]["event_dictionary"]["events"][0]["resource_use"], {})
        with self.assertRaises(ValueError):
            self.cases(experiment("duration", "event_alternatives", [{"duration": 3}], event_id=1))

    def test_absent_profile_baseline_never_materializes_duration_sized_zeros(self):
        self.base["event_dictionary"]["events"][1]["duration"] = wave.INT_MAX - 1
        study = wave.prepare_study(self.base, {"experiment": [
            experiment("add", "resource_use_profiles", [[0]], event_id=2, resource_id=1)]})
        self.assertIsNone(study["dimensions"][0]["baseline_value"])
        cases = wave.generate_cases(self.base, study)
        self.assertEqual(cases[1]["model"]["event_dictionary"]["events"][1]["resource_use"], {"1": [0]})
        self.assertEqual(len(self.cases(experiment("absent", "resource_use_profiles", [None], event_id=2, resource_id=1))), 1)
        with self.assertRaisesRegex(ValueError, "existing resource profile"):
            self.cases(experiment("absent", "resource_deltas", [1], event_id=2, resource_id=1, offset=0))

    def test_structural_empty_lists_clear_constraints(self):
        kinds = [("forbidden_intervals", "event_time_restrictions", "forbidden_run_intervals", 1),
                 ("dependencies", "event_order_precedences", "precedences", 2),
                 ("locked_starts", "event_start_locks", None, 1)]
        for kind, field, child, event_id in kinds:
            with self.subTest(kind=kind):
                cases = self.cases(experiment("clear", kind, [[]], event_id=event_id))
                value = cases[1]["model"][field][str(event_id)]
                self.assertEqual(value[child] if child else value, [])
        with self.assertRaises(ValueError):
            self.cases(experiment("implicit", "resource_use_profiles", event_id=1, resource_id=1))

    def test_dependencies_keep_completion_and_start_relative_semantics(self):
        values = [[{"antecedent": 1, "one_time_gate": False}],
                  [{"antecedent": 1, "delay": 0, "one_time_gate": True}]]
        cases = self.cases(experiment("dependency", "dependencies", values, event_id=2))
        self.assertEqual(len(cases), 2)  # Explicit false matches the baseline default.
        rule = cases[1]["model"]["event_order_precedences"]["2"]["precedences"][0]
        self.assertEqual(rule, {"antecedent": 1, "delay": 0, "one_time_gate": True})
        with self.assertRaises(ValueError):
            self.cases(experiment("unknown", "dependencies", [[{"antecedent": 99}]], event_id=2))

    def test_selected_parent_child_and_equal_write_collisions_rejected(self):
        duration = experiment("duration", "event_alternatives", [{"duration": 1, "resource_use": {}}], event_id=1)
        profile = experiment("profile", "resource_use_profiles", [[0, 0, 0]], event_id=1, resource_id=1)
        delta = experiment("delta", "resource_deltas", [1], event_id=1, resource_id=1, offset=0)
        for pair in [(duration, profile), (duration, delta), (profile, delta),
                     (experiment("a", "simulation_durations", [5]), experiment("b", "simulation_durations", [7]))]:
            with self.subTest(pair=pair), self.assertRaisesRegex(ValueError, "overlapping writes"):
                self.cases(*pair, interactions=[[pair[0]["name"], pair[1]["name"]]])
            self.assertEqual(len(self.cases(*pair)), 3)  # Independent single experiments remain useful.

    def test_disjoint_offsets_on_same_profile_combine(self):
        cases = self.cases(experiment("start", "resource_deltas", [-2], event_id=1, resource_id=1, offset=0),
                           experiment("end", "resource_deltas", [2], event_id=1, resource_id=1, offset=2),
                           interactions=[["start", "end"]])
        self.assertEqual(cases[-1]["model"]["event_dictionary"]["events"][0]["resource_use"]["1"], [-2, 0, 2])

    def test_short_horizon_clips_windows_after_all_changes_but_retains_locks_and_finals(self):
        horizon = experiment("short", "simulation_durations", [3])
        windows = experiment("windows", "forbidden_intervals", [[[2, 6], [5, 6]]], event_id=1)
        for dims in [(horizon, windows), (windows, horizon)]:
            cases = self.cases(*dims, interactions=[["short", "windows"]])
            changed = cases[-1]["model"]
            self.assertEqual(changed["event_time_restrictions"]["1"]["forbidden_run_intervals"], [[2, 3]])
            self.assertEqual(changed["event_start_locks"], self.base["event_start_locks"])
            self.assertEqual(changed["final_resource_levels"], self.base["final_resource_levels"])

    def test_transformed_native_invalid_models_are_not_configuration_errors(self):
        increased_min = self.cases(experiment("min", "minimum_levels", [11], resource_id=1))[1]
        self.assertEqual(increased_min["model"]["resource_dictionary"]["resources"][0]["min"], 11)
        bad_profile = self.cases(experiment("bad-length", "resource_use_profiles", [[1]], event_id=1, resource_id=1))[1]
        self.assertEqual(bad_profile["model"]["event_dictionary"]["events"][0]["resource_use"]["1"], [1])
        locked = self.cases(experiment("past-end", "locked_starts", [[99]], event_id=1))[1]
        self.assertEqual(locked["model"]["event_start_locks"]["1"], [99])
        malformed = experiment("window", "forbidden_intervals", [[[-1, 2], [4, 1]]], event_id=1)
        cases = self.cases(malformed, experiment("short", "simulation_durations", [3]), interactions=[["window", "short"]])
        self.assertEqual(cases[-1]["model"]["event_time_restrictions"]["1"]["forbidden_run_intervals"], [[-1, 2], [4, 1]])

    def test_horizon_clipping_preserves_invalid_authored_windows_for_rejection(self):
        self.base["event_time_restrictions"]["1"]["forbidden_run_intervals"] = [[1, 1], [3, 3], [4, 4], [3, 5]]
        case = self.cases(experiment("short", "simulation_durations", [3]))[1]
        self.assertEqual(case["model"]["event_time_restrictions"]["1"]["forbidden_run_intervals"],
                         [[1, 1], [3, 3], [4, 4]])

    def test_horizon_clipping_drops_only_generated_empty_windows(self):
        self.base["event_time_restrictions"]["1"]["forbidden_run_intervals"] = [[2, 6], [3, 5], [4, 6]]
        case = self.cases(experiment("short", "simulation_durations", [3]))[1]
        self.assertEqual(case["model"]["event_time_restrictions"]["1"]["forbidden_run_intervals"], [[2, 3]])

    def test_point_windows_clip_to_boundary_after_the_new_final_tick(self):
        for horizon in (4, 5):
            with self.subTest(horizon=horizon):
                source = model()
                source["simulation_duration"] = horizon
                source["event_time_restrictions"]["2"] = {"forbidden_run_intervals": [[2, 5]]}
                cases = self.cases(experiment("short", "simulation_durations", [3, 2, 1]), base=source)
                self.assertEqual([case["model"]["event_time_restrictions"]["2"]
                                  ["forbidden_run_intervals"] for case in cases],
                                 [[[2, 5]], [[2, 4]], [[2, 3]], []])

    def test_duration_only_change_clips_inherited_point_window_but_not_authored_alternative(self):
        source = model()
        source["event_time_restrictions"]["2"] = {"forbidden_run_intervals": [[6, 7]]}
        duration = experiment("duration", "event_alternatives",
                              [{"duration": 1, "resource_use": {}}], event_id=2)
        changed = self.cases(duration, base=source)[1]["model"]
        self.assertEqual(changed["event_time_restrictions"]["2"]["forbidden_run_intervals"], [])
        window = experiment("window", "forbidden_intervals", [[[6, 7]]], event_id=2)
        for dimensions in ((duration, window), (window, duration)):
            cases = self.cases(*dimensions, interactions=[["duration", "window"]])
            self.assertEqual(cases[-1]["model"]["event_time_restrictions"]["2"]
                             ["forbidden_run_intervals"], [[6, 7]])

    def test_strict_study_schema_selectors_names_and_duplicate_values(self):
        valid = experiment("good", "initial_levels", [3], resource_id=1)
        invalid = [dict(valid, typo=1), dict(valid, resource_id=99), dict(valid, resource_id=True),
                   experiment("unsupported", "event_utility", [1], event_id=1),
                   experiment("", "simulation_durations", [5]), experiment("dup", "simulation_durations", [5, Decimal("5.0")]),
                   experiment("set", "maximum_occurrences", [1], event_id=1, event_ids=[1, 2]),
                   experiment("set", "maximum_occurrences", [1], event_ids=[]),
                   experiment("set", "maximum_occurrences", [1], event_ids=[1, 1]),
                   experiment("locks", "locked_starts", [[1, 1]], event_id=1)]
        for entry in invalid:
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                self.cases(entry)
        with self.assertRaises(ValueError):
            wave.prepare_study(self.base, {"experiment": [valid], "extra": 0})
        with self.assertRaises(ValueError):
            self.cases(valid, valid)
        with self.assertRaises(ValueError):
            self.cases(valid, interactions=[["good", "unknown"]])
        with self.assertRaises(ValueError):
            self.cases(valid, interactions=[["good", "good"]])

    def test_target_safe_range_and_reversed_pair_duplicates(self):
        empty = {"experiment": [], "target": wave.SAFE_INTEGER, "utility_floor": -wave.SAFE_INTEGER}
        self.assertEqual(wave.prepare_study(self.base, empty)["target"], wave.SAFE_INTEGER)
        self.assertEqual(wave.prepare_study(self.base, empty)["utility_floor"], -wave.SAFE_INTEGER)
        for target in [True, wave.SAFE_INTEGER + 1, Decimal("0.000000000000001")]:
            with self.subTest(target=target), self.assertRaises(ValueError):
                wave.prepare_study(self.base, {"experiment": [], "target": target})
            with self.subTest(utility_floor=target), self.assertRaises(ValueError):
                wave.prepare_study(self.base, {"experiment": [], "utility_floor": target})
        with self.assertRaisesRegex(ValueError, "duplicate combination"):
            self.cases(experiment("a", "simulation_durations", [5]), experiment("b", "initial_levels", [3], resource_id=1),
                       interactions=[["a", "b"], ["b", "a"]])

    def test_names_are_optional_and_generated_labels_avoid_all_explicit_names(self):
        label = "Resource 1: initial levels"
        source = {"experiment": [
            {"resource_id": 1, "initial_levels": [3]},
            {"resource_id": 1, "initial_levels": [4]},
            {"name": label, "resource_id": 2, "initial_levels": [5]},
            {"name": label + " (2)", "simulation_durations": [5]},
            {"event_id": 1, "resource_id": 1, "resource_use_profiles": [[-2, 0, 0]]},
            {"simulation_durations": [7]},
        ]}
        prepared = wave.prepare_study(self.base, source)
        names = [entry["name"] for entry in prepared["dimensions"]]
        self.assertEqual(names[:4], [label + " (3)", label + " (4)", label, label + " (2)"])
        self.assertEqual(names[4], "Event 1, Resource 1: resource use profiles")
        self.assertEqual(names[5], "Simulation durations")
        cases = wave.generate_cases(self.base, prepared)
        self.assertEqual([next(iter(case["changes"])) for case in cases[1:]], names)
        self.assertEqual(wave.prepare_study(self.base, source), prepared)
        self.assertEqual(wave.public_study(prepared), source)

    def test_combine_requires_explicit_names_and_two_different_experiments(self):
        unnamed = {"resource_id": 1, "initial_levels": [3]}
        named = {"name": "time", "simulation_durations": [5]}
        label = wave.prepare_study(self.base, {"experiment": [unnamed]})["dimensions"][0]["name"]
        for pair in [[label, "time"], ["time"], ["time", "time"], ["time", "time", "time"],
                     "time", [None, "time"]]:
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                wave.prepare_study(self.base, {"experiment": [unnamed, named], "combine": [pair]})
        for combine in [None, {}, "time"]:
            with self.subTest(combine=combine), self.assertRaises(ValueError):
                wave.prepare_study(self.base, {"experiment": [named], "combine": combine})

    def test_old_schema_unknown_fields_and_multiple_alternative_fields_rejected(self):
        for study in [
            {"dimensions": []},
            {"experiment": [], "interactions": []},
            {"experiment": [{"name": "old", "kind": "resource_initial", "resource_id": 1, "values": [3]}]},
            {"experiment": [{"resource_id": 1, "initial_levels": [3], "maximum_levels": [9]}]},
            {"experiment": [{"event_id": 1, "resource_id": 1, "resource_use_profiles": [[0, 0, 0]],
                             "event_alternatives": []}]},
            {"experiment": [{"resource_id": 1, "initial_levels": [3], "values": [4]}]},
            {"experiment": [{"resource_id": 1, "simulation_durations": [5]}]},
            {"experiment": [{"event_id": 1, "event_alternatives": [{"duration": 1, "resource_use": {}, "utility": 20}]}]},
        ]:
            with self.subTest(study=study), self.assertRaises(ValueError):
                wave.prepare_study(self.base, study)

    def test_event_alternatives_keep_complete_profiles_together(self):
        alternatives = [
            {"duration": 2, "resource_use": {"1": [-2, 0, 0], "2": [-6, 0, 0]}},
            {"duration": 2, "resource_use": {"1": [-4, 0, 0], "2": [-3, 0, 0]}},
        ]
        snapshot = deepcopy(self.base)
        cases = self.cases({"event_id": 1, "event_alternatives": alternatives})
        self.assertEqual(len(cases), 3)
        for case, alternative in zip(cases[1:], alternatives):
            event = case["model"]["event_dictionary"]["events"][0]
            self.assertEqual(event["duration"], alternative["duration"])
            self.assertEqual(event["resource_use"], alternative["resource_use"])
            self.assertEqual(event["utility"], 10)
            self.assertEqual(event["id"], 1)
            self.assertEqual(case["model"]["event_start_locks"], self.base["event_start_locks"])
        cases[1]["model"]["event_dictionary"]["events"][0]["resource_use"]["2"][0] = -99
        self.assertEqual(cases[2]["model"]["event_dictionary"]["events"][0]["resource_use"]["2"][0], -3)
        self.assertEqual(self.base, snapshot)
        self.assertEqual(alternatives[0]["resource_use"]["2"][0], -6)

    def test_event_alternatives_combine_with_levels_as_indivisible_packages(self):
        alternatives = [
            {"duration": 2, "resource_use": {"1": [-2, 0, 0], "2": [-6, 0, 0]}},
            {"duration": 1, "resource_use": {"1": [-4, 0], "2": [-3, 0]}},
        ]
        cases = self.cases({"name": "stock", "resource_id": 1, "initial_levels": [3, 4]},
                           {"name": "design", "event_id": 1, "event_alternatives": alternatives},
                           interactions=[["stock", "design"]])
        self.assertEqual(len(cases), 9)
        self.assertEqual([len(case["changes"]) for case in cases], [0, 1, 1, 1, 1, 2, 2, 2, 2])
        for case, (level, alternative) in zip(cases[5:], [(level, alt) for level in [3, 4] for alt in alternatives]):
            self.assertEqual(case["changes"], {"stock": level, "design": alternative})
            self.assertEqual(case["model"]["initial_resource_levels"]["1"], level)
            event = case["model"]["event_dictionary"]["events"][0]
            self.assertEqual(event["duration"], alternative["duration"])
            self.assertEqual(event["resource_use"], alternative["resource_use"])

    def test_public_study_roundtrip_uses_new_schema_and_independent_copies(self):
        source = {"experiment": [
            {"resource_id": 1, "initial_levels": [Decimal("3.0")]},
            {"name": "count", "event_ids": [2, 1], "minimum_occurrences": [3]},
            {"event_id": 1, "locked_starts": [[5, 1]]},
            {"name": "dependency", "event_id": 2, "dependencies": [[{"antecedent": 1, "delay": 0}]]},
        ], "combine": [["dependency", "count"]], "target": Decimal("10.0"), "utility_floor": -1}
        prepared = wave.prepare_study(self.base, source)
        public = wave.public_study(prepared)
        self.assertEqual(public["experiment"][0], {"resource_id": 1, "initial_levels": [3]})
        self.assertEqual(public["experiment"][1]["event_ids"], [1, 2])
        self.assertEqual(public["experiment"][2]["locked_starts"], [[1, 5]])
        self.assertEqual(public["combine"], [["count", "dependency"]])
        self.assertEqual(wave.prepare_study(self.base, public), prepared)
        self.assertEqual(wave.generate_cases(self.base, wave.prepare_study(self.base, public)),
                         wave.generate_cases(self.base, prepared))
        public["experiment"][0]["initial_levels"][0] = 99
        public["combine"][0].reverse()
        self.assertEqual(prepared["dimensions"][0]["values"], [3])
        self.assertEqual(prepared["interactions"], [["count", "dependency"]])


if __name__ == "__main__":
    unittest.main()
