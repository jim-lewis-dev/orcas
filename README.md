# ORCAS

ORCAS maximizes event utility subject to resource constraints over a finite,
integer time horizon. Echo lets you write those problems as readable text and
converts them to the same JSON model. ORCAS translates a JSON problem statement into a
solver-neutral integer model, solves it through OR-Tools, and saves event and
resource timelines. The same event/resource rules support production, data
processing, mission scheduling, logical prerequisites, and grid planning.

| Tool | Input | Result |
|---|---|---|
| Echo (`bin/echo`) | Readable `.echo` model | Validated ORCAS model JSON; also converts JSON back to Echo |
| ORCAS (`bin/orcas`) | Model JSON, optionally containing a previous solution | A checked schedule saved into that JSON |
| Remote ORCAS (`remote.py`) | Echo/JSON model sent through Agent Messenger | A checked schedule returned by another computer |
| Sonar (`sonar.py`) | JSON containing a saved schedule | Event, resource and utility plots |
| WAVE (`wave.py`) | Echo/JSON model and JSON study | Comparisons of explicitly supplied alternatives |
| Wayfinder (`bin/wayfinder`) | Grid parameters | An ORCAS model for movement and rewards |

## Install and run

To install on another Ubuntu 24.04 Intel/AMD 64-bit computer, create the source
archive from your existing Git checkout:

```bash
cd "$HOME/projects/orcas" &&
python3 export.py --source
```

This creates `ORCAS-source.tar.gz` in that checkout. Copy it to `~/Downloads`
on the other computer, then run this entire block there from any directory:

```bash
mkdir -p "$HOME/projects" &&
tar -xzf "$HOME/Downloads/ORCAS-source.tar.gz" -C "$HOME/projects" &&
cd "$HOME/projects/orcas" &&
./install.py
```

The archive contains an `orcas/` directory, so extraction creates
`~/projects/orcas` for you. Extract the **whole archive**, not just `install.py`
or a few named files. This block also repairs a directory containing only those
partially extracted installer files. Do not use it to overwrite an existing
checkout with local source edits; use the update procedure below for that.

Once a GitHub repository is published, cloning it will replace the export/copy/
extract steps; the same `./install.py` command will build and test the checkout.
See [installation from Git](docs/install.md#install-from-git-after-publication).

If you already have the complete source tree and are retrying an interrupted
installation, run `cd ~/projects/orcas && ./install.py`. There is no need to
delete the directory or extract it again. Run the installer as your normal user.

The installer installs missing system prerequisites, creates a project-local
Python environment, builds OR-Tools and ORCAS, runs the tests, and compiles and
solves the washer Echo example. It reports each stage and its elapsed time.
It selects compile jobs from usable CPUs and available RAM. Native dependency
output is summarized in the terminal, with periodic progress and complete build
output saved to `build/install.log`. A compatible existing OR-Tools build is reused.
The first source build downloads dependencies and takes longer than later runs;
missing system packages may require your administrator password.

A successful installation leaves the example result at
`build/demo/washer.json`, with optimal utility **200**. View it with:

```bash
.venv/bin/python sonar.py build/demo/washer.json
```

Fresh installation on Ubuntu 24.04 x86_64 has passed, including automatic apt
setup, the native download/build, all five backends, and the complete test suite.
Application workflows and headless Sonar rendering have also passed; opening
Sonar's interactive desktop window still needs confirmation.
[Installation details](docs/install.md) explain dependencies and troubleshooting.
Use `./install.py --jobs 4` to choose build parallelism, `--verbose` for complete
native output in the terminal, or `--no-system-packages` when system prerequisites
are already installed. No shell configuration or global Python packages are changed.
The executable installer is included in the source archive. See
[removing the installation](docs/install.md#removing-the-installation) for the
project's local build files and shared Ubuntu prerequisites.

For ordinary rebuilds and a different input:

```bash
make -j2
mkdir -p build/demo
bin/echo problems/washer_problem/problem_statement.echo -o build/demo/washer.json
bin/orcas build/demo/washer.json --backend cp_sat --threads 1 --time-limit 15
```

**ORCAS writes the solution back into its input JSON.** Compile Echo or copy
JSON into `build/` to keep source examples unchanged. ORCAS also accepts a
directory containing `problem_statement.json`. See `bin/orcas --help` for
options. Binaries find their native libraries relative to their own location;
keep the source/build directory together when moving it.

Backends are `cp_sat` (default), `cbc`, `highs`, `glpk`, and `scip`. The installer
configures all five. Availability depends on the OR-Tools build; the tests check
each adapter. Echo and Wayfinder can also be built without OR-Tools using
`make bin/echo bin/wayfinder`.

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

Only validated feasible or optimal schedules are saved. ORCAS checks each new
solver assignment against every integer model row, independently checks the
schedule's rules and utility, and replays its resources. An embedded schedule
is independently checked against the current problem before it can be retained.
Failure exits nonzero and retains the input file,
including any previous solution. A successful save replaces the file atomically
after checking that its contents have not changed during the solve.

A saved result belongs to the requirements that were solved. If you later
reduce an initial resource level or change an event's effects, the saved starts
and resource timeline remain unchanged until you solve again. Sonar displays
those stored results; it does not currently check all requirements again.
Even a schedule that remains feasible after an edit may no longer be optimal.
Rerun ORCAS after editing a model; a successful run replaces the old result.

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

## Solve from scratch or reuse a solution

Send one problem JSON to ORCAS:

```bash
bin/orcas build/replan.json --threads 1
```

- **No `solution`:** start a fresh search.
- **With `solution.event_timeline`:** automatically use that event schedule as
  a hint. No separate hint file or switch is needed.

A solved JSON is the original problem with a `solution` member added. Running
ORCAS on that file again reuses its schedule. To start from scratch, remove
`solution` or compile the Echo model again. Echo JSON import/export preserves
the requirements, not the saved answer.

For all five backends, ORCAS directly checks an embedded schedule against the
current requirements and recomputes its resource levels and utility. If valid,
it retains that candidate and searches for an equally valuable or better answer.
An inconclusive search can therefore return the retained candidate as `feasible`.
The old objective, bound, optimality claim, uniqueness report, and solver settings
are not trusted or reused as instructions for the new run.

An embedded schedule that conflicts with changed requirements remains a soft
suggestion; ORCAS can move, remove, or add event starts. Malformed or incompatible
timelines are skipped with a diagnostic, and the valid problem is solved without
them. Referenced event IDs must exist, starts must fit their event durations,
and the saved timeline must have the current horizon. Keep event IDs associated
with the same events when reusing a schedule.

CP-SAT and SCIP additionally receive native solver hints. The portable path
uses a validated candidate's objective bound on every backend. A suggested
schedule is never automatically turned into mandatory starts. Hints do not
guarantee faster solving or a particular answer. They start a new search; they
do not restore a previous search's internal state or provide live checkpoints.

If an event start is a requirement, declare it in the model:

```text
lock "Routine check" at 1
```

This becomes `event_start_locks` in JSON and remains an ordinary model constraint
on later runs. It requires the listed start and permits other occurrences unless
other requirements forbid them. Locks are never relaxed. The optional `--lock`
importer still accepts a saved schedule or start list, but is unnecessary when
the requirements are already in the problem.

The [replanning walkthrough](docs/echo_examples.md#reuse-a-solution-or-require-a-start)
shows an embedded schedule worth **4** improving to **14**, while making its
start mandatory leaves the optimum at **4**.

## Optional uniqueness check

Use `--uniqueness` to check whether another event schedule attains the same
optimum:

```bash
bin/orcas build/replan.json --uniqueness
```

This check has no time limit. For a bounded local check, use a separate positive
integer budget instead:

```bash
bin/orcas build/replan.json --time-limit 30 --uniqueness-time-limit 5
```

The main solve keeps its own time limit. Choose one uniqueness option; the
check runs only after the main optimum is proved and its validated result saved.
It holds that score fixed and excludes the original event/start decisions.
Existing locks remain in force. The check clears solver hints: the original
assignment is excluded, and hinting it has no demonstrated speed benefit.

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
.venv/bin/python wave.py problems/wave/model.echo problems/wave/study.json --preview
.venv/bin/python wave.py problems/wave/model.echo problems/wave/study.json \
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

Saved `solution` metadata is not a model requirement. ORCAS automatically checks
its `event_timeline` for use as a starting schedule, and recomputes and validates
the new result. An unusable optional schedule is skipped; invalid problem
requirements still stop the solve. Explicit `--lock` imports are validated as
mandatory constraints. Invalid model input never authorizes overwriting the
previous result.

## Updates and source exports

`ORCAS-source.tar.gz` is the complete source for a **new installation**.
`ORCAS.zip` is an update for an **existing Git checkout** and cannot create a
complete installation. A source-archive installation does not include Git
history; the updater requires an existing Git repository.

Create the installation archive yourself from the main checkout:

```bash
python3 export.py --source
```

It exports current contents of Git-tracked source files, including local edits
and newly staged files. Untracked files are omitted; deliberately add any new
source files you want included before exporting. The command does not stage or
commit anything. It preserves executable permissions and excludes Git history,
review metadata, build outputs, native dependencies, environments and other
archives. Use `python3 export.py --source -o PATH.tar.gz` to choose its location.
The destination computer downloads and builds its own dependencies through
`install.py`; copying an existing native build is unnecessary.

An update ZIP includes changed source and documentation. Download it as
`~/Downloads/ORCAS.zip`, then run from your Git checkout:

```bash
python3 update.py
```

The updater applies changed files, runs `make -j2 test` using `.venv/bin/python`
when available, commits only those files, then removes the downloaded ZIP after
the checks and commit succeed. Already-applied packages are checked again before
their ZIP is removed. If checks fail, the ZIP and applied working-tree changes
remain and no update commit is made. Fix the cause, then explicitly finish or
undo those tracked changes before retrying. It refuses existing tracked changes
and collisions with untracked files that the patch would replace. Unrelated
untracked files are preserved. Commit or otherwise resolve tracked work before
updating. An optional archive path, `--downloads`, and `--project` are supported;
see `python3 update.py --help`.

To share the current project for review, run `python3 export.py` separately.
The exporter creates `ORCAS-snapshot.zip`, including source, documentation,
examples, and Git/environment context in `project-state.json`. It includes
uncommitted source work but excludes build outputs, archives, and the OR-Tools
tree. Native dependencies are installed separately; they are not part of a
source update. Use `python3 export.py -o PATH` to choose another output.

## Remote solving

`remote.py` queues problems on another computer and runs one solver at a time using the
[GitHub Agent Messenger package](https://github.com/jim-lewis-dev/agent_messenger)
and your existing NATS server. Install the pinned optional dependency on both
computers with `.venv/bin/python -m pip install -r requirements-remote.txt`.

On Dibbles, keep this worker running in its own terminal:

```bash
cd "$HOME/projects/orcas" &&
.venv/bin/python remote.py worker --server nats://127.0.0.1:4222
```

From Custard:

```bash
cd "$HOME/projects/orcas" &&
.venv/bin/python remote.py solve docs/drafts/camera_mission_example.echo \
  --server nats://dibbles.local:4222 --uniqueness -o build/remote-camera.json
```

Use the actual reachable broker address if `dibbles.local:4222` differs from your
setup. The camera mission returns optimal utility **26** and `Uniqueness: multiple`:
another event schedule achieves the same optimum. Submission prints a name made
from the input filename and a worker-assigned number, such as
`camera_mission_example-00001`. Commands accept that name or just `1`.
A supplied JSON solution is automatically reused as a hint.

The client prints observed state and phase changes while waiting, saves the
completed schedule when available, then stays attached for requested uniqueness
and updates the same output file with its report. Fast jobs can finish between
polls, so not every state necessarily appears. Once the final file is safely
saved, the client automatically confirms delivery and the worker removes the
job. There is no manual cleanup command.

Ctrl-C stops the client's wait without cancelling the job. If disconnected,
use `list` to find its number, then reattach:

```bash
.venv/bin/python remote.py result 1 \
  --server nats://dibbles.local:4222 -o build/remote-camera.json
```

`result` follows the same attached flow as `solve`, including requested
uniqueness and automatic cleanup. `status` inspects a job immediately; `list`
also checks that the worker responds. An unsuccessful save leaves the job
available for reattachment. If work fails or is cancelled, the client reports
that outcome, saves any completed answer, and confirms delivery before cleanup;
the command exits nonzero. No improving candidates are exposed during the main
search.

Higher `--priority` values run first and preempt lower-priority work; the paused
solver later resumes in the same process. For example, `remote.py pause 1` holds
job 1 and `remote.py resume 1` makes it eligible again. `list` shows the current
numbers and names. `status`, `result`, `priority`, and `cancel` accept the same
selectors. Numbers are not reused after delivery during that worker session.
Undelivered jobs and answers remain in memory until received or the worker exits.
Paused processes retain RAM; remote solves and uniqueness checks use unlimited
engine time so pausing does not exhaust a wall-clock limit.

The [remote execution guide](docs/remote_execution.md) covers updating an
archive-based installation, controlling jobs, retrieving results and checking
connections. Improving-candidate snapshots remain deferred in the
[implementation plan](docs/remote_execution_plan.md).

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
.venv/bin/python sonar.py build/washer.json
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
  lets one eligible occurrence unlock repeated dependent starts. Dependencies
  do not consume their antecedent: with A → B and A → C, either or both
  dependents may run after an eligible A.
- `max_utility` rewards only whole occurrences up to the cap. It does not forbid
  additional occurrences; use an occurrence bound for that.

[The commented camera mission](docs/drafts/camera_mission_example.echo) is a
complete Echo example combining the main scheduling constraints, with optimal
utility 26. [Replanning](problems/replanning/problem_statement.echo) demonstrates
soft hints and committed starts. The older commented camera JSON draft remains
as reference material.

### Event definitions and WAVE alternatives

An event definition fixes its duration, resource-use profiles and utility for
one solve. ORCAS chooses whether and when its occurrences run. For example,
if `Process` has duration 3, every occurrence of that event lasts 3 ticks.

WAVE can compare a duration-3 definition with a duration-5 definition in two
separate solves, replacing the resource profiles as needed. This answers
“which event design works better?” Both definitions are fully supported.

Choosing duration 3 for one occurrence and duration 5 for another within the
same schedule is a different modeling choice. Represent a finite set of modes
as separate events with shared resource constraints. A duration selected freely
by the optimizer, or a rule such as “this occurrence of B lasts twice as long
as its matching occurrence of A,” is not a native constraint. That is an
optional extension, not a requirement for the current event/resource model.

Dependencies and resource consumption are independent concepts. To allow B
or C but not both in the whole schedule, use an event-set occurrence maximum:

```text
occurrences {"B", "C"} at most 1
```

To permit one combined B/C occurrence for each completion of A, have A produce
a token resource and B/C each consume one. Ordinary A → B and A → C precedence
needs no token and permits both branches.

Instantaneous conversion events normally have utility zero. Their resource
effects can chain at one boundary; utility belongs to the valuable outcomes
chosen by the model author. No extra ordering or delay is imposed.

Other native-model limits are preemption, uncertainty and automatic integration
of resource rates. Fixed additive deltas can explicitly express consumption
at each time boundary.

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

These are observed results, not runtime guarantees. The examples demonstrate
the generic event/resource model; they do not define its scope.

## Wayfinder and mazes

Wayfinder converts grid parameters into an ORCAS problem; ORCAS then solves it.
It supports excluded cells, orthogonal/diagonal/self moves, required endpoints,
move costs, visit/entry limits, and shared per-cell reward caps.

Generate and view a maze **without running Wayfinder or ORCAS** (Python 3.10+
and Matplotlib):

```bash
mkdir -p build/demo
python3 problems/maze/maze_generator.py --rows 61 --cols 61 --seed 1 > build/demo/maze_parameters.json
.venv/bin/python problems/maze/maze_viewer.py build/demo/maze_parameters.json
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
.venv/bin/python problems/maze/maze_viewer.py build/demo/maze.json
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

## Sonar and tests

Sonar (`sonar.py`, Python + Matplotlib) plots saved event, resource, and objective
timelines. Objective credit appears at event start, includes whole-occurrence
utility caps and negative costs, and is checked against the saved objective.
Instantaneous events have visible markers. Available status and bound metadata
appear in plot titles; Sonar does not independently prove optimality.

Use the same command for a result whose uniqueness is `multiple`. Sonar shows
the primary and alternative event schedules in aligned panels: shared starts
are gray, primary-only starts orange, and alternative-only starts teal. The
utility plot overlays both schedules and checks their recomputed totals match
the saved optimum. The resource figure shows the primary schedule only.
Single-schedule results keep the existing plots.

```bash
make test PYTHON=.venv/bin/python
```

Tests cover independent schedule validation, save refusal and concurrent edits,
the five solver adapters, Echo conversion and errors, WAVE experiments and bounds, headless Sonar rendering,
update/export workflows, and generator behavior (counts, rewards,
entries, endpoints, invalid inputs, and overflow). Sonar tests require Matplotlib.
[The six interval fixtures](tests/AI/README.md) document four optimal results and
two expected input rejections. They are useful fixtures, not an automated full
pipeline suite.

