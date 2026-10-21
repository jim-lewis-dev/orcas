# ORCAS

ORCAS maximizes event utility subject to resource constraints over a finite,
integer time horizon. Echo lets you write those problems as readable text and
converts them to the same JSON model. ORCAS translates a JSON problem statement into a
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

Use `--threads 1 --seed 1` for controlled CP-SAT experiments. A fixed seed alone
does not guarantee identical schedules: parallel scheduling, wall-clock limits,
solver versions, and multiple optima can change the result. Other adapters reject
explicit seeds rather than pretend to apply them. CBC and GLPK reject explicit
thread overrides. The bundled HiGHS adapter uses OR-Tools' proto solve entry point
because its MPSolver interface does not forward all requested parameters.

## Results and validation

Outcomes are `optimal`, `feasible`, `infeasible`, `unbounded`, `unknown`,
`invalid_model`, and `error`. `feasible` means a schedule exists but optimality
has not been proved; `unknown` means no conclusive result or usable schedule was
returned. `infeasible` requires the solver to report that no feasible assignment
exists. Invalid input and solver failures have separate diagnostics. Solver
proofs retain each backend's numerical tolerances; the integer assignment is
checked exactly before it is accepted.

The supplied GLPK wrapper reports some infeasible models as `ABNORMAL`; ORCAS
reports those as `error`, since the wrapper has not supplied an infeasibility
proof. CP-SAT, CBC, HiGHS, and SCIP distinguished the infeasible test cases.

Only validated feasible or optimal schedules are saved. ORCAS checks every
integer model row, independently checks the schedule's rules and utility, and
replays its resources. Failure exits nonzero and retains the input file,
including any previous solution. A successful save replaces the file atomically
after checking that its contents have not changed during the solve. If input
requirements are edited later, rerun ORCAS; an older embedded solution does not
become valid for those edits automatically.

Alongside the existing `objective`, `event_timeline`, and `resource_timeline`,
saved `solution` has these fields:

| Field | Purpose |
|---|---|
| `status` | Distinguish a feasible schedule from a proved optimum. |
| `best_bound` | Quantify remaining potential improvement; `null` if unavailable. For maximization this is an upper bound. |
| `backend`, `solver_version` | Identify the solver that produced the result. |
| `settings` | Record applied threads, seed, time limit, and gap stops. `null` threads/seed mean backend defaults; `null` time limit means unlimited. |
| `timing_seconds` | Separate model build, backend solve, and independent check costs. |
| `uniqueness` | Optional analysis of whether another event schedule has the same optimal utility; see below. |

Relative gap stops are set to zero; CP-SAT and HiGHS also explicitly set their
absolute gap stops to zero. Build time covers the neutral model; solve time
includes backend translation. There are no model hashes, duplicate raw statuses,
validation stamps, or application version fields.

## Improve a schedule or keep committed starts

Use `--hint FILE` to suggest a starting schedule. Use `--lock FILE` when the
listed event starts are commitments the solver must preserve. Both are
explicit: an embedded `solution` is never reused automatically.

```bash
bin/echo problems/replanning/problem_statement.echo -o build/replan.json
bin/orcas build/replan.json --hint problems/replanning/starts.json --threads 1

bin/echo problems/replanning/problem_statement.echo -o build/committed.json
bin/orcas build/committed.json --lock problems/replanning/starts.json --threads 1
```

In this example, the suggested routine check at time 1 earns 4 and blocks a
more valuable job. A hint allows ORCAS to move it and fit both jobs for **14**.
A lock keeps it at 1, so the best possible score is **4**.

Each option accepts a full saved problem with `solution`, a saved solution
object, a bare `event_timeline`, or a sparse list such as:

```json
[{"event_id": 1, "time": 1}]
```

A full timeline hints both listed starts and absent starts. A sparse list
hints only its entries; omissions remain unspecified. Locks always require
only the listed starts: they allow extra occurrences unless the model's
other constraints forbid them. You can supply one hint file and one lock
file together. Referenced event IDs and times must fit the current model.
Complete timelines must have the current model's horizon; sparse lists are
useful when adapting selected starts to a different horizon.

Committed starts are model constraints. They are saved as
`event_start_locks`, survive JSON/Echo conversion, and remain active on later
runs. Echo can declare them directly:

```text
lock "Routine check" at 1
```

For all five backends, ORCAS first attempts to complete the hint into a valid
schedule. It allocates at most one second or 10% of the requested time limit,
whichever is smaller; an unlimited run gives it one second. If it finds a
validated schedule, its score becomes a lower bound for the full solve and
that schedule is retained if the main solve is inconclusive. Both stages
share the original time budget; setup and solver stopping granularity can
add elapsed time. An optimum for the restricted completion
attempt is never reported as proof of a global optimum.

CP-SAT and SCIP additionally receive native hints during the full solve and
may repair infeasible suggestions. CBC, GLPK, and HiGHS use the portable
completion and objective-bound approach. The supplied OR-Tools build crashes
when passing a native hint through its HiGHS proto interface, so ORCAS avoids
that dependency path.

Hints do not guarantee faster solving or a particular schedule. Locks can
make the problem infeasible; they are never relaxed.
This does not freeze the entire past, resume solver search state, or model an
event already partly executed.

## Optional uniqueness check

```bash
bin/orcas build/replan.json --time-limit 30 --uniqueness-time-limit 5
```

The main solve keeps its own time limit. The optional check receives a separate,
positive integer budget in seconds and runs only after the main optimum is
proved and its validated result saved. It holds that score fixed and excludes
the original event/start decisions. Existing locks remain in force.

- `unique`: the second model was proved infeasible; no other event schedule
  attains the optimum under these requirements.
- `multiple`: another validated schedule attains the same optimum. The terminal
  lists its added and removed starts.
- `undetermined`: the check ended without finding an alternative or proving
  there is none, for example because its time budget ran out.
- `not_checked`: uniqueness was requested, but the primary run did not prove
  optimality, so the check was skipped.
- `error`: the analysis failed, its model was rejected, or its returned schedule
  failed validation. This is distinct from an unfinished search. Details are
  printed to stderr; the validated primary solution is retained.

Auxiliary variable changes do not make a schedule different. A one-tick shift of
an event does. This finds one alternative, without enumerating all schedules or
optimizing how similar the alternative is. The bundled GLPK adapter may report
an error rather than proven infeasibility; that cannot establish uniqueness.

When requested, the completed report is saved as `solution.uniqueness`:

| Field | Meaning |
|---|---|
| `status` | One of the five analysis outcomes above. `solution.status` still describes the primary solve: `optimal` or `feasible`. |
| `elapsed_seconds` | Actual time spent building, solving, and validating the uniqueness check, rounded to microseconds; zero for `not_checked`. |
| `alternative_event_timeline` | Present only for `multiple`: one different, independently validated schedule with exactly the same optimal utility, in the same format as `solution.event_timeline`. |

For example, if an event can start at tick 2 or tick 3 for the same optimal
utility, the primary timeline records one choice and the alternative records
the other. It is evidence of non-uniqueness, not a replacement for the selected
schedule. Its objective and resource timeline are not duplicated: the objective
is unchanged and resource levels can be replayed from its starts.

The uniqueness budget is a command-line control and is not stored. The existing
`solution.settings.time_limit_seconds` applies only to the primary solve; it
records that solve's stopping limit, separately from its actual runtime.

The primary result is saved before analysis. Adding the report rechecks the file
contents before a second atomic replacement and aborts on detected edits. A backend
analysis failure records `uniqueness.status: "error"` without invalidating the
primary result or changing its success exit code. A failure to save the report
returns nonzero. If interrupted before the second save, the primary result
remains without a report. Without the flag, `uniqueness` is omitted, including
when replacing a result from an earlier run that requested it. An absent report
therefore makes no uniqueness claim.

## WAVE: discover worthwhile changes

WAVE compares a freshly solved original model with experiments you specify. It
accepts an ORCAS model in Echo or JSON and a separate JSON study describing the
alternatives to test. Both input files remain unchanged.

```bash
python3 wave.py problems/wave/model.echo problems/wave/study.json --preview
python3 wave.py problems/wave/model.echo problems/wave/study.json \
  --threads 1 -o build/wave.json
```

Here `model.echo` defines the resources, events, and requirements; `study.json`
defines the experiments; `build/wave.json` receives their results. `--preview`
validates the inputs and lists the exact planned changes without solving.
Normal runs show the case count and progress as each case starts and finishes.

The study has an `experiment` list. An entry such as
`{"resource_id": 1, "initial_levels": [1, 2, 4]}` tests three separate starting
levels. An event/resource entry with `resource_use_profiles` tests complete
replacement profiles. Explicit `combine` pairs test every pairing of two named
experiments. `event_alternatives` keeps an event's duration and complete
resource-use map together as one proposed design.

The supplied model starts with two resources at 3 units each and earns **10**.
Increasing either resource alone adds nothing; increasing both to 4 unlocks
**25**. Reducing both to 2 retains **10**. WAVE reports utility bounds, nearest
tested improvements, target attainment, and value-preserving reductions.
Unfinished solves retain their uncertainty; unstarted cases are `not_run`.

Defaults are five seconds per case, 60 seconds for the study, and a 200-case
limit. Use `--time-limit`, `--budget`, and `--max-cases` to change them.
`--save-scenarios NEW_DIRECTORY` keeps models and results for ORCAS or Sonar.
[The WAVE guide](docs/wave_design.md) walks through independent experiments,
combinations, complete event alternatives, every field, and the comparison
limits. Its four runnable studies cover all supported changes.

## Input validation

Core JSON and Echo JSON import share the same model schema. Unknown fields,
wrong types, explicit nulls in optional model fields, fractional integer fields,
out-of-range values, invalid references, and duplicate normalized occurrence-set
keys are rejected. Errors identify the offending field. Integer validation uses
the original numeric token's mathematical value, so a tiny fractional part cannot
round away into an accepted integer. Integral spellings such as `1.0` and `1e0`
remain valid.

The bundled JSON reader rejects duplicate object keys, non-finite numbers,
invalid UTF-8, and unpaired Unicode surrogate escapes. Duplicate keys are checked
after escape decoding. JSON comments are not accepted by the public JSON CLIs;
Echo provides comments for authored models. Model integers are signed 32-bit;
this does not turn the underlying JSON library into arbitrary-precision arithmetic.

An optional event longer than the horizon has no available starts. Requiring
it makes the scheduling problem infeasible; its duration alone is not a malformed
model. Repeated IDs in sequences retain the existing end/start equality semantics,
including a zero-duration event sequenced with itself.

Saved `solution` objects are output metadata, not requirements. A normal solve
recomputes and validates its result. Importing a saved schedule with `--hint` or
`--lock` separately validates the relevant event timeline against the current
problem. Invalid input never authorizes overwriting the previous result.

## Updates and source exports

Download the patch as `~/Downloads/ORCAS.zip`. The first installation can bootstrap
the updater directly from the archive (replace the project path):

```bash
unzip -p ~/Downloads/ORCAS.zip update.py | python3 - --project ~/projects/orcas
```

Subsequent updates and source exports run from the repository root:

```bash
python3 update.py
make -j2
python3 export.py
```

The updater applies changed files, commits only those files, then removes the
downloaded ZIP after a successful commit. It refuses existing tracked changes
and collisions with untracked files that the patch would replace. Unrelated
untracked files are preserved. Commit or otherwise resolve tracked work before
updating. An optional archive path, `--downloads`, and `--project` are supported;
see `python3 update.py --help`.

The exporter creates `ORCAS-snapshot.zip`, including source, documentation,
examples, and Git/environment context in `project-state.json`. It includes
uncommitted source work but excludes build outputs, archives, and the OR-Tools
tree. Keep the native dependency archive with the snapshot for a new environment.
Use `python3 export.py -o PATH` to choose another output.

## Echo: readable problem definitions

Echo supports every current ORCAS modeling field: resources, event effects and
utility caps, occurrence bounds over individual events or sets, forbidden
windows, committed starts, counted or one-time prerequisites, batches, sequences, and final
resource requirements. It accepts names or IDs, forward references, signed
integers, and `//` or `/* */` comments. No solver dependency is needed to build it.

```bash
make bin/echo
bin/echo problems/washer_problem/problem_statement.echo -o build/washer.json
bin/orcas build/washer.json --threads 1 --time-limit 15
python3 sonar.py build/washer.json
```

For example, the resource effects of a six-tick wash are written as:

```text
add event "Wash Clothes" duration 6 utility 0
using resources
  "Washers Available" -1 at start
  "Washers Available" +1 at end
  "Dirty Clothes" -1 at start
  "Wet Clothes" +1 at end
```

The full example also declares its resources and simulation duration. Effect
times are offsets from the event start; `end` means its duration. Omit the
`using resources` block for an event without resource effects.

Existing JSON problems can become editable Echo definitions:

```bash
bin/echo --from-json problems/washer_problem/problem_statement.json -o build/washer.echo
bin/echo build/washer.echo --check
```

Conversion preserves the scheduling model, including IDs. It generates
canonical text and excludes saved solutions; comments and original formatting
are not reconstructed. Input files are never edited. An explicit `-o` replaces
its output only after successful parsing and validation; otherwise output goes
to stdout. Use `-` for stdin. `--check` validates without producing output.

[The Echo language reference](docs/echo_design.txt) specifies the syntax and
semantics. [The example catalog](docs/echo_examples.md) describes every distinct
working problem example and how to convert generated Wayfinder/maze problems.
Keep authored `.echo` files as source and compiled/solved JSON under `build/`.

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
  bounds, committed starts, final resource levels, precedence, batch starts/ends, and sequences.
  Batch relationships expand into synthetic resource gates.
- An explicit precedence `delay` is measured from the antecedent's **start**.
  Omitting it waits for completion; `delay: 0` permits simultaneous starts.
  The default counts eligible antecedent occurrences; `one_time_gate: true`
  lets one eligible occurrence unlock repeated dependent starts.
- `max_utility` rewards only whole occurrences up to the cap. It does not forbid
  additional occurrences; use an occurrence bound for that.

[The commented camera mission](docs/drafts/camera_mission_example.echo) is a
complete Echo example combining the main scheduling constraints, with optimal
utility 26. [Replanning](problems/replanning/problem_statement.echo) demonstrates
soft hints and committed starts. The older commented camera JSON draft remains
as reference material.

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

These are observed results, not runtime guarantees. Old solved experiment files are preserved in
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
**100**. `problems/roomba/coverage_open_floor.json` is a 6x6 coverage experiment:
a snake route proves optimum **-35**, but a 10-second CP-SAT run found no schedule.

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

Sonar (`sonar.py`, Python + Matplotlib) plots saved event, resource, and objective
timelines. Objective credit appears at event start, includes whole-occurrence
utility caps and negative costs, and is checked against the saved objective.
Instantaneous events have visible markers. Available status and bound metadata
appear in plot titles; Sonar does not independently prove optimality.

```bash
make test
```

Tests cover independent schedule validation, save refusal and concurrent edits,
the five solver adapters, Echo conversion and errors, WAVE experiments and bounds, headless Sonar rendering,
update/export workflows, and nine focused generator cases (counts, rewards,
entries, endpoints, invalid inputs, and overflow). Sonar tests require Matplotlib.
[The six interval fixtures](tests/AI/README.md) document four optimal results and
two expected input rejections. They are useful fixtures, not an automated full
pipeline suite.

Next priorities: adaptive WAVE experiments and separate stress/recovery analysis
for existing plans. Concurrent copies of an event remain a possible core extension.
Simultaneous resource effects still use net changes at each boundary; the model
and validator both merge touching forbidden windows. Exact final levels may be
combined with compatible broader final minimum/maximum bounds.
