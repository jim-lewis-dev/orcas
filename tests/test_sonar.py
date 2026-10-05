"""Headless regression checks for Sonar's real plots and utility accounting."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.collections import PathCollection

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sonar


def problem():
    return {
        "simulation_duration": 4,
        "resource_dictionary": {"resources": [
            {"id": 1, "name": "equipment", "min": 0, "max": 1},
            {"id": 2, "name": "inventory", "min": 0, "max": 5},
        ]},
        "event_dictionary": {"events": [
            {"id": 1, "name": "long action", "duration": 2, "utility": 7},
            {"id": 2, "name": "capped instant", "duration": 0, "utility": 10, "max_utility": 25},
            {"id": 3, "name": "costly action", "duration": 1, "utility": -3},
            {"id": 4, "name": "terminal instant", "duration": 0, "utility": 5},
        ]},
        "solution": {
            "status": "feasible",
            "objective": 29,
            "best_bound": 35,
            "event_timeline": {"simulation_duration": 4, "starts": [[1,2],[2,3],[2],[2],[2,4]]},
            "resource_timeline": {"simulation_duration": 4, "levels": {
                "1": [1,0,0,1,1,1],
                "2": [0,1,2,3,4,5],
            }},
        },
    }


class SonarTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.path = self.directory / "problem_statement.json"
        self.write(problem())
        self.show = patch.object(sonar.plt, "show")
        self.show.start()

    def tearDown(self):
        plt.close("all")
        self.show.stop()
        self.temp.cleanup()

    def write(self, value):
        self.path.write_text(json.dumps(value), encoding="utf-8")

    def test_capped_rewards_negative_cost_and_terminal_start(self):
        # Caps reward floor(25/10)=2 occurrences, with no fractional remainder.
        # The duration-2 event earns 7 at start 0, and the cost is incurred at 1.
        self.assertEqual(sonar.objective_series(problem()), [17,24,24,24,29])

    def test_zero_cap_and_null_uncapped(self):
        data = problem()
        data["event_dictionary"]["events"][1]["max_utility"] = 0
        data["event_dictionary"]["events"][0]["max_utility"] = None
        data["solution"]["objective"] = 9
        self.assertEqual(sonar.objective_series(data), [7,4,4,4,9])

    def test_actual_three_figures_render_and_show_saved_metadata(self):
        figures = [
            sonar.plot_resources(self.directory, None),
            sonar.plot_events(self.path, None),
            sonar.plot_objective(self.path),
        ]
        for name, figure in zip(["resources", "events", "objective"], figures):
            with self.subTest(plot=name):
                output = self.directory / (name + ".png")
                figure.savefig(output, dpi=100)
                self.assertGreater(output.stat().st_size, 1000)
                title = figure.axes[0].get_title()
                self.assertIn("saved status: feasible", title)
                self.assertIn("best bound: 35", title)
                self.assertNotIn("optimal", title)
                figure.canvas.draw()
                title_box = figure.axes[0].title.get_window_extent(figure.canvas.get_renderer())
                self.assertLessEqual(title_box.y1, figure.bbox.y1)
        points = figures[2].axes[0].collections[0].get_offsets()
        self.assertEqual(points[-1].tolist(), [4,29])
        left_edges = [figure.axes[0].get_position().x0 for figure in figures]
        self.assertEqual(left_edges, [left_edges[0]] * 3)
        for label in figures[1].axes[0].get_yticklabels():
            bounds = label.get_window_extent(figures[1].canvas.get_renderer())
            self.assertGreaterEqual(bounds.x0, figures[1].bbox.x0)

    def test_instant_events_are_visible_including_final_boundary(self):
        figure = sonar.plot_events(self.path, None)
        markers = [collection for collection in figure.axes[0].collections
                   if isinstance(collection, PathCollection)]
        self.assertEqual(len(markers), 2)
        self.assertEqual(markers[0].get_offsets()[:,0].tolist(), [0,1,2,3,4])
        self.assertEqual(markers[1].get_offsets()[0].tolist(), [4,3])
        self.assertGreater(markers[1].get_sizes()[0], 0)

    def test_old_solution_does_not_require_status_or_bound(self):
        data = problem()
        data["solution"].pop("status")
        data["solution"].pop("best_bound")
        self.write(data)
        figure = sonar.plot_objective(self.path)
        self.assertNotIn("saved status", figure.axes[0].get_title())
        self.assertNotIn("best bound", figure.axes[0].get_title())

    def test_mismatch_is_diagnostic_and_creates_no_objective_plot(self):
        data = problem()
        data["solution"]["objective"] = 49
        self.write(data)
        before = plt.get_fignums()
        with self.assertRaisesRegex(SystemExit, "recomputed utility 29 differs from saved objective 49"):
            sonar.plot_objective(self.path)
        self.assertEqual(plt.get_fignums(), before)

    def test_missing_saved_objective_is_diagnostic(self):
        data = problem()
        data["solution"].pop("objective")
        with self.assertRaisesRegex(ValueError, "no saved solution.objective"):
            sonar.objective_series(data)

    def test_invalid_objective_timeline_is_not_partially_plotted(self):
        data = problem()
        data["solution"]["event_timeline"]["starts"][0].append(999)
        with self.assertRaisesRegex(ValueError, "unknown or invalid event"):
            sonar.objective_series(data)
        data = problem()
        data["solution"]["event_timeline"]["starts"][-1].append(1)
        with self.assertRaisesRegex(ValueError, "extends beyond the horizon"):
            sonar.objective_series(data)
        data = problem()
        data["solution"]["event_timeline"]["starts"].pop()
        with self.assertRaisesRegex(ValueError, "simulation_duration\\+1 slots"):
            sonar.objective_series(data)


if __name__ == "__main__":
    unittest.main()
