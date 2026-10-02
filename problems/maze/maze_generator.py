#!/usr/bin/env python3
"""Generate Wayfinder parameters for a maze with one-cell-wide passages.

Rows and columns count actual grid cells, including the outer wall.
Loops are on by default; --no-loops produces a tree maze with dead ends.
"""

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
# Maze generation (passage lattice)
# --------------------------

def carve_perfect_maze(open_cell: list[list[bool]], lattice_rows: int, lattice_cols: int, rng: random.Random) -> None:
    """
    open_cell is rows x cols with all False initially (walls).
    Carve a tree through passage centers at (2*c+1, 2*r+1).
    Adjacent centers are separated by one wall cell.
    """
    rows = len(open_cell)
    cols = len(open_cell[0])
    if rows != 2 * lattice_rows + 1 or cols != 2 * lattice_cols + 1:
        die("internal: grid dimensions do not match passage lattice")

    visited = [[False for _ in range(lattice_cols)] for _ in range(lattice_rows)]

    def cell_xy(rr: int, cc: int) -> tuple[int, int]:
        return (2 * cc + 1, 2 * rr + 1)

    stack = []
    r0 = rng.randrange(lattice_rows)
    c0 = rng.randrange(lattice_cols)
    stack.append((r0, c0))
    visited[r0][c0] = True
    x0, y0 = cell_xy(r0, c0)
    open_cell[y0][x0] = True

    while stack:
        r, c = stack[-1]
        dirs = []
        if r > 0 and not visited[r - 1][c]:
            dirs.append((-1, 0))
        if r + 1 < lattice_rows and not visited[r + 1][c]:
            dirs.append((1, 0))
        if c > 0 and not visited[r][c - 1]:
            dirs.append((0, -1))
        if c + 1 < lattice_cols and not visited[r][c + 1]:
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
    Corner posts keep every passage one cell wide.
    """
    rows = len(open_cell)
    cols = len(open_cell[0])

    candidates = []
    for y in range(1, rows - 1):
        for x in range(1, cols - 1):
            if open_cell[y][x]:
                continue
            # Keep the corner posts: open only walls between lattice cells.
            # Every 2x2 block then retains a wall.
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


# --------------------------
# Graph utilities
# --------------------------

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
    Choose one of the four interior corners at random.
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

    for y in range(rows):
        for x in range(cols):
            if not open_cell[y][x]:
                excluded.append(w_of_xy(x, y, cols))

    start_w = w_of_xy(start_xy[0], start_xy[1], cols)
    end_w = w_of_xy(end_xy[0], end_xy[1], cols)

    # Reward each arrival at the required endpoint, including repeat arrivals.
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


def generate_maze_params(rows: int, cols: int, seed: int, loops: bool,
                         goal_reward: int, duration: int | None) -> dict:
    if rows < 5 or cols < 5 or rows % 2 == 0 or cols % 2 == 0:
        die("rows and cols must be odd numbers >= 5 (including border walls)")
    if duration is not None and duration < 1:
        die("duration must be positive, or use 0 for automatic duration")

    rng = random.Random(seed)
    for _ in range(200):
        open_cell = [[False for _ in range(cols)] for _ in range(rows)]
        carve_perfect_maze(open_cell, (rows - 1) // 2, (cols - 1) // 2, rng)
        if loops:
            # The approved loop density; retain all lattice corner posts.
            braid_maze(open_cell, 0.18, rng)

        start_xy = pick_start(open_cell, rng)
        end_xy = pick_end_far(open_cell, start_xy)
        # A cycle elsewhere is insufficient: require an alternative start-to-end route.
        if loops and not path_has_cycle_edge(open_cell, start_xy, end_xy):
            continue

        horizon = duration if duration is not None else auto_duration(open_cell, start_xy, end_xy)
        return build_params_json(open_cell, horizon, start_xy, end_xy, goal_reward)

    die("could not generate alternate routes after 200 attempts; try another seed")
    return {}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--rows", type=int, default=21, help="actual cell rows, odd and >= 5 (default: 21)")
    ap.add_argument("--cols", type=int, default=41, help="actual cell columns, odd and >= 5 (default: 41)")
    ap.add_argument("--seed", type=int, default=1, help="seed for reproducible layouts (default: 1)")
    ap.add_argument("--loops", action=argparse.BooleanOptionalAction, default=True,
                    help="allow alternative routes; --no-loops gives a tree maze (default: on)")
    ap.add_argument("--duration", type=int, default=0, help="simulation duration; 0 chooses automatically (default: 0)")
    ap.add_argument("--goal-reward", type=int, default=100, help="utility per goal arrival, including revisits (default: 100)")
    args = ap.parse_args()
    params = generate_maze_params(args.rows, args.cols, args.seed, args.loops,
                                  args.goal_reward, args.duration or None)
    json.dump(params, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
