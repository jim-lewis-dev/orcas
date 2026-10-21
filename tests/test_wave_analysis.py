"""Deterministic WAVE evidence tests, independent of native solver timing."""

from copy import deepcopy
import json
import unittest

from wave_analysis import analyze


def dimension(name="r", baseline=3, values=(1, 2, 4), kind="resource_initial"):
    return {"name": name, "kind": kind, "baseline_value": baseline, "values": list(values)}


def record(identifier="baseline", objective=10, changes=None, status="optimal", bound=None):
    return {"id": identifier, "changes": changes or {}, "status": status,
            "objective": objective, "best_bound": bound, "elapsed_seconds": 0.01}


def interval(lower=None, upper=None):
    return {"lower": lower, "upper": upper}


class WaveAnalysisTests(unittest.TestCase):
    def analyze(self, records, dimensions=None, pairs=(), **kwargs):
        return analyze(records, dimensions or [dimension()], pairs, **kwargs)

    def test_integral_bounds_and_signed_deltas(self):
        cases = self.analyze([
            record(bound=100),  # Proven optimum overrides a drifting native bound.
            record("gain", 13, {"r": 4}, "feasible", 15.9),
            record("open", 8, {"r": 2}, "feasible"),
            record("unknown", None, {"r": 1}, "unknown", 9.9),
        ], target=16)["cases"]
        self.assertEqual(cases[0]["utility_interval"], interval(10, 10))
        self.assertEqual(cases[0]["delta_interval"], interval(0, 0))
        self.assertEqual(cases[1]["utility_interval"], interval(13, 15))
        self.assertEqual(cases[1]["delta_interval"], interval(3, 5))
        self.assertEqual(cases[1]["delta_status"], "positive")
        self.assertEqual(cases[1]["target_status"], "excluded")
        self.assertEqual(cases[2]["delta_interval"], interval(-2, None))
        self.assertEqual(cases[2]["delta_status"], "undetermined")
        self.assertEqual(cases[3]["delta_interval"], interval(None, -1))
        self.assertEqual(cases[3]["target_status"], "excluded")

    def test_negative_utility_floors_upper_bound_correctly(self):
        case = self.analyze([record(objective=-5),
                            record("negative", -10, {"r": 2}, "feasible", -6.2)],
                           target=-6)["cases"][1]
        self.assertEqual(case["utility_interval"], interval(-10, -7))
        self.assertEqual(case["delta_interval"], interval(-5, -2))
        self.assertEqual(case["delta_status"], "negative")
        self.assertEqual(case["target_status"], "excluded")

    def test_missing_nonfinite_and_contradictory_bounds_do_not_prove_exclusion(self):
        for bound in (None, float("nan"), float("inf"), -float("inf"), 9, True):
            with self.subTest(bound=bound):
                case = self.analyze([record(), record("case", 10, {"r": 2}, "feasible", bound)],
                                    target=11)["cases"][1]
                self.assertEqual(case["utility_interval"], interval(10, None))
                self.assertEqual(case["target_status"], "undetermined")

    def test_failure_statuses_are_not_zero_utility(self):
        records = [record()] + [record(status, None, {"r": 2}, status, 999)
                                for status in ("infeasible", "error", "invalid_model", "not_run", "unbounded")]
        cases = self.analyze(records, target=0)["cases"]
        for case in cases[1:]:
            with self.subTest(status=case["status"]):
                self.assertIsNone(case["utility_interval"])
                self.assertIsNone(case["delta_interval"])
                self.assertEqual(case["delta_status"], "not_comparable")
                expected = "excluded" if case["status"] == "infeasible" else case["status"]
                self.assertEqual(case["target_status"], expected)
                self.assertEqual(case["preservation_status"], expected)

    def test_baseline_incumbent_is_preservation_floor_not_proven_optimum(self):
        report = self.analyze([record(status="feasible", bound=20.5),
                              record("case", 15, {"r": 4})], target=18)
        self.assertEqual(report["target"], {
            "value": 18, "baseline_floor": 10, "baseline_basis": "incumbent_floor",
            "preservation_floor": 10, "preservation_basis": "incumbent_floor"})
        baseline, case = report["cases"]
        self.assertEqual(baseline["delta_interval"], interval(0, 0))
        self.assertEqual(case["delta_interval"], interval(-5, 5))
        self.assertEqual(case["delta_status"], "undetermined")
        self.assertEqual(case["preservation_status"], "attained")
        self.assertEqual(case["target_status"], "excluded")
        self.assertIsNone(report["thresholds"]["r"]["increase"]["nearest_proven_improvement"])

    def test_target_and_optional_reduction_floor_are_independent(self):
        records = [record(), record("reduction", 10, {"r": 2}), record("loss", 7, {"r": 1})]
        report = self.analyze(records, target=25)
        self.assertEqual(report["cases"][1]["target_status"], "excluded")
        self.assertEqual(report["cases"][1]["preservation_status"], "attained")
        self.assertEqual([case["case_id"] for case in report["reductions"]["candidates"]], ["reduction"])
        chosen = self.analyze(records, target=25, utility_floor=7)
        self.assertEqual(chosen["target"]["baseline_floor"], 10)
        self.assertEqual(chosen["target"]["preservation_floor"], 7)
        self.assertEqual(chosen["target"]["preservation_basis"], "explicit_floor")
        self.assertEqual(chosen["reductions"]["preservation_basis"], "explicit_floor")
        self.assertEqual([case["case_id"] for case in chosen["reductions"]["candidates"]], ["reduction", "loss"])

    def test_unresolved_baseline_has_no_automatic_preservation_floor(self):
        records = [record(objective=None, status="unknown", bound=30), record("case", 5, {"r": 2})]
        report = self.analyze(records)
        self.assertIsNone(report["target"]["baseline_floor"])
        self.assertEqual(report["target"]["baseline_basis"], "unavailable")
        self.assertIsNone(report["cases"][1]["preservation_status"])
        self.assertEqual(report["reductions"]["candidates"], [])
        self.assertEqual(report["reductions"]["unresolved_case_ids"], ["case"])
        explicit = self.analyze(records, utility_floor=5)
        self.assertEqual(explicit["cases"][1]["preservation_status"], "attained")
        self.assertEqual(explicit["reductions"]["nondominated_case_ids"], ["case"])

    def test_exact_complementarity_and_large_integer_cancellation(self):
        dimensions = [dimension("r"), dimension("s")]
        for score, extra, expected in ((0, 10, 10), (2**53 - 20, 2, 0)):
            with self.subTest(score=score):
                records = [record(objective=score), record("r", score + (1 if score else 0), {"r": 4}),
                           record("s", score + (1 if score else 0), {"s": 4}),
                           record("pair", score + extra, {"r": 4, "s": 4})]
                item = self.analyze(records, dimensions, [("r", "s")])["interactions"][0]
                self.assertEqual(item["interaction_interval"], interval(expected, expected))
                self.assertEqual(item["status"], "positive" if expected else "zero")
                self.assertEqual(item["single_case_ids"], {"r": "r", "s": "s"})
                self.assertEqual(item["pair_case_id"], "pair")

    def test_partial_interaction_bounds_and_negative_interaction(self):
        dimensions = [dimension("r"), dimension("s")]
        records = [record(), record("r", 12, {"r": 4}, "feasible"),
                   record("s", 15, {"s": 4}), record("pair", 18, {"r": 4, "s": 4}, "feasible", 22.9)]
        item = self.analyze(records, dimensions, [("r", "s")])["interactions"][0]
        self.assertEqual(item["interaction_interval"], interval(None, 5))
        self.assertEqual(item["status"], "undetermined")
        records[1] = record("r", 12, {"r": 4})
        records[-1] = record("pair", 30, {"r": 4, "s": 4}, "feasible")
        item = self.analyze(records, dimensions, [("r", "s")])["interactions"][0]
        self.assertEqual(item["interaction_interval"], interval(13, None))
        self.assertEqual(item["status"], "positive")
        records[-1] = record("pair", 8, {"r": 4, "s": 4})
        item = self.analyze(records, dimensions, [("r", "s")])["interactions"][0]
        self.assertEqual(item["interaction_interval"], interval(-9, -9))
        self.assertEqual(item["status"], "negative")

    def test_interaction_needs_all_four_feasible_comparable_cases(self):
        dimensions = [dimension("r"), dimension("s")]
        source = [record(), record("r", 10, {"r": 4}), record("s", 10, {"s": 4}),
                  record("pair", 20, {"r": 4, "s": 4})]
        for missing_index in (0, 1, 2, 3):
            for status in ("unknown", "infeasible", "error"):
                with self.subTest(index=missing_index, status=status):
                    records = deepcopy(source)
                    records[missing_index].update(status=status, objective=None, best_bound=100)
                    item = self.analyze(records, dimensions, [("r", "s")])["interactions"][0]
                    self.assertIsNone(item["interaction_interval"])
                    self.assertEqual(item["status"], "not_comparable")
        item = self.analyze([source[0], source[2], source[3]], dimensions, [("r", "s")])["interactions"][0]
        self.assertIsNone(item["single_case_ids"]["r"])
        self.assertEqual(item["status"], "not_comparable")
        self.assertEqual(self.analyze(source, dimensions, [])["interactions"], [])

    def test_threshold_reports_nearest_sampled_proof_and_unresolved_nearer_points(self):
        dimensions = [dimension(baseline=5, values=(2, 3, 4, 6, 7, 20))]
        records = [record(), record("near-up", None, {"r": 6}, "unknown", 15),
                   record("up", 12, {"r": 7}), record("far-up", 100, {"r": 20}),
                   record("near-down", 9, {"r": 4}), record("down", 11, {"r": 3}),
                   record("far-down", None, {"r": 2}, "error")]
        result = self.analyze(records, dimensions)["thresholds"]["r"]
        self.assertEqual(result["scope"], "explicit_single_dimension_samples")
        self.assertEqual(result["sampled_values"], [2, 3, 4, 6, 7, 20])
        self.assertEqual(result["increase"]["nearest_proven_improvement"],
                         {"case_id": "up", "value": 7, "delta_interval": interval(2, 2)})
        self.assertEqual(result["increase"]["unresolved_nearer_points"],
                         [{"value": 6, "case_ids": ["near-up"], "status": "unknown"}])
        self.assertEqual(result["decrease"]["nearest_proven_improvement"]["value"], 3)
        self.assertEqual(result["decrease"]["unresolved_nearer_points"], [])

    def test_threshold_excludes_joint_and_structural_changes_and_retains_missing_points(self):
        dimensions = [dimension(baseline=5, values=(6, 7)), dimension("s"),
                      dimension("profile", [1, 0], ([2, 0],), "event_profile"),
                      dimension("unset", None, (1, 2), "final_exact")]
        records = [record(), record("pair", 20, {"r": 6, "s": 4}),
                   record("up", 12, {"r": 7}), record("profile", 30, {"profile": [2, 0]})]
        result = self.analyze(records, dimensions, [("r", "s")])["thresholds"]
        self.assertNotIn("profile", result)
        self.assertNotIn("unset", result)
        self.assertEqual(result["r"]["sampled_values"], [7])
        self.assertEqual(result["r"]["increase"]["nearest_proven_improvement"]["value"], 7)
        self.assertEqual(result["r"]["increase"]["unresolved_nearer_points"],
                         [{"value": 6, "case_ids": [], "status": "not_run"}])

    def test_pure_reductions_and_joint_cases_are_observations_not_assumed_combinations(self):
        dimensions = [dimension("r"), dimension("s", 4, (2, 3, 5), "resource_max"),
                      dimension("h", 6, (4,), "horizon"), dimension("minimum", 1, (0,), "event_min_occurrences")]
        records = [record(), record("r", 10, {"r": 2}), record("s", 10, {"s": 3}),
                   record("joint", 10, {"r": 2, "s": 3}),
                   record("uncertain", 9, {"r": 1}, "feasible", 11),
                   record("impossible", None, {"h": 4}, "infeasible"),
                   record("loss", 9, {"s": 2}), record("mixed", 10, {"r": 2, "s": 5}),
                   record("requirement", 10, {"minimum": 0}),
                   record("mixed-requirement", 10, {"r": 2, "minimum": 0})]
        reductions = self.analyze(records, dimensions)["reductions"]
        self.assertEqual(reductions["scope"], "tested_pure_reductions")
        self.assertEqual([case["case_id"] for case in reductions["candidates"]], ["r", "s", "joint"])
        self.assertEqual(reductions["candidates"][2]["amounts"], {"r": 1, "s": 1})
        self.assertEqual(reductions["nondominated_case_ids"], ["joint"])
        self.assertEqual(reductions["dominated_case_ids"], ["r", "s"])
        self.assertEqual(reductions["unresolved_case_ids"], ["uncertain"])
        self.assertEqual(reductions["excluded_case_ids"], ["impossible", "loss"])
        self.assertEqual(reductions["joint_case_ids"], ["joint"])
        separate = self.analyze(records[:3], dimensions)["reductions"]
        self.assertEqual(separate["joint_case_ids"], [])
        self.assertEqual(separate["nondominated_case_ids"], ["r", "s"])

    def test_nondominance_does_not_exchange_resources_or_assume_unknown_upper(self):
        dimensions = [dimension("r"), dimension("s")]
        records = [record(), record("r", 10, {"r": 1}, "feasible"),
                   record("s", 10, {"s": 1}), record("small-r", 10, {"r": 2}, "feasible"),
                   record("joint", 10, {"r": 2, "s": 2})]
        reductions = self.analyze(records, dimensions)["reductions"]
        self.assertEqual(reductions["nondominated_case_ids"], ["r", "s", "small-r", "joint"])
        self.assertEqual(reductions["dominated_case_ids"], [])
        records[3] = record("small-r", 10, {"r": 2})
        reductions = self.analyze(records, dimensions)["reductions"]
        self.assertIn("small-r", reductions["dominated_case_ids"])
        self.assertIn("r", reductions["nondominated_case_ids"])
        self.assertIn("s", reductions["nondominated_case_ids"])

    def test_inputs_unchanged_and_report_is_serializable(self):
        records = [record(), record("profile", 12, {"profile": [2, 0]})]
        dimensions = [dimension("profile", [1, 0], ([2, 0],), "event_profile")]
        original = deepcopy((records, dimensions))
        report = self.analyze(records, dimensions, target=12)
        self.assertEqual((records, dimensions), original)
        report["cases"][1]["changes"]["profile"][0] = 99
        self.assertEqual(records[1]["changes"]["profile"], [2, 0])
        json.dumps(report, allow_nan=False)

    def test_invalid_analysis_contract_does_not_create_evidence(self):
        invalid = [([], [dimension()], []),
                   ([record(), record()], [dimension()], []),
                   ([record()], [dimension(), dimension()], []),
                   ([record(status="invented")], [dimension()], []),
                   ([record(objective=10.0)], [dimension()], []),
                   ([record(changes={"unprepared": 1})], [dimension()], []),
                   ([record()], [dimension()], [("r", "r")]),
                   ([record()], [dimension()], [("r", "unprepared")])]
        for records, dimensions, pairs in invalid:
            with self.subTest(records=records, pairs=pairs), self.assertRaises(ValueError):
                analyze(records, dimensions, pairs)
        for kwargs in ({"target": True}, {"target": 1.5}, {"utility_floor": False}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.analyze([record()], **kwargs)


if __name__ == "__main__":
    unittest.main()
