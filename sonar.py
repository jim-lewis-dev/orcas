#!/usr/bin/env python3
"""
sonar.py - simple visualization helper for exploring ORCAS timelines

Usage examples:

  # plot all resources, events, and objective
  ./sonar.py problems/washer_problem

  # only resources (all)
  ./sonar.py problems/washer_problem --resources

  # only selected resources (by id)
  ./sonar.py problems/washer_problem --resources 1 3 5

  # only events (all)
  ./sonar.py problems/washer_problem --events

  # only selected events (by id)
  ./sonar.py problems/washer_problem --events 1 2

  # only objective score
  ./sonar.py problems/washer_problem --objective

Expected input:
  - PROBLEM_DIR containing problem_statement.json, or
  - a direct path to a JSON problem statement file.
  - a JSON problem statement file has json fields for resource_dictionary, event_dictionary,
    simulation_duration, initial_resource_levels, and (optional) solution
    containing resource_timeline, event_timeline, and objective score)
"""

import argparse
from itertools import cycle
import json
import math
from pathlib import Path
import textwrap

import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
from matplotlib.ticker import MaxNLocator

# ---------------------------------------------------------------------
# JSON loading helpers
# ---------------------------------------------------------------------

def load_json(path):
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)

def resolve_problem_statement_path(path):
    p = Path(path)
    if p.is_dir():
        return p / "problem_statement.json"
    return p

def load_problem_statement(problem_path):
    ps_path = resolve_problem_statement_path(problem_path)
    return load_json(ps_path)

def load_resource_timeline(problem_dir):
    ic = load_problem_statement(problem_dir)
    sol = ic.get("solution")
    if not isinstance(sol, dict) or "resource_timeline" not in sol:
        raise SystemExit("No solution.resource_timeline found in problem statement")
    return sol["resource_timeline"]

def load_event_timeline(problem_dir):
    ic = load_problem_statement(problem_dir)
    sol = ic.get("solution")
    if not isinstance(sol, dict) or "event_timeline" not in sol:
        raise SystemExit("No solution.event_timeline found in problem statement")
    return sol["event_timeline"]


# ---------------------------------------------------------------------
# Metadata helpers
# ---------------------------------------------------------------------

def build_resource_labels(problem_statement):
    """Return {resource_id: 'id: name'}."""
    labels = {}
    rd = problem_statement.get("resource_dictionary", {})
    for r in rd.get("resources", []):
        rid = int(r["id"])
        name = str(r.get("name", "res_%d" % rid))
        labels[rid] = "%d: %s" % (rid, name)
    return labels


def build_event_metadata(problem_statement):
    """Return (names, durations, utilities) by event id.

    names[eid]     -> 'id: name'
    durations[eid] -> duration (int)
    utilities[eid] -> utility (int)
    """
    names = {}
    durations = {}
    utilities = {}

    ed = problem_statement.get("event_dictionary", {})
    for e in ed.get("events", []):
        eid = int(e["id"])
        name = str(e.get("name", "event_%d" % eid))
        dur = int(e.get("duration", 1))
        util = int(e.get("utility", 0))
        names[eid] = "%d: %s" % (eid, name)
        durations[eid] = dur
        utilities[eid] = util

    return names, durations, utilities


def plot_colors():
    """Use the public Matplotlib style configuration for repeatable colors."""
    return cycle(plt.rcParams["axes.prop_cycle"].by_key().get("color", ["C0"]))


def set_plot_title(ax, title, problem_statement):
    """Show available saved metadata without inventing a proof status."""
    solution = problem_statement.get("solution", {})
    details = []
    if solution.get("status"):
        details.append("saved status: %s" % solution["status"])
    bound = solution.get("best_bound")
    if isinstance(bound, (int, float)) and not isinstance(bound, bool) and math.isfinite(bound):
        details.append("best bound: %s" % bound)
    # Two title lines must fit the existing fixed window margins.
    ax.set_title(title + ("\n" + "; ".join(details) if details else ""),
                 **({"fontsize": 10} if details else {}))


def adjust_plot_margins(fig, problem_statement):
    """Keep the existing objective chart layout."""
    labels, _durations, _utilities = build_event_metadata(problem_statement)
    renderer = fig.canvas.get_renderer()
    font = FontProperties(size=plt.rcParams["ytick.labelsize"])
    width = max((renderer.get_text_width_height_descent(label, font, False)[0]
                 for label in labels.values()), default=0)
    # Tick padding, the vertical axis label, and a small outer margin.
    padding = 36 * fig.dpi / 72
    left = min(0.35, max(0.10, (width + padding) / fig.bbox.width))
    fig.subplots_adjust(left=left, right=0.98, bottom=0.12, top=0.9)


def fit_timeline_width(fig, **vertical_margins):
    """Reserve just enough horizontal space for the axes' visible labels."""
    fig.subplots_adjust(**vertical_margins)

    def fit(event=None):
        renderer = fig.canvas.get_renderer()
        left_overhang = right_overhang = 0.0
        for ax in fig.axes:
            for axis in (ax.xaxis, ax.yaxis):
                bounds = axis.get_tightbbox(renderer)
                if bounds is not None:
                    left_overhang = max(left_overhang, ax.bbox.x0 - bounds.x0)
                    right_overhang = max(right_overhang, bounds.x1 - ax.bbox.x1)
        padding = renderer.points_to_pixels(5)
        left = (left_overhang + padding) / fig.bbox.width
        right = 1 - (right_overhang + padding) / fig.bbox.width
        if left < right:
            fig.subplots_adjust(left=left, right=right)

    fit()
    fig.canvas.mpl_connect("resize_event", fit)


def objective_series(problem_statement):
    """Return utility credited at starts, including whole-occurrence caps.

    Within each event's cap, the earliest starts receive its reward. Additional
    starts remain present in the event timeline but earn no further utility.
    """
    solution = problem_statement.get("solution", {})
    timeline = solution.get("event_timeline")
    if not isinstance(timeline, dict):
        raise ValueError("no solution.event_timeline found")
    horizon = timeline.get("simulation_duration")
    starts = timeline.get("starts")
    if not isinstance(horizon, int) or isinstance(horizon, bool) or horizon < 0:
        raise ValueError("event timeline has an invalid simulation_duration")
    if not isinstance(starts, list) or len(starts) != horizon + 1:
        raise ValueError("event timeline starts must contain simulation_duration+1 slots")

    metadata = {}
    for event in problem_statement.get("event_dictionary", {}).get("events", []):
        event_id = event.get("id")
        duration = event.get("duration")
        utility = event.get("utility", 0)
        cap = event.get("max_utility")
        if cap is None:
            cap = -1
        if any(not isinstance(value, int) or isinstance(value, bool)
               for value in (event_id, duration, utility, cap)):
            raise ValueError("event id, duration, utility, and max_utility must be integers")
        if duration < 0 or cap < -1 or (cap >= 0 and utility <= 0):
            raise ValueError("invalid duration or utility cap for event %d" % event_id)
        if event_id in metadata:
            raise ValueError("duplicate event id %d" % event_id)
        metadata[event_id] = (duration, utility, None if cap < 0 else cap // utility)

    counts = {}
    cumulative = []
    score = 0
    for time, ids in enumerate(starts):
        if not isinstance(ids, list):
            raise ValueError("event start slot %d must be an array" % time)
        seen = set()
        for event_id in ids:
            if not isinstance(event_id, int) or isinstance(event_id, bool) or event_id not in metadata:
                raise ValueError("unknown or invalid event id %r at time %d" % (event_id, time))
            if event_id in seen:
                raise ValueError("event %d starts twice at time %d" % (event_id, time))
            seen.add(event_id)
            duration, utility, rewarded_count = metadata[event_id]
            if time + duration > horizon:
                raise ValueError("event %d at time %d extends beyond the horizon" % (event_id, time))
            count = counts.get(event_id, 0)
            if rewarded_count is None or count < rewarded_count:
                score += utility
            counts[event_id] = count + 1
        cumulative.append(score)

    saved = solution.get("objective")
    if saved is None:
        raise ValueError("no saved solution.objective to verify")
    if (not isinstance(saved, (int, float)) or isinstance(saved, bool) or
            not math.isfinite(saved) or not math.isclose(score, saved, rel_tol=0, abs_tol=1e-6)):
        raise ValueError("recomputed utility %s differs from saved objective %r" % (score, saved))
    return cumulative


def comparison_data(problem_statement):
    """Check a saved multiple-solution report before drawing any comparison.

    This verifies timeline structure and utility, not all scheduling constraints.
    The alternative has event starts only; its resource levels are not saved.
    """
    solution = problem_statement.get("solution", {})
    report = solution.get("uniqueness", {}) if isinstance(solution, dict) else {}
    if not isinstance(report, dict) or report.get("status") != "multiple":
        return None

    try:
        if solution.get("status") != "optimal":
            raise ValueError("multiple solutions require a saved optimal primary solution")
        horizon = problem_statement.get("simulation_duration")
        if not isinstance(horizon, int) or isinstance(horizon, bool) or horizon < 0:
            raise ValueError("problem has an invalid simulation_duration")
        primary = solution.get("event_timeline")
        alternative = report.get("alternative_event_timeline")
        for label, timeline in (("primary", primary), ("alternative", alternative)):
            if not isinstance(timeline, dict):
                raise ValueError("no %s event timeline found" % label)
            duration = timeline.get("simulation_duration")
            if (not isinstance(duration, int) or isinstance(duration, bool) or
                    duration != horizon):
                raise ValueError("%s timeline horizon differs from the problem" % label)
        dictionary = problem_statement.get("event_dictionary")
        events = dictionary.get("events") if isinstance(dictionary, dict) else None
        if not isinstance(events, list) or any(not isinstance(event, dict) for event in events):
            raise ValueError("event_dictionary.events must be an array of event objects")

        primary_series = objective_series(problem_statement)
        alternative_series = objective_series({
            **problem_statement,
            "solution": {**solution, "event_timeline": alternative},
        })
        primary_starts = {(eid, time) for time, ids in enumerate(primary["starts"]) for eid in ids}
        alternative_starts = {(eid, time) for time, ids in enumerate(alternative["starts"]) for eid in ids}
        if primary_starts == alternative_starts:
            raise ValueError("alternative has the same event starts as the primary solution")
    except ValueError as error:
        raise SystemExit("Cannot compare multiple solutions: %s" % error) from error

    return {
        "horizon": horizon,
        "primary_starts": primary_starts,
        "alternative_starts": alternative_starts,
        "primary_series": primary_series,
        "alternative_series": alternative_series,
    }


# Consistent across the event comparison and objective overlay.
COMMON_COLOR = "#9aa0a6"
PRIMARY_COLOR = "#c66b2b"
ALTERNATIVE_COLOR = "#13877e"

# ---------------------------------------------------------------------
# Resource plotting (right-continuous step)
# ---------------------------------------------------------------------

def plot_resources(problem_dir, resource_ids):
    ic = load_problem_statement(problem_dir)
    comparison = comparison_data(ic)
    rt = load_resource_timeline(problem_dir)

    T = int(rt.get("simulation_duration", 0))
    levels_obj = rt.get("levels", {})
    labels = build_resource_labels(ic)

    # Determine which resources to plot
    all_ids = sorted(int(k) for k in levels_obj.keys())
    if resource_ids:
        ids_to_plot = [rid for rid in resource_ids if str(rid) in levels_obj]
    else:
        ids_to_plot = all_ids

    if not ids_to_plot:
        print("No matching resources to plot.")
        return

    fig, ax = plt.subplots(figsize=(10, 5))
    colors = plot_colors()

    for rid in ids_to_plot:
        vec = levels_obj[str(rid)]
        if len(vec) != T + 2:
            print(
                "Warning: resource %d has length %d != T+2 (%d)"
                % (rid, len(vec), T + 2)
            )
            continue
        label = labels.get(rid, str(rid))

        # Grab ONE color for this resource and reuse it
        color = next(colors)

        # Right-continuous step:
        #   - closed at t=0 with value vec[0]
        #   - for each i>=1, segment (i-1, i] is at vec[i],
        #       open at left, closed at right
        first_segment = True
        for i in range(1, T + 1):
            if first_segment:
                ax.plot(
                    [i - 1, i],
                    [vec[i], vec[i]],
                    linestyle="-",
                    marker="",
                    label=label,
                    color=color,
                )
                first_segment = False
            else:
                ax.plot(
                    [i - 1, i],
                    [vec[i], vec[i]],
                    linestyle="-",
                    marker="",
                    label="_nolegend_",
                    color=color,
                )

        # markers
        closed_x = [0] + list(range(1, T)) + [T]
        closed_y = [vec[0]] + [vec[i] for i in range(1, T)] + [vec[T + 1]]

        open_x = [i - 1 for i in range(1, T + 1)]
        open_y = [vec[i] for i in range(1, T + 1)]

        # Add the "pre-terminal" open circle at x=T
        open_x.append(T)
        open_y.append(vec[T])

        ax.scatter(closed_x, closed_y, s=20, color=color)
        ax.scatter(open_x, open_y, s=20, facecolors="none", edgecolors=color)

    ax.set_xlim(0, T)
    ax.xaxis.set_major_locator(MaxNLocator(integer=True))
    ax.set_xlabel("time step")
    ax.set_ylabel("resource level")
    set_plot_title(ax, "Resource Timeline (primary solution only)" if comparison else "Resource Timeline", ic)

    ax.grid(True, axis="x", linestyle=":", linewidth=0.5)
    ax.grid(True, axis="y", linestyle=":", linewidth=0.5)

    ax.legend(loc="best", fontsize="small")
    fit_timeline_width(fig, bottom=0.12, top=0.9)
    plt.show()
    return fig


# ---------------------------------------------------------------------
# Event plotting (Gantt-style, with per-event filtering)
# ---------------------------------------------------------------------

def plot_event_comparison(problem_statement, comparison, event_ids):
    names, durations, _utilities = build_event_metadata(problem_statement)
    primary = comparison["primary_starts"]
    alternative = comparison["alternative_starts"]
    available = {eid for eid, _time in primary | alternative}
    selected = ([eid for eid in dict.fromkeys(event_ids) if eid in available]
                if event_ids else sorted(available))
    if not selected:
        print("No matching events to plot.")
        return

    primary = {start for start in primary if start[0] in selected}
    alternative = {start for start in alternative if start[0] in selected}
    common = primary & alternative
    labels = [textwrap.fill(names[eid], width=40, break_on_hyphens=False) for eid in selected]
    line_count = max(label.count("\n") + 1 for label in labels)
    height = max(6, len(selected) * max(0.6, 0.4 * line_count) + 2.4)
    fig, axes = plt.subplots(2, 1, figsize=(11, height), sharex=True, sharey=True)
    title = "Event Timeline — Multiple Optimal Schedules"
    if event_ids:
        title += " (selected events)"
    fig.suptitle(title, fontsize=12, y=0.975)
    fig.legend(handles=[
        Patch(facecolor=COMMON_COLOR, label="Same event and start in both"),
        Patch(facecolor=PRIMARY_COLOR, label="Primary only"),
        Patch(facecolor=ALTERNATIVE_COLOR, label="Alternative only"),
        Line2D([], [], color="black", marker="D", linestyle="none", markersize=5,
               label="Zero duration"),
    ], loc="upper center", bbox_to_anchor=(0.5, 0.935), ncol=4, frameon=False, fontsize=9)

    for ax, starts, color, label in zip(
            axes, (primary, alternative), (PRIMARY_COLOR, ALTERNATIVE_COLOR), ("Primary", "Alternative")):
        for y, eid in enumerate(selected):
            for group, facecolor in ((common, COMMON_COLOR), (starts - common, color)):
                times = sorted(time for event, time in group if event == eid)
                if not times:
                    continue
                if durations[eid] > 0:
                    ax.broken_barh([(time, durations[eid]) for time in times], (y - 0.35, 0.7),
                                   facecolors=facecolor, edgecolors="black", linewidth=0.3)
                else:
                    ax.scatter(times, [y] * len(times), marker="D", s=40,
                               color=facecolor, edgecolors="black", linewidths=0.3,
                               zorder=3, clip_on=False)
        ax.set_yticks(range(len(selected)))
        ax.set_yticklabels(labels)
        ax.set_ylim(-0.5, len(selected) - 0.5)
        ax.set_ylabel("events", labelpad=12)
        ax.set_title("%s: %d starts — %d shared, %d only here" %
                     (label, len(starts), len(common), len(starts - common)), fontsize=10)
        ax.set_axisbelow(True)
        ax.grid(True, axis="x", linestyle=":", linewidth=0.5)
    horizon = comparison["horizon"]
    axes[-1].set_xlim(0, horizon) if horizon else axes[-1].set_xlim(-0.25, 0.25)
    axes[-1].xaxis.set_major_locator(MaxNLocator(integer=True))
    axes[-1].set_xlabel("time step")

    fit_timeline_width(fig, bottom=0.10, top=0.81, hspace=0.40)
    plt.show()
    return fig


def plot_events(problem_dir, event_ids):
    ic = load_problem_statement(problem_dir)
    comparison = comparison_data(ic)
    if comparison:
        return plot_event_comparison(ic, comparison, event_ids)
    et = load_event_timeline(problem_dir)

    T = int(et.get("simulation_duration", 0))
    starts = et.get("starts", [])

    names, durations, _utilities = build_event_metadata(ic)

    # Build spans per event id: spans[eid] -> list of (start, duration)
    spans = {}
    for t, ids in enumerate(starts):
        for eid in ids:
            eid = int(eid)
            dur = durations.get(eid, 1)
            spans.setdefault(eid, []).append((t, dur))

    if not spans:
        print("No events to plot.")
        return

    all_event_ids = sorted(spans.keys())
    if event_ids:
        selected_ids = [eid for eid in event_ids if eid in spans]
    else:
        selected_ids = all_event_ids

    if not selected_ids:
        print("No matching events to plot.")
        return

    fig, ax = plt.subplots(figsize=(10, 5))

    # One compact row per event
    height = 0.8
    y_positions = list(range(len(selected_ids)))
    colors = plot_colors()

    for y, eid in zip(y_positions, selected_ids):
        bars = spans[eid]
        color = next(colors)
        # Draw bars with a thin edge so back-to-back events are visible.
        running = [(start, duration) for start, duration in bars if duration > 0]
        if running:
            ax.broken_barh(
                running,
                (y - height / 2.0, height),
                facecolors=color,
                edgecolors="black",
                linewidth=0.3,
            )
        instants = [start for start, duration in bars if duration == 0]
        if instants:
            ax.scatter(instants, [y] * len(instants), marker="D", s=40,
                       color=color, edgecolors="black", linewidths=0.3,
                       zorder=3, clip_on=False)

    # Axes and labels
    ax.set_xlim(0, T)
    ax.set_ylim(-0.5, len(selected_ids) - 0.5)
    ax.xaxis.set_major_locator(MaxNLocator(integer=True))
    ax.set_xlabel("time step")
    ax.set_ylabel("events", labelpad=12)
    set_plot_title(ax, "Event Timeline", ic)

    ax.set_yticks(y_positions)
    ax.set_yticklabels([names.get(eid, str(eid)) for eid in selected_ids])

    ax.grid(True, axis="x", linestyle=":", linewidth=0.5)

    fit_timeline_width(fig, bottom=0.12, top=0.9)
    plt.show()
    return fig

# ---------------------------------------------------------------------
# Objective-score plotting (utility credited at each start)
# ---------------------------------------------------------------------

def plot_objective_comparison(problem_statement, comparison):
    fig, ax = plt.subplots(figsize=(10, 4))
    horizon = comparison["horizon"]
    handles = []
    for cumulative, label, color, style, marker, size in (
            (comparison["primary_series"], "Primary", PRIMARY_COLOR, "-", "o", 32),
            (comparison["alternative_series"], "Alternative", ALTERNATIVE_COLOR, "--", "D", 18)):
        for time in range(horizon):
            ax.plot([time, time + 1], [cumulative[time]] * 2, color=color, linestyle=style)
        ax.scatter(range(horizon + 1), cumulative, color=color, marker=marker, s=size, clip_on=False)
        ax.scatter(range(1, horizon + 1), cumulative[:-1], facecolors="none", edgecolors=color,
                   marker=marker, s=size, clip_on=False)
        handles.append(Line2D([], [], color=color, linestyle=style, marker=marker, label=label))
    ax.set_xlim(0, horizon) if horizon else ax.set_xlim(-0.25, 0.25)
    ax.xaxis.set_major_locator(MaxNLocator(integer=True))
    ax.set_xlabel("time step")
    ax.set_ylabel("objective score")
    set_plot_title(ax, "Objective Score vs Time — Multiple Optimal Schedules (credited at start)",
                   problem_statement)
    ax.grid(True, axis="both", linestyle=":", linewidth=0.5)
    ax.legend(handles=handles, loc="best", fontsize="small")
    adjust_plot_margins(fig, problem_statement)
    plt.show()
    return fig


def plot_objective(problem_dir):
    ic = load_problem_statement(problem_dir)
    comparison = comparison_data(ic)
    if comparison:
        return plot_objective_comparison(ic, comparison)
    try:
        cumulative = objective_series(ic)
    except ValueError as error:
        raise SystemExit("Cannot plot objective: %s" % error) from error
    T = len(cumulative) - 1

    fig, ax = plt.subplots(figsize=(10, 4))

    # Single consistent color for objective
    color = next(plot_colors())

    # Right-continuous step:
    #   - segment [i, i+1) uses cumulative[i]
    #   - closed at left, open at right, final T closed
    for i in range(0, T):
        ax.plot(
            [i, i + 1],
            [cumulative[i], cumulative[i]],
            linestyle="-",
            marker="",
            color=color,
        )

    closed_x = list(range(0, T + 1))
    closed_y = [cumulative[i] for i in range(0, T + 1)]
    open_x = [i + 1 for i in range(0, T)]
    open_y = [cumulative[i] for i in range(0, T)]

    ax.scatter(closed_x, closed_y, s=20, color=color)
    ax.scatter(open_x, open_y, s=20, facecolors="none", edgecolors=color)

    ax.set_xlim(0, T) if T > 0 else ax.set_xlim(-0.25, 0.25)
    ax.xaxis.set_major_locator(MaxNLocator(integer=True))
    ax.set_xlabel("time step")
    ax.set_ylabel("objective score")
    set_plot_title(ax, "Objective Score vs Time (credited at start)", ic)

    ax.grid(True, axis="x", linestyle=":", linewidth=0.5)
    ax.grid(True, axis="y", linestyle=":", linewidth=0.5)

    adjust_plot_margins(fig, ic)
    plt.show()
    return fig


# ---------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Visualize ORCAS resource and event timelines (SONAR)."
    )
    parser.add_argument(
        "problem_dir",
        help=(
            "Problem directory with problem_statement.json "
            "(containing solution.resource_timeline and solution.event_timeline)."
        ),
    )
    parser.add_argument(
        "--resources",
        nargs="*",
        metavar="RES_ID",
        type=int,
        help=(
            "Plot resource timeline(s) by id. "
            "If no ids are given, plots all resources."
        ),
    )
    parser.add_argument(
        "--events",
        nargs="*",
        metavar="EVT_ID",
        type=int,
        help=(
            "Plot event timeline. "
            "If no ids are given, plots all events."
        ),
    )
    parser.add_argument(
        "--objective",
        action="store_true",
        help="Plot cumulative objective score vs time.",
    )

    args = parser.parse_args()
    problem_dir = Path(args.problem_dir)

    did_anything = False

    if args.resources is not None:
        plot_resources(problem_dir, args.resources)
        did_anything = True

    if args.events is not None:
        plot_events(problem_dir, args.events)
        did_anything = True

    if args.objective:
        plot_objective(problem_dir)
        did_anything = True

    # Default: if no flags, show everything
    if not did_anything:
        plot_resources(problem_dir, resource_ids=None)
        plot_events(problem_dir, event_ids=None)
        plot_objective(problem_dir)


if __name__ == "__main__":
    main()
