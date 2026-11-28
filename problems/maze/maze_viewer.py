#!/usr/bin/env python3
# maze_viewer.py
#
# View Wayfinder parameters, an unsolved problem, or a solved ORCAS maze.
#
# Goals:
# - Follow solver moves via solution.event_timeline.starts.
# - Draw the path center-to-center.
# - Show the FULL grid (walls + open cells), not just "active" cells.
# - Default: with just the input file, pop a window (plt.show()).
# - Optional: save PNG with --out.
#
# Coordinates:
# - Display uses origin at bottom-left (0,0) by default.
# - If your JSON coordinates are y-down (0 at top), pass --y-down to flip.
#
# Inference:
# - cols (n) inferred from cell ids: id == n*y + x.
# - rows (m) inferred as:
#       rows = max_y + 1              if min_y == 0
#       rows = max_y + min_y + 1      if min_y  > 0   (pads missing border rows)
#   If you want it exact, pass --rows/--cols.

import argparse
import json
import re
import sys
from collections import Counter

import matplotlib.pyplot as plt


CELL_NAME_RE = re.compile(r'^Cell\s+(\d+)\s*:\s*\((\d+),\s*(\d+)\)\s*$')
MOVE_NAME_RE = re.compile(r'^Move\s+\((\d+),\s*(\d+)\)\s*->\s*\((\d+),\s*(\d+)\)(?: \((?:reward|no_reward)\))?\s*$')


def die(msg: str) -> None:
    print("error: " + msg, file=sys.stderr)
    sys.exit(1)


def load_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        die("cannot open file: " + path)
    except json.JSONDecodeError as e:
        die("JSON parse failed: " + str(e))


def parse_cells(problem: dict):
    resources = problem.get("resource_dictionary", {}).get("resources", [])
    cells = {}  # cell_id -> (x,y) (as stored in JSON)
    for r in resources:
        name = r.get("name", "")
        m = CELL_NAME_RE.match(name)
        if not m:
            continue
        cid = int(r.get("id"))
        x = int(m.group(2))
        y = int(m.group(3))
        cells[cid] = (x, y)

    if not cells:
        die("no cell resources found (expected names like: 'Cell 81 : (0, 1)')")

    return cells


def infer_cols_from_id_mapping(cells: dict) -> int:
    # Infer n from: id == n*y + x
    candidates = []
    for cid, (x, y) in cells.items():
        if y == 0:
            continue
        num = cid - x
        if num % y != 0:
            continue
        candidates.append(num // y)

    if not candidates:
        die("cannot infer cols n (need at least one cell with y > 0)")

    n = Counter(candidates).most_common(1)[0][0]

    # Validate
    for cid, (x, y) in cells.items():
        if cid != (n * y + x):
            die("cell id mapping inconsistent for id=%d, (x,y)=(%d,%d); expected id=n*y+x with n=%d"
                % (cid, x, y, n))

    return n


def infer_rows_from_coords(cells: dict) -> int:
    ys = [y for (x, y) in cells.values()]
    min_y = min(ys)
    max_y = max(ys)

    # If open cells start at y=1 (common when border walls are excluded),
    # pad one border thickness = min_y on the low side.
    if min_y > 0:
        return max_y + min_y + 1
    return max_y + 1


def find_start_cell(problem: dict, cells: dict):
    init = problem.get("initial_resource_levels", {})
    start_ids = []
    for k, v in init.items():
        try:
            rid = int(k)
        except Exception:
            continue
        if rid in cells and isinstance(v, (int, float)) and v > 0.5:
            start_ids.append(rid)

    if len(start_ids) != 1:
        die("expected exactly 1 starting cell with initial level 1; found %d" % len(start_ids))

    return start_ids[0]


def parameter_layout(parameters: dict, rows_arg, cols_arg):
    """Read exact dimensions and walls directly, without Wayfinder or a solver."""
    rows = parameters['grid'].get('rows')
    cols = parameters['grid'].get('cols')
    if any(type(n) is not int or n <= 0 for n in (rows, cols)):
        die("grid.rows and grid.cols must be positive integers")
    if ((rows_arg is not None and rows_arg != rows)
            or (cols_arg is not None and cols_arg != cols)):
        die("--rows/--cols must match the dimensions in the parameter file")

    walls = parameters.get('excluded_cells', [])
    if not isinstance(walls, list) or any(type(w) is not int or not 0 <= w < rows * cols for w in walls):
        die("excluded_cells must contain integer cell numbers inside the grid")
    walls = set(walls)
    cells = {w: (w % cols, w // cols) for w in range(rows * cols) if w not in walls}

    def endpoint(field):
        w = parameters.get('simulation', {}).get(field)
        if w is None:
            return None
        if type(w) is not int or w not in cells:
            die(field + " must identify an open cell inside the grid")
        return cells[w]

    return rows, cols, cells, endpoint('starting_cell_number'), endpoint('ending_cell_number')


def find_goal_cell(problem: dict, cells: dict):
    # Wayfinder writes an exact final occupancy of 1 for a required endpoint.
    goals = [cells[int(rid)] for rid, value in problem.get('final_resource_levels', {}).items()
             if str(rid).isdigit() and int(rid) in cells
             and isinstance(value, (int, float)) and value == 1]
    return goals[0] if len(goals) == 1 else None


def parse_event_move_from_name(e: dict):
    name = e.get("name", "")
    m = MOVE_NAME_RE.match(name)
    if not m:
        return None
    x0, y0, x1, y1 = map(int, m.groups())
    return (x0, y0), (x1, y1)


def parse_event_move_from_resource_use(e: dict, cells: dict):
    # Occupancy leaves at the start and arrives at the end of generated moves.
    # Inspect the full profiles, including a self-move's [-1, 1] profile.
    ru = e.get("resource_use", {})
    departures = []
    arrivals = []

    for rid_s, arr in ru.items():
        try:
            rid = int(rid_s)
        except (ValueError, TypeError):
            continue
        if rid not in cells:
            continue
        if not isinstance(arr, list) or len(arr) < 1:
            return None
        for delta in arr:
            if delta == -1:
                departures.append(rid)
            elif delta == 1:
                arrivals.append(rid)
            elif delta != 0:
                return None

    if len(departures) != 1 or len(arrivals) != 1:
        return None

    return cells[departures[0]], cells[arrivals[0]]


def build_event_move_map(problem: dict, cells: dict):
    events = problem.get("event_dictionary", {}).get("events", [])
    if not events:
        die("no events found at event_dictionary.events")

    id_to_move = {}  # event_id -> ((x0,y0),(x1,y1)) in JSON coords
    cell_coordinates = set(cells.values())
    for e in events:
        if "id" not in e:
            continue
        eid = int(e["id"])

        named_move = parse_event_move_from_name(e)
        resource_move = parse_event_move_from_resource_use(e, cells)
        cell_profiles = [profile for rid, profile in e.get("resource_use", {}).items()
                         if str(rid).isdigit() and int(rid) in cells]
        if cell_profiles and resource_move is None:
            die("event %d does not describe one unambiguous cell-to-cell move" % eid)
        if named_move is not None and resource_move is not None and named_move != resource_move:
            die("event %d move name disagrees with its cell resource effects" % eid)
        mv = resource_move if resource_move is not None else named_move
        if mv is not None:
            if mv[0] not in cell_coordinates or mv[1] not in cell_coordinates:
                die("event %d move references a cell outside the maze" % eid)
            id_to_move[eid] = mv

    if not id_to_move:
        die("no move events found (expected names like: 'Move (0, 1) -> (1, 1)')")

    return id_to_move


def extract_event_starts(problem: dict):
    sol = problem.get("solution", {})
    starts = sol.get("event_timeline", {}).get("starts", None)
    if starts is None:
        die("no solution.event_timeline.starts found")
    if not isinstance(starts, list):
        die("solution.event_timeline.starts must be a list")
    return starts


def follow_path(starts, id_to_move, start_xy):
    # A single mover can start at most one move at each timestep.
    cur = start_xy
    path = [cur]

    for t, evs in enumerate(starts):
        if not isinstance(evs, list):
            die("solution.event_timeline.starts[%d] is not a list" % t)

        moves = []
        for eid in evs:
            try:
                eid_i = int(eid)
            except (ValueError, TypeError):
                die("solution.event_timeline.starts[%d] contains an invalid event id" % t)
            mv = id_to_move.get(eid_i)
            if mv is not None:
                moves.append((eid_i, mv))

        if len(moves) > 1:
            die("multiple move events at time %d; cannot draw a single path" % t)
        if moves:
            eid, mv = moves[0]
            if mv[0] != cur:
                die("disconnected move event %d at time %d: starts at %s, current cell is %s"
                    % (eid, t, mv[0], cur))
            cur = mv[1]
        path.append(cur)

    return path


def render(problem_path: str,
           out_path: str | None,
           linewidth: float,
           dpi: int,
           draw_grid: bool,
           rows_arg: int | None,
           cols_arg: int | None,
           y_down: bool) -> None:
    problem = load_json(problem_path)
    path_json = None
    if 'grid' in problem:
        rows, cols, cells, start_xy_json, goal_xy_json = parameter_layout(problem, rows_arg, cols_arg)
    else:
        cells = parse_cells(problem)
        cols = cols_arg if cols_arg is not None else infer_cols_from_id_mapping(cells)
        rows = rows_arg if rows_arg is not None else infer_rows_from_coords(cells)
        start_xy_json = cells[find_start_cell(problem, cells)]
        goal_xy_json = find_goal_cell(problem, cells)
        if 'solution' in problem:
            starts = extract_event_starts(problem)
            id_to_move = build_event_move_map(problem, cells)
            path_json = follow_path(starts, id_to_move, start_xy_json)

    if cols <= 0 or rows <= 0:
        die("rows/cols must be > 0")
    if any(not (0 <= x < cols and 0 <= y < rows) for x, y in cells.values()):
        die("rows/cols would crop open cells; increase the dimensions")

    # Map JSON y to display y.
    def y_to_disp(y: int) -> int:
        return (rows - 1 - y) if y_down else y

    # Full grid: 0=wall, 1=open
    grid = [[0 for _ in range(cols)] for _ in range(rows)]
    for (x_json, y_json) in cells.values():
        x = x_json
        y = y_to_disp(y_json)
        if 0 <= x < cols and 0 <= y < rows:
            grid[y][x] = 1

    # Convert to display coords, then center-to-center
    xs = []
    ys = []
    for (x_json, y_json) in path_json or []:
        x = x_json
        y = y_to_disp(y_json)
        xs.append(x + 0.5)
        ys.append(y + 0.5)

    fig_w = max(6.0, cols / 10.0)
    fig_h = max(3.0, fig_w * rows / cols + 0.5)

    fig, ax = plt.subplots(figsize=(fig_w, fig_h), dpi=dpi)

    # extent makes each cell a 1x1 square in data coords.
    ax.imshow(
        grid,
        cmap="gray",
        origin="lower",                 # bottom-left origin in display coords
        interpolation="nearest",
        extent=(0, cols, 0, rows),
        vmin=0,
        vmax=1
    )

    if path_json is not None:
        ax.plot(xs, ys, color="red", linewidth=linewidth,
                solid_capstyle="round", solid_joinstyle="round")

    end_xy_json = goal_xy_json if goal_xy_json is not None else (path_json[-1] if path_json else None)
    for point, color in ((start_xy_json, 'lime'), (end_xy_json, 'cyan')):
        if point is not None:
            ax.plot(point[0] + 0.5, y_to_disp(point[1]) + 0.5,
                    marker='o', markersize=6, color=color)

    ax.set_xlim(0, cols)
    ax.set_ylim(0, rows)
    ax.set_aspect("equal")

    if draw_grid:
        ax.set_xticks(range(0, cols + 1), minor=True)
        ax.set_yticks(range(0, rows + 1), minor=True)
        ax.grid(which="minor", linewidth=0.3)
        ax.set_xticks([])
        ax.set_yticks([])
    else:
        ax.set_xticks([])
        ax.set_yticks([])

    ax.set_title("Maze with solution" if path_json is not None else "Maze (unsolved)")

    fig.tight_layout()

    if out_path is not None:
        fig.savefig(out_path)
        plt.close(fig)
    else:
        plt.show()


def main():
    ap = argparse.ArgumentParser(description="View a maze before or after solving. Green=start, cyan=goal, red=solution path.")
    ap.add_argument("maze_json", help="Wayfinder parameters or an ORCAS problem statement, with or without a solution")
    ap.add_argument("--out", default=None, help="write PNG to this path (default: show window)")
    ap.add_argument("--linewidth", type=float, default=3.5, help="path line thickness (default: 3.5)")
    ap.add_argument("--dpi", type=int, default=150, help="PNG DPI when saving (default: 150)")
    ap.add_argument("--grid", action="store_true", help="draw cell grid lines")
    ap.add_argument("--rows", type=int, default=None, help="force grid rows (m)")
    ap.add_argument("--cols", type=int, default=None, help="force grid cols (n)")
    ap.add_argument("--y-down", action="store_true",
                    help="interpret JSON y as y-down (0 at top) and flip for display")
    args = ap.parse_args()

    render(
        problem_path=args.maze_json,
        out_path=args.out,
        linewidth=args.linewidth,
        dpi=args.dpi,
        draw_grid=args.grid,
        rows_arg=args.rows,
        cols_arg=args.cols,
        y_down=args.y_down,
    )


if __name__ == "__main__":
    main()
