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
import json
from pathlib import Path

import matplotlib.pyplot as plt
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

# ---------------------------------------------------------------------
# Resource plotting (right-continuous step)
# ---------------------------------------------------------------------

def plot_resources(problem_dir, resource_ids):
    ic = load_problem_statement(problem_dir)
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
        color = next(ax._get_lines.prop_cycler)["color"]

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
    ax.set_title("Resource Timeline")

    ax.grid(True, axis="x", linestyle=":", linewidth=0.5)
    ax.grid(True, axis="y", linestyle=":", linewidth=0.5)

    ax.legend(loc="best", fontsize="small")
   # Use fixed subplot margins so this window lines up with event/objective plots
    fig.subplots_adjust(left=0.10, right=0.98, bottom=0.12, top=0.9)
    plt.show()


# ---------------------------------------------------------------------
# Event plotting (Gantt-style, with per-event filtering)
# ---------------------------------------------------------------------

def plot_events(problem_dir, event_ids):
    ic = load_problem_statement(problem_dir)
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

    for y, eid in zip(y_positions, selected_ids):
        bars = spans[eid]
        # Draw bars with a thin edge so back-to-back events are visible.
        ax.broken_barh(
            bars,
            (y - height / 2.0, height),
            edgecolors="black",
            linewidth=0.3,
        )

    # Axes and labels
    ax.set_xlim(0, T)
    ax.set_ylim(-0.5, len(selected_ids) - 0.5)
    ax.xaxis.set_major_locator(MaxNLocator(integer=True))
    ax.set_xlabel("time step")
    ax.set_ylabel("events", labelpad=12)
    ax.set_title("Event Timeline")

    ax.set_yticks(y_positions)
    ax.set_yticklabels([names.get(eid, str(eid)) for eid in selected_ids])

    ax.grid(True, axis="x", linestyle=":", linewidth=0.5)

    # Keep some room for labels, but do not waste the left third on them.
    fig.subplots_adjust(left=0.10, right=0.98, bottom=0.12, top=0.9)
    plt.show()

# ---------------------------------------------------------------------
# Objective-score plotting (left-continuous step)
# ---------------------------------------------------------------------

def plot_objective(problem_dir):
    ic = load_problem_statement(problem_dir)
    et = load_event_timeline(problem_dir)

    T = int(et.get("simulation_duration", 0))
    starts = et.get("starts", [])

    if T <= 0 or not starts:
        print("Nothing to plot for objective (empty timeline).")
        return

    _names, durations, utilities = build_event_metadata(ic)

    expected_len = T + 1
    if len(starts) != expected_len:
        print(
            "Warning: starts length %d != simulation_duration+1 %d"
            % (len(starts), expected_len)
        )

    # Use whatever data we actually have, but never read past index T.
    max_t = min(T, len(starts) - 1) if starts else -1

    # increments[t] = total utility awarded at boundary t
    increments = [0] * (T + 1)

    for t in range(0, max_t + 1):
        ids = starts[t]
        for eid in ids:
            eid = int(eid)
            dur = durations.get(eid)
            util = utilities.get(eid, 0)

            if dur is None:
                print("Warning: unknown event id %d in objective plot; skipping" % eid)
                continue

            # Only duration-0 events are valid at the final boundary slot.
            if t == T and dur != 0:
                print("Warning: non-zero duration event %d scheduled at t==T; skipping" % eid)
                continue

            end_t = t + dur
            if end_t > T:
                end_t = T
            increments[end_t] += util

    # Cumulative objective: credit shows up after event completes
    cumulative = [0] * (T + 1)

    # Handle duration-0 events at t==0 correctly too.
    cumulative[0] = increments[0]
    for t in range(T):
        cumulative[t + 1] = cumulative[t] + increments[t + 1]

    fig, ax = plt.subplots(figsize=(10, 4))

    # Single consistent color for objective
    color = next(ax._get_lines.prop_cycler)["color"]

    # Left-continuous step:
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

    ax.set_xlim(0, T)
    ax.xaxis.set_major_locator(MaxNLocator(integer=True))
    ax.set_xlabel("time step")
    ax.set_ylabel("objective score")
    ax.set_title("Objective Score vs Time")

    ax.grid(True, axis="x", linestyle=":", linewidth=0.5)
    ax.grid(True, axis="y", linestyle=":", linewidth=0.5)

   # Use fixed subplot margins so this window lines up with event/objective plots
    fig.subplots_adjust(left=0.10, right=0.98, bottom=0.12, top=0.9)
    plt.show()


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

