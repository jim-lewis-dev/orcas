"""Regression checks for published benchmark conversions and reference objectives."""

import itertools
import unittest
from unittest.mock import patch

from benchmarks.models import production
from benchmarks import published_schedule as schedules


def check_resources(model, starts):
    capacities = {r["id"]: r["max"] for r in model["resource_dictionary"]["resources"]}
    levels = {int(r): v for r, v in model["initial_resource_levels"].items()}
    events = {event["id"]: event for event in model["event_dictionary"]["events"]}
    for tick in range(model["simulation_duration"] + 1):
        for i, start in starts.items():
            offset = tick - start
            if 0 <= offset <= events[i]["duration"]:
                for r, profile in events[i]["resource_use"].items():
                    levels[int(r)] += profile[offset]
        if any(v < 0 or v > capacities[r] for r, v in levels.items()):
            return False
    return True


class PublishedScheduleTests(unittest.TestCase):
    def test_every_feasible_completion_marker_reports_the_exact_makespan(self):
        # Deliberately pad the planning horizon to allow both idle time and
        # simultaneous final completions. Enumerate every legal start in it.
        ops = [schedules.Activity(2, (1,), ()), schedules.Activity(1, (1,), ())]
        with patch.object(schedules, "horizon_and_windows", return_value=(4, 2, [0]*3, [0]*3)):
            model = schedules.encode((2,), ops)
        markers = model["event_dictionary"]["events"][2:]
        for a, b in itertools.product(range(3), range(4)):
            original = {1: a, 2: b}
            makespan = schedules.replay((2,), ops, original)
            for marker in markers:
                end = -marker["utility"]
                valid = check_resources(model, {**original, marker["id"]: end - 1})
                self.assertEqual(valid, end == makespan, (original, end))

    def test_jobshop_dimensions_and_frozen_instance_bounds(self):
        for name, count, capacity_count, horizon, lower in [
                ("psplib_j3013_1", 30, 4, 64, 48), ("psplib_j3013_5", 30, 4, 79, 55),
                ("ta01_compact", 60, 6, 89, 68), ("ta02_compact", 60, 6, 91, 62)]:
            cap, ops = schedules.instance(name)
            self.assertEqual((len(ops), len(cap)), (count, capacity_count))
            self.assertEqual(schedules.horizon_and_windows(cap, ops)[:2], (horizon, lower))
            model = schedules.benchmark_model(name)
            self.assertNotIn("solution", model)
            for bounds in model["event_time_restrictions"].values():
                self.assertTrue(all(0 <= a < b <= horizon for a, b in bounds["forbidden_run_intervals"]))
            if name.startswith("ta"):
                for offset in range(0, len(ops), 6):
                    route = ops[offset:offset + 6]
                    self.assertEqual(sorted(op.demands.index(1) for op in route), list(range(6)))

    def test_reference_witness_replay_rejects_damaged_scores_and_starts(self):
        # Independent interval solve of the published J30/13/1 reference optimum.
        starts = [2, 0, 0, 4, 2, 17, 15, 26, 24, 5, 11, 34, 18, 5, 38,
                  32, 13, 24, 45, 13, 46, 33, 22, 44, 50, 26, 38, 49, 51, 47]
        name = "psplib_j3013_1"
        cap, ops = schedules.instance(name)
        horizon, lower, _, _ = schedules.horizon_and_windows(cap, ops)
        makespan = 58
        marker = len(ops) + 1 + makespan - lower
        rows = [[] for _ in range(horizon + 1)]
        for i, tick in enumerate(starts, 1):
            rows[tick].append(i)
        rows[makespan - 1].append(marker)
        timeline = {"simulation_duration": horizon, "starts": rows}
        self.assertEqual(schedules.verify_result(name, timeline, -58), 58)
        with self.assertRaises(ValueError):
            schedules.verify_result(name, timeline, -57)
        rows[makespan - 1][-1] += 1
        with self.assertRaises(ValueError):
            schedules.verify_result(name, timeline, -58)
        rows[makespan - 1][-1] = marker
        rows[2].append(1)
        with self.assertRaises(ValueError):
            schedules.verify_result(name, timeline, -58)
        ops = [schedules.Activity(2, (1,), ()), schedules.Activity(2, (1,), (1,))]
        with self.assertRaisesRegex(ValueError, "Predecessor"):
            schedules.replay((2,), ops, {1: 0, 2: 1})
        with self.assertRaisesRegex(ValueError, "capacity"):
            schedules.replay((1,), [ops[0]] * 2, {1: 0, 2: 1})

    def test_heldout_production_changes_the_actual_workload(self):
        regular, _ = production()
        shifted = schedules.benchmark_model("production_shift")
        self.assertEqual(shifted["initial_resource_levels"]["1"], 3)
        self.assertNotEqual(regular["event_dictionary"], shifted["event_dictionary"])
        self.assertNotIn("solution", shifted)
        for event in shifted["event_dictionary"]["events"]:
            self.assertTrue(all(len(v) == 1 + event["duration"] for v in event["resource_use"].values()))


if __name__ == "__main__":
    unittest.main()
