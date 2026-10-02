#!/usr/bin/env python3
# maze_params.py
#
# Generate Wayfinder parameters:
#
# {
#   "grid": { "rows": m, "cols": n },
#   "simulation": {
#     "simulation_duration": T,
#     "starting_cell_number": W_start,
#     "ending_cell_number": W_end
#   },
#   "connected_cells": { "orthogonal": true, "diagonal": false, "allow_self": false },
#   "cell_weight": [ ... length m*n ... ],
#   "excluded_cells": [ ... ],
#   "cell_constraints": [ ... optional ... ]
# }
#
# Maze model:
# - We generate a classic "wall cell" maze on a (2*rooms_r+1) x (2*rooms_c+1) grid.
# - Open cells are corridors/rooms; excluded_cells are walls.
# - We add:
#   * braided loops (extra openings) -> multiple solutions
#   * rectangular rooms (open areas)
#   * "islands" (small wall blocks inside rooms/open areas), while keeping solvable
#
# No third-party deps. ASCII only.

import argparse
import json
import random
import sys
from collections import deque


def die(msg: str) -> None:
    print("error: " + msg, file=sys.stderr)
    sys.exit(1)


def w_of_xy(x: int, y: int, cols: int) -> int:
    return y * cols + x


def xy_of_w(w: int, cols: int) -> tuple[int, int]:
    return (w % cols, w // cols)


def in_bounds(x: int, y: int, rows: int, cols: int) -> bool:
    return 0 <= x < cols and 0 <= y < rows


def neighbors4(x: int, y: int):
    return ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1))


# --------------------------
# Maze generation (rooms-grid)
# --------------------------

def carve_perfect_maze(open_cell: list[list[bool]], rooms_r: int, rooms_c: int, rng: random.Random) -> None:
    """
    open_cell is rows x cols with all False initially (walls).
    We carve a perfect maze in the "room lattice" (rooms_r x rooms_c).
    Each room maps to cell (2*r+1, 2*c+1). Walls between rooms are at +/-1.
    """
    rows = len(open_cell)
    cols = len(open_cell[0])
    if rows != 2 * rooms_r + 1 or cols != 2 * rooms_c + 1:
        die("internal: grid dims do not match rooms dims")

    visited = [[False for _ in range(rooms_c)] for _ in range(rooms_r)]

    def cell_xy(rr: int, cc: int) -> tuple[int, int]:
        return (2 * cc + 1, 2 * rr + 1)

    stack = []
    r0 = rng.randrange(rooms_r)
    c0 = rng.randrange(rooms_c)
    stack.append((r0, c0))
    visited[r0][c0] = True
    x0, y0 = cell_xy(r0, c0)
    open_cell[y0][x0] = True

    while stack:
        r, c = stack[-1]
        dirs = []
        if r > 0 and not visited[r - 1][c]:
            dirs.append((-1, 0))
        if r + 1 < rooms_r and not visited[r + 1][c]:
            dirs.append((1, 0))
        if c > 0 and not visited[r][c - 1]:
            dirs.append((0, -1))
        if c + 1 < rooms_c and not visited[r][c + 1]:
            dirs.append((0, 1))

        if not dirs:
            stack.pop()
            continue

        dr, dc = rng.choice(dirs)
        r2 = r + dr
        c2 = c + dc

        x1, y1 = cell_xy(r, c)
        x2, y2 = cell_xy(r2, c2)

        # carve the wall between (x1,y1) and (x2,y2)
        wx = (x1 + x2) // 2
        wy = (y1 + y2) // 2

        open_cell[y1][x1] = True
        open_cell[wy][wx] = True
        open_cell[y2][x2] = True

        visited[r2][c2] = True
        stack.append((r2, c2))


def braid_maze(open_cell: list[list[bool]], braid_p: float, rng: random.Random) -> None:
    """
    Add loops through corridor-separating walls, preserving lattice corner posts.
    With carved rooms disabled, this keeps every passage one cell wide.
    """
    rows = len(open_cell)
    cols = len(open_cell[0])

    candidates = []
    for y in range(1, rows - 1):
        for x in range(1, cols - 1):
            if open_cell[y][x]:
                continue
            # Keep the corner posts: open only walls between lattice cells.
            # Every 2x2 block then retains a wall when carved rooms are disabled.
            if (x + y) % 2 != 1:
                continue
            # If this wall has open on both sides horizontally or vertically, it's a removable wall.
            if open_cell[y][x - 1] and open_cell[y][x + 1]:
                candidates.append((x, y))
            elif open_cell[y - 1][x] and open_cell[y + 1][x]:
                candidates.append((x, y))

    rng.shuffle(candidates)
    for (x, y) in candidates:
        if rng.random() < braid_p:
            open_cell[y][x] = True


def carve_rooms(open_cell: list[list[bool]],
                room_count: int,
                room_min: int,
                room_max: int,
                rng: random.Random) -> list[tuple[int, int, int, int]]:
    """
    Carve rectangular open areas (rooms) to create large open regions and more alternate routes.
    Returns list of carved rectangles: (x0,y0,x1,y1) inclusive bounds in cell coords.
    """
    rows = len(open_cell)
    cols = len(open_cell[0])

    rects = []
    for _ in range(room_count):
        w = rng.randint(room_min, room_max)
        h = rng.randint(room_min, room_max)

        # keep inside border
        x0 = rng.randint(1, max(1, cols - 2 - w))
        y0 = rng.randint(1, max(1, rows - 2 - h))
        x1 = min(cols - 2, x0 + w)
        y1 = min(rows - 2, y0 + h)

        for y in range(y0, y1 + 1):
            for x in range(x0, x1 + 1):
                open_cell[y][x] = True

        rects.append((x0, y0, x1, y1))
    return rects


def add_islands(open_cell: list[list[bool]],
                rects: list[tuple[int, int, int, int]],
                island_count: int,
                island_size: int,
                rng: random.Random,
                start: tuple[int, int] | None,
                end: tuple[int, int] | None) -> None:
    """
    Add small wall blocks ("islands") inside rooms/open regions while keeping solvable.
    We attempt placements and keep them only if start->end remains connected.
    """
    if island_count <= 0:
        return
    rows = len(open_cell)
    cols = len(open_cell[0])

    # if no rooms, allow islands anywhere interior
    def pick_anchor():
        if rects:
            x0, y0, x1, y1 = rng.choice(rects)
            ax = rng.randint(x0, x1)
            ay = rng.randint(y0, y1)
            return ax, ay
        return rng.randint(1, cols - 2), rng.randint(1, rows - 2)

    for _ in range(island_count):
        ax, ay = pick_anchor()

        # island is a square of walls of side island_size (>=1)
        s = max(1, island_size)
        x0 = max(1, min(cols - 2, ax))
        y0 = max(1, min(rows - 2, ay))
        x1 = min(cols - 2, x0 + s - 1)
        y1 = min(rows - 2, y0 + s - 1)

        # do not cover start/end if provided
        if start is not None:
            sx, sy = start
            if x0 <= sx <= x1 and y0 <= sy <= y1:
                continue
        if end is not None:
            ex, ey = end
            if x0 <= ex <= x1 and y0 <= ey <= y1:
                continue

        # apply tentatively
        changed = []
        for y in range(y0, y1 + 1):
            for x in range(x0, x1 + 1):
                if open_cell[y][x]:
                    open_cell[y][x] = False
                    changed.append((x, y))

        if not changed:
            continue

        # keep only if connectivity preserved
        if start is not None and end is not None:
            if not is_connected(open_cell, start, end):
                # revert
                for (x, y) in changed:
                    open_cell[y][x] = True


# --------------------------
# Graph utilities
# --------------------------

def is_connected(open_cell: list[list[bool]], start: tuple[int, int], end: tuple[int, int]) -> bool:
    rows = len(open_cell)
    cols = len(open_cell[0])
    sx, sy = start
    ex, ey = end
    if not in_bounds(sx, sy, rows, cols) or not in_bounds(ex, ey, rows, cols):
        return False
    if not open_cell[sy][sx] or not open_cell[ey][ex]:
        return False

    q = deque()
    q.append((sx, sy))
    seen = set([(sx, sy)])

    while q:
        x, y = q.popleft()
        if (x, y) == (ex, ey):
            return True
        for nx, ny in neighbors4(x, y):
            if not in_bounds(nx, ny, rows, cols):
                continue
            if not open_cell[ny][nx]:
                continue
            if (nx, ny) in seen:
                continue
            seen.add((nx, ny))
            q.append((nx, ny))
    return False


def bfs_farthest(open_cell: list[list[bool]], start: tuple[int, int]) -> tuple[tuple[int, int], dict[tuple[int, int], tuple[int, int] | None], dict[tuple[int, int], int]]:
    rows = len(open_cell)
    cols = len(open_cell[0])
    sx, sy = start
    if not open_cell[sy][sx]:
        die("internal: bfs start is not open")

    q = deque([start])
    parent = {start: None}
    dist = {start: 0}
    far = start

    while q:
        x, y = q.popleft()
        if dist[(x, y)] > dist[far]:
            far = (x, y)
        for nx, ny in neighbors4(x, y):
            if not in_bounds(nx, ny, rows, cols):
                continue
            if not open_cell[ny][nx]:
                continue
            if (nx, ny) in dist:
                continue
            parent[(nx, ny)] = (x, y)
            dist[(nx, ny)] = dist[(x, y)] + 1
            q.append((nx, ny))

    return far, parent, dist


def reconstruct_path(parent: dict[tuple[int, int], tuple[int, int] | None],
                     end: tuple[int, int]) -> list[tuple[int, int]]:
    path = []
    cur = end
    while cur is not None:
        path.append(cur)
        cur = parent.get(cur, None)
    path.reverse()
    return path


def build_adj(open_cell: list[list[bool]]) -> tuple[list[int], dict[int, int], list[list[int]]]:
    """
    Build graph on open cells with 4-neighbor edges.
    Returns:
      - verts: list of w ids
      - w_to_i: mapping w -> index
      - adj: adjacency list by index
    """
    rows = len(open_cell)
    cols = len(open_cell[0])

    verts = []
    w_to_i = {}
    for y in range(rows):
        for x in range(cols):
            if open_cell[y][x]:
                w = w_of_xy(x, y, cols)
                w_to_i[w] = len(verts)
                verts.append(w)

    adj = [[] for _ in range(len(verts))]
    for w in verts:
        i = w_to_i[w]
        x, y = xy_of_w(w, cols)
        for nx, ny in neighbors4(x, y):
            if not in_bounds(nx, ny, rows, cols):
                continue
            if not open_cell[ny][nx]:
                continue
            w2 = w_of_xy(nx, ny, cols)
            j = w_to_i[w2]
            adj[i].append(j)
    return verts, w_to_i, adj


def bridges_tarjan(adj: list[list[int]]) -> set[tuple[int, int]]:
    """
    Tarjan bridge-finding on an undirected graph given adjacency list.
    Returns set of bridges as normalized (min(u,v), max(u,v)) pairs of vertex indices.
    """
    sys.setrecursionlimit(max(1000000, 10 * len(adj) + 1000))

    n = len(adj)
    tin = [-1] * n
    low = [0] * n
    timer = 0
    bridges = set()

    def dfs(v: int, p: int) -> None:
        nonlocal timer
        tin[v] = timer
        low[v] = timer
        timer += 1
        for to in adj[v]:
            if to == p:
                continue
            if tin[to] != -1:
                low[v] = min(low[v], tin[to])
            else:
                dfs(to, v)
                low[v] = min(low[v], low[to])
                if low[to] > tin[v]:
                    a, b = (v, to) if v < to else (to, v)
                    bridges.add((a, b))

    for v in range(n):
        if tin[v] == -1:
            dfs(v, -1)

    return bridges


def path_has_cycle_edge(open_cell: list[list[bool]], start: tuple[int, int], end: tuple[int, int]) -> bool:
    """
    We guarantee "multiple solutions" by ensuring at least one edge on a found start->end path
    is NOT a bridge (i.e., it lies on a cycle), implying an alternate route exists.
    """
    # Find a path (BFS tree)
    end2, parent, dist = bfs_farthest(open_cell, start)
    if end2 != end:
        # We need parent/dist for this specific end; run BFS to end explicitly
        q = deque([start])
        parent = {start: None}
        dist = {start: 0}
        rows = len(open_cell)
        cols = len(open_cell[0])
        while q:
            x, y = q.popleft()
            if (x, y) == end:
                break
            for nx, ny in neighbors4(x, y):
                if not in_bounds(nx, ny, rows, cols):
                    continue
                if not open_cell[ny][nx]:
                    continue
                if (nx, ny) in dist:
                    continue
                parent[(nx, ny)] = (x, y)
                dist[(nx, ny)] = dist[(x, y)] + 1
                q.append((nx, ny))

    if end not in parent:
        return False

    path = reconstruct_path(parent, end)
    if len(path) < 2:
        return False

    verts, w_to_i, adj = build_adj(open_cell)
    br = bridges_tarjan(adj)

    # check if any path edge is NOT a bridge
    cols = len(open_cell[0])
    for a, b in zip(path, path[1:]):
        wa = w_of_xy(a[0], a[1], cols)
        wb = w_of_xy(b[0], b[1], cols)
        ia = w_to_i.get(wa, None)
        ib = w_to_i.get(wb, None)
        if ia is None or ib is None:
            continue
        u, v = (ia, ib) if ia < ib else (ib, ia)
        if (u, v) not in br:
            return True
    return False


# --------------------------
# Start/end selection
# --------------------------

def pick_start(open_cell: list[list[bool]], rng: random.Random) -> tuple[int, int]:
    """
    Prefer an open cell near the upper-left interior. If not available, pick any open.
    """
    rows = len(open_cell)
    cols = len(open_cell[0])

    # Try a few deterministic-ish candidates
    candidates = [(1, 1), (1, rows - 2), (cols - 2, 1), (cols - 2, rows - 2)]
    rng.shuffle(candidates)
    for x, y in candidates:
        if in_bounds(x, y, rows, cols) and open_cell[y][x]:
            return (x, y)

    # Fallback: random open
    opens = [(x, y) for y in range(rows) for x in range(cols) if open_cell[y][x]]
    if not opens:
        die("no open cells in maze")
    return rng.choice(opens)


def pick_end_far(open_cell: list[list[bool]], start: tuple[int, int]) -> tuple[int, int]:
    far, parent, dist = bfs_farthest(open_cell, start)
    return far


# --------------------------
# Output Wayfinder parameters
# --------------------------

def build_params_json(open_cell: list[list[bool]],
                      duration: int,
                      start_xy: tuple[int, int],
                      end_xy: tuple[int, int],
                      goal_reward: int) -> dict:
    rows = len(open_cell)
    cols = len(open_cell[0])

    excluded = []
    cell_weight = [0] * (rows * cols)
    #cell_weight = [-1] * (rows * cols)

    for y in range(rows):
        for x in range(cols):
            if not open_cell[y][x]:
                excluded.append(w_of_xy(x, y, cols))

    start_w = w_of_xy(start_xy[0], start_xy[1], cols)
    end_w = w_of_xy(end_xy[0], end_xy[1], cols)

    # Put reward at end cell by default (helps solvers prefer reaching it).
    if goal_reward != 0:
        cell_weight[end_w] = int(goal_reward)

    out = {
        "grid": {"rows": rows, "cols": cols},
        "simulation": {
            "simulation_duration": int(duration),
            "starting_cell_number": int(start_w),
            "ending_cell_number": int(end_w),
        },
        "connected_cells": {
            "orthogonal": True,
            "diagonal": False,
            "allow_self": False,
        },
        "cell_weight": cell_weight,
        "excluded_cells": excluded,
        # "cell_constraints": [ ... ]  # omitted unless you add constraints
    }
    return out


def auto_duration(open_cell: list[list[bool]], start: tuple[int, int], end: tuple[int, int]) -> int:
    # A decent default: shortest_path_len * 3 (gives slack for non-shortest solutions),
    # with a floor so tiny mazes still have time.
    rows = len(open_cell)
    cols = len(open_cell[0])
    q = deque([start])
    dist = {start: 0}
    while q:
        x, y = q.popleft()
        if (x, y) == end:
            break
        for nx, ny in neighbors4(x, y):
            if not in_bounds(nx, ny, rows, cols):
                continue
            if not open_cell[ny][nx]:
                continue
            if (nx, ny) in dist:
                continue
            dist[(nx, ny)] = dist[(x, y)] + 1
            q.append((nx, ny))
    sp = dist.get(end, None)
    if sp is None:
        return max(50, rows * cols // 4)
    return max(50, 3 * (sp + 1))


def generate_maze_params(rooms_r: int,
                         rooms_c: int,
                         seed: int,
                         braid_p: float,
                         room_count: int,
                         room_min: int,
                         room_max: int,
                         island_count: int,
                         island_size: int,
                         goal_reward: int,
                         duration: int | None,
                         max_tries: int) -> dict:
    if rooms_r <= 0 or rooms_c <= 0:
        die("rooms rows/cols must be > 0")
    if braid_p < 0.0 or braid_p > 1.0:
        die("braid must be in [0,1]")
    if room_min < 1 or room_max < room_min:
        die("room_min must be >=1 and room_max >= room_min")
    if max_tries < 1:
        die("max_tries must be >=1")

    rng = random.Random(seed)

    rows = 2 * rooms_r + 1
    cols = 2 * rooms_c + 1

    for attempt in range(max_tries):
        open_cell = [[False for _ in range(cols)] for _ in range(rows)]

        # Border stays walls by default; the algorithm carves interior.
        carve_perfect_maze(open_cell, rooms_r, rooms_c, rng)

        # Rooms then braid (both add alternate routes)
        rects = carve_rooms(open_cell, room_count, room_min, room_max, rng)
        braid_maze(open_cell, braid_p, rng)

        # Start/end after rooms/braid
        start_xy = pick_start(open_cell, rng)
        end_xy = pick_end_far(open_cell, start_xy)

        # Islands (obstacles) but do not break solvability
        add_islands(open_cell, rects, island_count, island_size, rng, start_xy, end_xy)

        # Ensure solvable
        if not is_connected(open_cell, start_xy, end_xy):
            continue

        # Ensure "multiple solutions" (at least one cycle edge on start->end path)
        if not path_has_cycle_edge(open_cell, start_xy, end_xy):
            # Try again with a different random stream progression
            continue

        T = duration if duration is not None else auto_duration(open_cell, start_xy, end_xy)
        return build_params_json(open_cell, T, start_xy, end_xy, goal_reward)

    die("failed to generate a multi-solution maze after %d attempts; increase braid/rooms or max_tries" % max_tries)
    return {}


def main() -> None:
    ap = argparse.ArgumentParser(description="Generate Wayfinder maze parameters (start/end/excluded_cells).")
    ap.add_argument("--rooms-rows", type=int, default=10, help="maze rooms rows (final rows = 2*r + 1)")
    ap.add_argument("--rooms-cols", type=int, default=20, help="maze rooms cols (final cols = 2*c + 1)")
    ap.add_argument("--seed", type=int, default=1, help="PRNG seed")
    ap.add_argument("--braid", type=float, default=0.18, help="probability to remove extra walls (loops) [0..1]")
    ap.add_argument("--room-count", type=int, default=0, help="number of rectangular rooms to carve (widens passages; default 0)")
    ap.add_argument("--room-min", type=int, default=2, help="min room size in cells")
    ap.add_argument("--room-max", type=int, default=5, help="max room size in cells")
    ap.add_argument("--island-count", type=int, default=0, help="number of wall-islands to add (default 0)")
    ap.add_argument("--island-size", type=int, default=2, help="island block side length (>=1)")
    ap.add_argument("--goal-reward", type=int, default=100, help="cell_weight added at ending cell (0 disables)")
    ap.add_argument("--duration", type=int, default=0, help="simulation duration (0 => auto)")
    ap.add_argument("--max-tries", type=int, default=200, help="max attempts to ensure multi-solution start->end")
    args = ap.parse_args()

    params = generate_maze_params(
        rooms_r=args.rooms_rows,
        rooms_c=args.rooms_cols,
        seed=args.seed,
        braid_p=args.braid,
        room_count=args.room_count,
        room_min=args.room_min,
        room_max=args.room_max,
        island_count=args.island_count,
        island_size=args.island_size,
        goal_reward=args.goal_reward,
        duration=(None if args.duration == 0 else args.duration),
        max_tries=args.max_tries,
    )

    json.dump(params, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
