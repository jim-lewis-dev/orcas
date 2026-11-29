# Solve a maze in 20 moves

Generate an 11x11 maze with seed 42. Wayfinder turns its open cells and legal
moves into a scheduling problem. ORCAS has 20 ticks to reach the goal, and the
maze viewer draws the route it finds.

![The solved route winds from the upper right to the lower left of the maze.](../../docs/images/maze_route.png)

Run these commands from the repository root after installation.

```bash
mkdir -p build/demo
python3 problems/maze/maze_generator.py --rows 11 --cols 11 --seed 42 --duration 20 > build/demo/maze_parameters.json
bin/wayfinder build/demo/maze_parameters.json > build/demo/maze.json
bin/orcas build/demo/maze.json --backend cp_sat --threads 1 --time-limit 15
.venv/bin/python problems/maze/maze_viewer.py build/demo/maze.json
```

Green marks the start, cyan the goal, and red the saved route. The shortest
route takes exactly 20 moves. It reaches the goal once and earns **100**
points, the optimum. Each arrival earns 100, so a longer horizon can reward
returning to the goal.

To view the same maze before solving, pass `build/demo/maze_parameters.json`
to the viewer. Add `--grid` for cell lines or `--out build/demo/maze.png` to
save the view. Parameter files specify the exact dimensions. When viewing a
problem whose dimensions are ambiguous, supply `--rows` and `--cols`.
The viewer follows cell occupancy changes, including delayed arrivals. It
reports disconnected or conflicting moves in a saved schedule.

Rows and columns include the outer walls and must be odd and at least five.
The same seed and generator options reproduce the layout. Loops are enabled by
default. Add `--no-loops` to generate a single route between any pair of open
cells.
