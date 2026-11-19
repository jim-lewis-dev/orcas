"""Headless regression checks for Sonar's real plots and utility accounting."""

import json
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.backend_bases import ResizeEvent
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


def multiple_problem():
    data = problem()
    data["solution"].update({
        "status": "optimal",
        "best_bound": 29,
        "uniqueness": {
            "status": "multiple",
            "alternative_event_timeline": {
                "simulation_duration": 4,
                "starts": [[2], [1,2], [2,3], [2,4], [2]],
            },
        },
    })
    return data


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
        for label in figures[1].axes[0].get_yticklabels():
            bounds = label.get_window_extent(figures[1].canvas.get_renderer())
            self.assertGreaterEqual(bounds.x0, figures[1].bbox.x0)

    def test_timelines_fit_visible_labels_and_expand_on_resize(self):
        for data in (problem(), multiple_problem()):
            data["event_dictionary"]["events"][1]["name"] = "Hidden event " * 25
            self.write(data)
            for plot in (sonar.plot_resources, sonar.plot_events):
                with self.subTest(plot=plot.__name__, status=data["solution"]["status"]):
                    fig = plot(self.path, [1])
                    fig.canvas.draw()
                    old_widths = [ax.bbox.width for ax in fig.axes]
                    fig.set_size_inches(fig.get_figwidth() + 5, fig.get_figheight())
                    fig.canvas.callbacks.process("resize_event", ResizeEvent("resize_event", fig.canvas))
                    fig.canvas.draw()
                    renderer = fig.canvas.get_renderer()
                    for ax, old_width in zip(fig.axes, old_widths):
                        self.assertAlmostEqual(ax.bbox.width - old_width, 5 * fig.dpi, delta=1)
                        left = ax.yaxis.get_tightbbox(renderer).x0
                        self.assertGreaterEqual(left, 0)
                        self.assertLess(left, renderer.points_to_pixels(8))
                        xbounds = ax.xaxis.get_tightbbox(renderer)
                        if xbounds is not None:
                            self.assertLessEqual(xbounds.x1, fig.bbox.x1)
                    plt.close(fig)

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

    def test_multiple_renders_three_figures_with_correct_series_and_shared_rows(self):
        self.write(multiple_problem())
        figures = [sonar.plot_resources(self.path, None), sonar.plot_events(self.path, None),
                   sonar.plot_objective(self.path)]
        self.assertEqual([len(fig.axes) for fig in figures], [1, 2, 1])
        self.assertIn("primary solution only", figures[0].axes[0].get_title())
        for figure in figures:
            output = self.directory / ("multiple-%d.png" % figure.number)
            figure.savefig(output)
            self.assertGreater(output.stat().st_size, 1000)
        top, bottom = figures[1].axes
        self.assertEqual([tick.get_text() for tick in top.get_yticklabels()],
                         [tick.get_text() for tick in bottom.get_yticklabels()])
        self.assertTrue(top.get_shared_x_axes().joined(top, bottom))
        self.assertIn("5 shared, 3 only here", top.get_title())
        self.assertIn("5 shared, 3 only here", bottom.get_title())
        primary, _open_primary, alternative, _open_alternative = figures[2].axes[0].collections
        self.assertEqual(primary.get_offsets()[:, 1].tolist(), [17,24,24,24,29])
        self.assertEqual(alternative.get_offsets()[:, 1].tolist(), [10,27,24,29,29])
        self.assertEqual(primary.get_offsets()[-1].tolist(), alternative.get_offsets()[-1].tolist())

    def test_comparison_filter_preserves_order_counts_and_terminal_instants(self):
        self.write(multiple_problem())
        figure = sonar.plot_events(self.path, [4, 2])
        self.assertEqual([tick.get_text() for tick in figure.axes[0].get_yticklabels()],
                         ["4: terminal instant", "2: capped instant"])
        for ax, terminal in zip(figure.axes, (4, 3)):
            markers = [collection for collection in ax.collections if isinstance(collection, PathCollection)]
            offsets = [point.tolist() for marker in markers for point in marker.get_offsets()]
            self.assertIn([terminal, 0], offsets)
            self.assertEqual(sorted(point[0] for point in offsets if point[1] == 1), [0,1,2,3,4])
            self.assertTrue(all(not marker.get_clip_on() for marker in markers))
            self.assertIn("6 starts — 5 shared, 1 only here", ax.get_title())

    def test_alternative_only_event_is_selectable(self):
        data = multiple_problem()
        data["event_dictionary"]["events"].append({"id": 5, "name": "extra instant", "duration": 0, "utility": 0})
        data["solution"]["uniqueness"]["alternative_event_timeline"]["starts"][-1].append(5)
        self.write(data)
        figure = sonar.plot_events(self.path, [5])
        self.assertEqual(len(figure.axes[0].collections), 0)
        self.assertEqual(figure.axes[1].collections[0].get_offsets().tolist(), [[4, 0]])
        self.assertEqual(figure.axes[0].get_yticklabels()[0].get_text(), "5: extra instant")

    def test_comparison_no_matching_events_creates_no_figure(self):
        self.write(multiple_problem())
        before = plt.get_fignums()
        with patch("builtins.print") as output:
            self.assertIsNone(sonar.plot_events(self.path, [999]))
        output.assert_called_once_with("No matching events to plot.")
        self.assertEqual(plt.get_fignums(), before)

    def test_comparison_wraps_long_event_labels_inside_figure(self):
        data = multiple_problem()
        data["event_dictionary"]["events"][0]["name"] = (
            "Capture a long exposure of the mountain range using the panoramic observation resource")
        self.write(data)
        figure = sonar.plot_events(self.path, [1, 4])
        figure.canvas.draw()
        for ax in figure.axes:
            for label in ax.get_yticklabels():
                bounds = label.get_window_extent(figure.canvas.get_renderer())
                self.assertGreaterEqual(bounds.x0, figure.bbox.x0)
                self.assertGreaterEqual(bounds.y0, figure.bbox.y0)
                self.assertLessEqual(bounds.y1, figure.bbox.y1)

    def test_unique_and_inconclusive_reports_keep_single_plot_behavior(self):
        for status in ("unique", "undetermined", "not_checked", "error"):
            with self.subTest(status=status):
                data = problem()
                data["solution"]["uniqueness"] = {"status": status}
                self.write(data)
                events = sonar.plot_events(self.path, None)
                objective = sonar.plot_objective(self.path)
                self.assertEqual(len(events.axes), 1)
                self.assertIn("Event Timeline\n", events.axes[0].get_title())
                self.assertEqual(objective.axes[0].collections[0].get_offsets()[:, 1].tolist(),
                                 [17,24,24,24,29])
                self.assertIsNone(objective.axes[0].get_legend())
                plt.close(events)
                plt.close(objective)

    def test_malformed_multiple_is_diagnostic_before_any_plot(self):
        mutations = [
            ("saved optimal", lambda data: data["solution"].update(status="feasible")),
            ("no alternative", lambda data: data["solution"]["uniqueness"].pop("alternative_event_timeline")),
            ("horizon differs", lambda data: data["solution"]["uniqueness"]["alternative_event_timeline"].update(simulation_duration=3)),
            ("horizon differs", lambda data: data["solution"]["event_timeline"].update(simulation_duration=3)),
            ("invalid simulation_duration", lambda data: data.update(simulation_duration=True)),
            ("same event starts", lambda data: data["solution"]["uniqueness"].update(
                alternative_event_timeline=deepcopy(data["solution"]["event_timeline"]))),
            ("unknown or invalid event", lambda data: data["solution"]["uniqueness"]["alternative_event_timeline"]["starts"][0].append(999)),
            ("starts twice", lambda data: data["solution"]["uniqueness"]["alternative_event_timeline"]["starts"][0].append(2)),
            ("extends beyond", lambda data: data["solution"]["uniqueness"]["alternative_event_timeline"]["starts"][-1].append(1)),
            ("differs from saved objective", lambda data: data["solution"]["uniqueness"]["alternative_event_timeline"]["starts"][3].remove(4)),
            ("simulation_duration\\+1 slots", lambda data: data["solution"]["uniqueness"]["alternative_event_timeline"]["starts"].pop()),
            ("duplicate event id", lambda data: data["event_dictionary"]["events"].append(deepcopy(data["event_dictionary"]["events"][0]))),
            ("must be integers", lambda data: data["event_dictionary"]["events"][0].update(duration=True)),
            ("array of event objects", lambda data: data["event_dictionary"].update(events=[None])),
        ]
        for message, mutate in mutations:
            data = multiple_problem()
            mutate(data)
            self.write(data)
            for plot, args in ((sonar.plot_resources, (None,)), (sonar.plot_events, (None,)),
                               (sonar.plot_objective, ())):
                with self.subTest(message=message, plot=plot.__name__):
                    before = plt.get_fignums()
                    with self.assertRaisesRegex(SystemExit, "Cannot compare multiple solutions: .*" + message):
                        plot(self.path, *args)
                    self.assertEqual(plt.get_fignums(), before)

    def test_cli_defaults_to_primary_resources_and_two_comparisons(self):
        self.write(multiple_problem())
        with patch.object(sys, "argv", ["sonar.py", str(self.path)]):
            sonar.main()
        self.assertEqual([len(plt.figure(number).axes) for number in plt.get_fignums()], [1,2,1])


if __name__ == "__main__":
    unittest.main()
