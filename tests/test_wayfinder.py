"""Focused generator and maze viewer regressions. Run after `make bin/wayfinder`."""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest


generator = Path(__file__).resolve().parents[1] / "bin/wayfinder"
viewer_path = generator.parent.parent / "problems/maze/maze_viewer.py"
viewer_spec = importlib.util.spec_from_file_location("maze_viewer", viewer_path)
viewer = importlib.util.module_from_spec(viewer_spec)
viewer_spec.loader.exec_module(viewer)


class wayfinder_tests(unittest.TestCase):
    def generate(self, params, error=None):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "parameters.json"
            path.write_text(json.dumps(params))
            run = subprocess.run([str(generator), str(path)], capture_output=True, text=True)
        if error is not None:
            self.assertNotEqual(run.returncode, 0)
            self.assertIn(error, run.stderr)
            self.assertEqual(run.stdout, "")
            return None
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def single_cell(self):
        return {
            "grid": {"rows": 1, "cols": 1},
            "simulation": {"simulation_duration": 3, "starting_cell_number": 0,
                           "enforce_one_move_per_timestep": True},
        }

    def test_conflicting_counts_are_rejected(self):
        params = self.single_cell()
        params["cell_constraints"] = [{"cell_number": 0, "max_stays": 1}]
        self.generate(params, error="conflicting action counts")

    def test_visit_limit_cannot_weaken_mandatory_steps(self):
        params = self.single_cell()
        params["cell_constraints"] = [{"cell_number": 0, "min_stays": 1, "max_stays": 8}]
        problem = self.generate(params)
        self.assertEqual(problem["event_minimum_occurrences"]["{0}"], 3)
        self.assertEqual(problem["event_maximum_occurrences"]["{0}"], 3)

    def test_corner_target_rewards_arrivals_and_stays(self):
        fixture = Path(__file__).with_name("fixtures") / "wayfinder_target.json"
        problem = self.generate(json.loads(fixture.read_text()))
        moves = viewer.build_event_move_map(problem, viewer.parse_cells(problem))
        rewarded_moves = {
            moves[event["id"]]: event["utility"]
            for event in problem["event_dictionary"]["events"] if event["utility"]
        }
        self.assertEqual(rewarded_moves, {
            ((2, 1), (2, 2)): 100,
            ((1, 2), (2, 2)): 100,
            ((2, 2), (2, 2)): 100
        })

    def test_reward_variants_both_count_as_stays(self):
        params = self.single_cell()
        params["cell_weight"] = [10]
        params["cell_constraints"] = [{"cell_number": 0, "min_stays": 3,
                                       "max_stays": 3, "max_entries": 0,
                                       "max_total_utility": 10}]
        problem = self.generate(params)
        self.assertEqual(problem["event_minimum_occurrences"]["{0,1}"], 3)
        self.assertEqual(problem["event_maximum_occurrences"]["{0,1}"], 3)
        self.assertEqual(sorted(e["utility"] for e in problem["event_dictionary"]["events"]), [0, 10])
        names = [r["name"] for r in problem["resource_dictionary"]["resources"]]
        self.assertEqual(len(names), 2)  # Occupancy plus the retained reward pool.
        self.assertIn("cell_reward_pool_0", names)

    def test_self_move_is_not_an_entry(self):
        params = self.single_cell()
        params["cell_constraints"] = [{"cell_number": 0, "min_entries": 1}]
        self.generate(params, error="no eligible events")

    def test_initial_position_does_not_count_as_a_visit(self):
        params = self.single_cell()
        params["simulation"]["enforce_one_move_per_timestep"] = False
        params["maximum_visits"] = [0]
        problem = self.generate(params)
        self.assertEqual(problem["initial_resource_levels"]["0"], 1)
        self.assertEqual(problem["event_maximum_occurrences"]["{0}"], 0)

    def test_ending_cell_and_mandatory_steps_are_emitted(self):
        params = self.single_cell()
        params["simulation"]["ending_cell_number"] = 0
        problem = self.generate(params)
        self.assertEqual(problem["final_resource_levels"]["0"], 1)
        self.assertEqual(problem["event_minimum_occurrences"]["{0}"], 3)

    def test_fractional_duration_is_rejected(self):
        params = self.single_cell()
        params["simulation"]["simulation_duration"] = 1.5
        self.generate(params, error="must be an integer")

    def test_large_minimum_reward_is_rejected_without_overflow(self):
        params = self.single_cell()
        params["simulation"]["simulation_duration"] = 1
        params["cell_weight"] = [2]
        params["cell_constraints"] = [{"cell_number": 0,
                                       "min_total_utility": 2147483647}]
        self.generate(params, error="min_total_utility too large")

    def test_unknown_fields_are_rejected(self):
        for location, key, value in [
            ("input", "minimum_stays", [0]),
            ("input", "m", 1),
            ("grid", "n", 1),
            ("simulation", "duration", 3),
            ("simulation", "final_cell_number", 0),
            ("simulation", "one_move_per_timestep", True),
            ("connected_cells", "diaganol", True),
            ("cell_constraints", "max_stay", 0),
        ]:
            with self.subTest(location=location, key=key):
                params = self.single_cell()
                if location == "input":
                    params[key] = value
                elif location == "cell_constraints":
                    params[location] = [{"cell_number": 0, key: value}]
                else:
                    params.setdefault(location, {})[key] = value
                self.generate(params, error="unknown " + location + " field: " + key)

    def test_viewer_follows_renamed_moves_and_self_moves_with_delayed_arrivals(self):
        parameters = {
            "grid": {"rows": 2, "cols": 2},
            "simulation": {"simulation_duration": 3, "starting_cell_number": 0,
                           "ending_cell_number": 3},
            "cell_weight": [1, 1, 1, 1],
            "cell_constraints": [{"cell_number": 3, "max_total_utility": 1}]
        }
        problem = self.generate(parameters)
        cells = viewer.parse_cells(problem)
        named_moves = viewer.build_event_move_map(problem, cells)
        route = [((0, 0), (1, 0)), ((1, 0), (1, 1)), ((1, 1), (1, 1))]
        starts = [[next(eid for eid, move in named_moves.items() if move == step)]
                  for step in route] + [[]]
        for event in problem["event_dictionary"]["events"]:
            event["name"] = "Renamed action %d" % event["id"]
        resource_moves = viewer.build_event_move_map(problem, cells)
        self.assertEqual(resource_moves, named_moves)
        self.assertEqual(viewer.follow_path(starts, resource_moves, (0, 0)),
                         [(0, 0), (1, 0), (1, 1), (1, 1), (1, 1)])

        problem["solution"] = {"event_timeline": {"starts": starts}}
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "renamed.json"
            output = Path(directory) / "maze.png"
            source.write_text(json.dumps(problem))
            viewer.render(str(source), str(output), 2, 60, True, None, None, True)
            self.assertTrue(output.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))

    def viewer_error(self, message, operation):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as raised:
            operation()
        self.assertEqual(raised.exception.code, 1)
        self.assertIn(message, errors.getvalue())

    def test_viewer_rejects_disconnected_and_ambiguous_scheduled_moves(self):
        moves = {1: ((8, 8), (9, 8)), 2: ((0, 0), (1, 0)), 3: ((0, 0), (0, 1))}
        self.viewer_error("disconnected move event 1 at time 0",
                          lambda: viewer.follow_path([[1]], moves, (0, 0)))
        for bucket in ([2, 3], [2, 1], [2, 2]):
            with self.subTest(bucket=bucket):
                self.viewer_error("multiple move events at time 0",
                                  lambda: viewer.follow_path([bucket], moves, (0, 0)))
        self.assertEqual(viewer.follow_path([[], [2], []], moves, (0, 0)),
                         [(0, 0), (0, 0), (1, 0), (1, 0)])

    def test_viewer_rejects_ambiguous_resource_moves_and_incorrect_names(self):
        cells = {0: (0, 0), 1: (1, 0), 2: (0, 1)}
        event = {"id": 4, "name": "Renamed action", "duration": 1,
                 "resource_use": {"0": [-1, 0], "1": [0, 1], "2": [0, 1]}}
        problem = {"event_dictionary": {"events": [event]}}
        self.viewer_error("does not describe one unambiguous cell-to-cell move",
                          lambda: viewer.build_event_move_map(problem, cells))
        del event["resource_use"]["2"]
        event["name"] = "Move (0, 0) -> (0, 1)"
        self.viewer_error("move name disagrees with its cell resource effects",
                          lambda: viewer.build_event_move_map(problem, cells))

    def test_viewer_rejects_non_list_timeline_buckets(self):
        for bucket in (None, 0, ""):
            with self.subTest(bucket=bucket):
                self.viewer_error("starts[0] is not a list",
                                  lambda: viewer.follow_path([bucket], {}, (0, 0)))


if __name__ == "__main__":
    unittest.main()
