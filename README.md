# ORCAS

ORCAS maximizes event utility subject to resource constraints over a finite,
integer time horizon. It translates a JSON problem statement into a
solver-neutral integer model, solves it through OR-Tools, and saves event and
resource timelines. Mission scheduling and grid planning use the same core.

## Build and run

Requirements: Linux, a C++20 compiler, Make, bundled `third_party/json11`, and a
built C++ OR-Tools tree at `third_party/or-tools`. The Makefile expects generated
headers and shared libraries under its `build/` directory, including Abseil and
Protobuf dependencies. OR-Tools 9.14.6213 was verified with GCC 13.3. Dependency
installation is not automated.

```bash
make -j2
mkdir -p build/demo
cp problems/washer_problem/problem_statement.json build/demo/washer.json
bin/orcas build/demo/washer.json --backend cp_sat --threads 1 --time-limit 15
```

Run from the repository root: the Makefile embeds a relative library path.
**ORCAS writes the solution back into its input JSON.** Work on copies to keep
example inputs unchanged. It also accepts a directory containing
`problem_statement.json`. See `bin/orcas --help` for options.

Backends are `cp_sat` (default), `cbc`, `highs`, `glpk`, and `scip`. All five
compiled and solved the washer example at optimal utility **200** with the
supplied dependency build. Availability depends on the OR-Tools build.

## Problem statements

- Choose an integer time unit. An event of duration `d` has `d+1` resource deltas:
  one at its start, then one at each boundary through completion. Deltas are
  additive changes, not rates automatically integrated over time.
- For horizon `T`, positive-duration events can start at `0..T-d`;
  instantaneous events can start at `0..T`.
- Resource bounds apply throughout. The `T+2` stored levels contain the initial
  level and the level after each boundary, including boundary `T`.
- One event ID cannot overlap itself. Different IDs can overlap when constraints
  allow it. Effects at a shared boundary are summed; released resources can be
  reused there.
- Constraints include forbidden run intervals, individual/event-set occurrence
  bounds, final resource levels, precedence, batch starts/ends, and sequences.
  Batch relationships expand into synthetic resource gates.
- An explicit precedence `delay` is measured from the antecedent's **start**.
  Omitting it waits for completion; `delay: 0` permits simultaneous starts.
  The default counts eligible antecedent occurrences; `one_time_gate: true`
  lets one eligible occurrence unlock repeated dependent starts.
- `max_utility` rewards only whole occurrences up to the cap. It does not forbid
  additional occurrences; use an occurrence bound for that.

[The commented camera mission](docs/drafts/camera_mission_example.json) is a
**rough example draft, not a fill-in template**. It illustrates all current
model fields and solves to optimal utility 26 after stripping comments with
JSONIC. A proper authoring template remains to be written.

Variable durations, preemption, uncertainty, and resource-level integrals are
not implemented.

## Examples

| Input | Purpose | Verified result |
|---|---|---|
| `problems/washer_problem/` | Resource handoff | Optimal 200 |
| `problems/2_washer_problem/` | Concurrent equipment | Optimal 400 |
| `problems/precedence/` | Repeated prerequisites | Optimal 200 |
| `psplib/conversions/` | Instantaneous resource conversions | Optimal 26 |
| `psplib/housebuilding/` | Resources, dependencies, windows, milestone | Optimal 619 |
| `problems/batch_ends/` | Synchronized completions | Optimal 120 |
| `problems/utility_cap/` | Capped event utility | Optimal 50 |
| `problems/capture_data/` | Larger camera/chiller experiment | Known feasible utility 400; a 15-second CP-SAT run returned no schedule |

These are observed results, not runtime guarantees. The generic solver failure
message does not distinguish proven infeasibility from finding no schedule in
time. Old solved experiment files are preserved in
the cleanup archive, rather than presented as fresh solver results.

## Wayfinder and mazes

Wayfinder converts grid parameters into an ORCAS problem; ORCAS then solves it.
It supports excluded cells, orthogonal/diagonal/self moves, required endpoints,
move costs, visit/entry limits, and shared per-cell reward caps.

Generate and view a maze **without running Wayfinder or ORCAS** (Python 3.10+
and Matplotlib):

```bash
mkdir -p build/demo
python3 problems/maze/maze_generator.py --rows 61 --cols 61 --seed 1 > build/demo/maze_parameters.json
python3 problems/maze/maze_viewer.py build/demo/maze_parameters.json
```

There is one generator, `problems/maze/maze_generator.py`. It uses the improved
AI generator's one-cell-wide passages, with loops enabled by default. Add
`--no-loops` for dead ends and exactly one route between any two open cells.
`--rows` and `--cols` count actual cells, including border walls; both must be
odd and at least 5. There are no room or island settings.

The viewer accepts parameters or a generated problem, before or after solving.
Green marks the start, cyan the goal (or final position if no goal is specified),
and a saved solution adds a red route. Add `--grid` for cell lines or
`--out build/demo/maze.png` to save an image. Parameters contain exact dimensions;
for other problem statements, use `--rows`/`--cols` if inference is insufficient.
Sonar plots timelines, not the spatial maze.

For a small optimization example:

```bash
make bin/wayfinder   # This target does not require OR-Tools.
python3 problems/maze/maze_generator.py --rows 11 --cols 11 --seed 42 --duration 20 > build/demo/maze_parameters.json
bin/wayfinder build/demo/maze_parameters.json > build/demo/maze.json
bin/orcas build/demo/maze.json --threads 1 --time-limit 15
python3 problems/maze/maze_viewer.py build/demo/maze.json
```

This example has optimal utility **100** and reaches its required endpoint in
20 moves. Its horizon equals the minimum route length. The generator rewards
each goal arrival, including revisits, and has no move penalty; with the default
longer horizon, repeated goal visits can be optimal. The generated parameters
are a starting point for optimization experiments, not automatically a
shortest-path objective. A large maze can be quick to generate but expensive
to optimize; start with the small example when solving.

`problems/wayfinder/demo_parameters.json` has optimal utility **120**.
`problems/maze/target_parameters.json` is a small target-reward case with optimum
**100**. `problems/roomba/roomba_parameters_easy.json` is a 6x6 coverage experiment:
a snake route proves optimum **-35**, but a 10-second CP-SAT run found no schedule.
Its filename does not promise an easy optimization problem.

There is one parameter schema: `grid.rows`, `grid.cols`, and
`simulation.simulation_duration`; see `source/wayfinder.cpp` for all fields.
Cell utility defaults to zero, self moves default to enabled, and a negative
`move_cost` penalizes actions. Visits count arrivals including self moves;
entries exclude self moves. Neither includes initial occupancy. Counts use
event-set bounds; occupancy and shared reward pools remain resources.

Unknown parameter fields are rejected. Regenerate problem statements after
changing parameters or the generator; generated event/resource IDs may change.
Keep generated and solved output under ignored `build/`.

## Tools, tests, and remaining work

Sonar (`sonar.py`, Python + Matplotlib) plots saved timelines. Event plots work;
resource/objective plots need a color-cycle fix on Matplotlib 3.10.8, and the
objective plot ignores utility caps. Echo has design notes in
`docs/echo_design.txt`, but no implementation.

```bash
python3 tests/test_wayfinder.py
```

Nine focused generator tests cover count bounds, reward variants, entries,
initial occupancy, endpoints, invalid inputs, and reward-count overflow.
[The six interval fixtures](tests/AI/README.md) document four optimal results and
two expected input rejections. They are useful fixtures, not an automated full
pipeline suite.

Next priorities: complete schedule validation and stop saving after validation
errors; save solver status/bounds/settings; fix Sonar and polish a mission demo.
Other known gaps include permissive parsing in parts of the core and inconsistent
instantaneous-event behavior at touching forbidden intervals. These limits are
reasons for focused fixes, not a requirement to finish every feature first.
