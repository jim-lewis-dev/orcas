#!/usr/bin/env python3
# Real maze generator (1-cell-wide corridors, 1-cell-wide walls) on an m x n grid.
#
# Grid indexing (origin lower-left):
#   W = n*Y + X
#   X = W % n
#   Y = W // n
#
# Output:
#   - JSON object to stdout (machine-readable)
#   - ASCII sanity check to stderr (human-readable)
#
# Constraint:
#   m and n must be odd and >= 3 for 1-wide walls/corridors.

from collections import deque
import json
import random
import sys


def w_of_xy(x, y, n):
    return n * y + x


def xy_of_w(w, n):
    return (w % n, w // n)


def neighbors4_xy(x, y, m, n):
    if x > 0:
        yield (x - 1, y)
    if x + 1 < n:
        yield (x + 1, y)
    if y > 0:
        yield (x, y - 1)
    if y + 1 < m:
        yield (x, y + 1)


def neighbors4_w(w, m, n):
    x, y = xy_of_w(w, n)
    for nx, ny in neighbors4_xy(x, y, m, n):
        yield w_of_xy(nx, ny, n)


def render_ascii(grid, start_w, goal_w, m, n):
    sx, sy = xy_of_w(start_w, n)
    gx, gy = xy_of_w(goal_w, n)

    g2 = [row[:] for row in grid]
    g2[sy][sx] = "S"
    g2[gy][gx] = "E"

    lines = []
    for y in range(m - 1, -1, -1):
        lines.append("".join(g2[y]))
    return "\n".join(lines)


def is_solvable(m, n, start_w, goal_w, walls):
    # BFS finds shortest paths in unweighted graphs. :contentReference[oaicite:1]{index=1}
    if start_w in walls or goal_w in walls:
        return False
    q = deque([start_w])
    seen = {start_w}
    while q:
        w = q.popleft()
        if w == goal_w:
            return True
        for u in neighbors4_w(w, m, n):
            if u in walls or u in seen:
                continue
            seen.add(u)
            q.append(u)
    return False


def generate_perfect_maze_grid(m, n, rng):
    # Enforce the 1-wide wall/corridor invariant.
    if m < 3 or n < 3 or (m % 2) == 0 or (n % 2) == 0:
        raise ValueError("m and n must be odd and >= 3 (example: 21 41)")

    # Rooms are the odd-coordinate cells; walls are even-coordinate cells.
    rooms_m = (m - 1) // 2
    rooms_n = (n - 1) // 2

    # Start with solid walls everywhere.
    grid = [["#" for _ in range(n)] for _ in range(m)]

    def room_to_cell(rx, ry):
        # Room centers live on odd coordinates.
        return (2 * rx + 1, 2 * ry + 1)

    # Carve out all room centers as passages.
    for ry in range(rooms_m):
        for rx in range(rooms_n):
            cx, cy = room_to_cell(rx, ry)
            grid[cy][cx] = "."

    # Randomized DFS / recursive-backtracker to carve a spanning-tree maze. :contentReference[oaicite:2]{index=2}
    visited = [[False for _ in range(rooms_n)] for _ in range(rooms_m)]
    stack = [(0, 0)]
    visited[0][0] = True

    while stack:
        rx, ry = stack[-1]

        cand = []
        if rx > 0 and not visited[ry][rx - 1]:
            cand.append((-1, 0))
        if rx + 1 < rooms_n and not visited[ry][rx + 1]:
            cand.append((1, 0))
        if ry > 0 and not visited[ry - 1][rx]:
            cand.append((0, -1))
        if ry + 1 < rooms_m and not visited[ry + 1][rx]:
            cand.append((0, 1))

        if not cand:
            stack.pop()
            continue

        dx, dy = rng.choice(cand)
        nrx, nry = rx + dx, ry + dy

        # Carve the wall cell between room centers.
        cx, cy = room_to_cell(rx, ry)
        wx, wy = cx + dx, cy + dy
        grid[wy][wx] = "."

        visited[nry][nrx] = True
        stack.append((nrx, nry))

    # Standardized entrance/exit:
    #   start: left boundary at (0,1)
    #   goal : right boundary at (n-1, m-2)
    start_x, start_y = 0, 1
    goal_x, goal_y = n - 1, m - 2

    grid[start_y][start_x] = "."
    grid[goal_y][goal_x] = "."

    # Ensure connected to interior.
    grid[start_y][start_x + 1] = "."
    grid[goal_y][goal_x - 1] = "."

    start_w = w_of_xy(start_x, start_y, n)
    goal_w = w_of_xy(goal_x, goal_y, n)

    walls = set()
    for y in range(m):
        for x in range(n):
            if grid[y][x] == "#":
                walls.add(w_of_xy(x, y, n))

    return {
        "m": m,
        "n": n,
        "start_w": start_w,
        "goal_w": goal_w,
        "walls": walls,
        "grid": grid,
    }

def shortest_path_len(m, n, start_w, goal_w, walls):
    if start_w in walls or goal_w in walls:
        return None
    q = deque([start_w])
    dist = {start_w: 0}
    while q:
        w = q.popleft()
        if w == goal_w:
            return dist[w]
        x = w % n
        y = w // n
        # 4-neighbors
        if x > 0:
            u = w - 1
            if u not in walls and u not in dist:
                dist[u] = dist[w] + 1
                q.append(u)
        if x + 1 < n:
            u = w + 1
            if u not in walls and u not in dist:
                dist[u] = dist[w] + 1
                q.append(u)
        if y > 0:
            u = w - n
            if u not in walls and u not in dist:
                dist[u] = dist[w] + 1
                q.append(u)
        if y + 1 < m:
            u = w + n
            if u not in walls and u not in dist:
                dist[u] = dist[w] + 1
                q.append(u)
    return None

def main(argv):
    # Usage:
    #   ./maze_generator.py            -> defaults to 21 41
    #   ./maze_generator.py 21 41      -> explicit grid
    #   ./maze_generator.py 21 41 123  -> grid + seed
    m = 21
    n = 41
    seed = None

    if len(argv) >= 3:
        m = int(argv[1])
        n = int(argv[2])
    if len(argv) >= 4:
        seed = int(argv[3])

    rng = random.Random(seed)
    maze = generate_perfect_maze_grid(m, n, rng)

    start_w = maze["start_w"]
    goal_w = maze["goal_w"]
    walls = maze["walls"]
    grid = maze["grid"]

    # Build Wayfinder parameters.
    cell_weight = [-1] * (m * n)
    cell_weight[goal_w] = 1000

    excluded_cells = sorted(walls)

    # Use the computed route length as the scheduling horizon.
    L = shortest_path_len(m, n, start_w, goal_w, walls)
    simulation_duration = L

    obj = {
        "grid": {"rows": m, "cols": n},
        "cell_weight": cell_weight,
        "excluded_cells": excluded_cells,
        "simulation": {
            "starting_cell_number": start_w,
            "simulation_duration": simulation_duration,
        },
    }

    # JSON to stdout (clean).
    sys.stdout.write(json.dumps(obj, indent=2))
    sys.stdout.write("\n")

    # ASCII sanity check to stderr (so it doesn't pollute JSON).
    sys.stderr.write(f"m = {m} n = {n}\n")
    sys.stderr.write(f"start_w = {start_w} goal_w = {goal_w} walls = {len(walls)}\n")
    sys.stderr.write(f"solvable = {is_solvable(m, n, start_w, goal_w, walls)}\n")
    sys.stderr.write(render_ascii(grid, start_w, goal_w, m, n))
    sys.stderr.write("\n")


if __name__ == "__main__":
    main(sys.argv)
