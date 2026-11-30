# Model and result reference

This reference describes ORCAS scheduling semantics, solver behavior, saved
results, and the supplied examples. Commands run from the project root after
[installation](install.md). Start with the [README](../README.md) for the first
solve or the [Echo reference](echo_design.txt) for every authoring statement.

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
- A forbidden interval `[a,b)` includes `a` and excludes `b`. For an event with
  positive duration, `0 <= a < b <= T` and its run must avoid that interval. A run
  may finish at `a` or start at `b`.
- For an instantaneous event, `0 <= a < b <= T+1`. Its occurrence at time `t`
  is forbidden exactly when `a <= t < b`. Thus `[2,4)` forbids times 2 and 3
  and permits 4. Use `[T,T+1)` to forbid only the final boundary. The last
  possible occurrence time is still `T`.
- ORCAS rejects authored empty intervals such as `[1,1)` and reversed intervals
  such as `[5,3)`. For an event with no forbidden times, omit the restriction or
  supply an empty list.
- An explicit precedence `delay` is measured from the antecedent's **start**.
  Omitting it waits for completion; `delay: 0` permits simultaneous starts.
  The default counts eligible antecedent occurrences; `one_time_gate: true`
  lets one eligible occurrence unlock repeated dependent starts. Dependencies
  do not consume their antecedent: with A -> B and A -> C, either or both
  dependents may run after an eligible A.
- `max_utility` rewards only whole occurrences up to the cap. It does not forbid
  additional occurrences; use an occurrence bound for that.

[The camera mission](../problems/camera_mission/README.md) combines the main
scheduling constraints in a small model with optimal utility 26. The
[replanning reference model](../problems/replanning/problem_statement.echo)
demonstrates soft hints and required starts.

### Event definitions and WAVE alternatives

An event definition fixes its duration, resource-use profiles and utility for
one solve. ORCAS chooses whether and when its occurrences run. For example,
if `Process` has duration 3, every occurrence of that event lasts 3 ticks.

WAVE can compare a duration-3 definition with a duration-5 definition in two
separate solves, replacing the resource profiles as needed. This answers
"which event design works better?" Both definitions are fully supported.

Choosing duration 3 for one occurrence and duration 5 for another within the
same schedule is a different modeling choice. Represent a finite set of modes
as separate events with shared resource constraints. A duration selected freely
by the optimizer, or a rule such as "this occurrence of B lasts twice as long
as its matching occurrence of A," is not a native constraint. That is an
optional extension, not a requirement for the current event/resource model.

Dependencies and resource consumption are independent concepts. To allow B
or C but not both in the whole schedule, use an event-set occurrence maximum:

```text
occurrences {"B", "C"} at most 1
```

To permit one combined B/C occurrence for each completion of A, have A produce
a token resource and B/C each consume one. Ordinary A -> B and A -> C precedence
needs no token and permits both branches.

Instantaneous conversion events normally have utility zero. Their resource
effects can chain at one boundary; utility belongs to the valuable outcomes
chosen by the model author. No extra ordering or delay is imposed.

Splitting an event occurrence across separate time intervals, uncertain inputs,
and automatic integration of resource rates are not native model features.
Fixed additive deltas can explicitly express consumption at each time boundary.
Pausing a remote solver process pauses its search; it does not split events
in the resulting schedule.

## Solver backends

Backends are `cp_sat` (default), `cbc`, `highs`, `glpk`, and `scip`. The installer
configures all five. Availability depends on the OR-Tools build; the tests check
each adapter. Echo and Wayfinder can also be built without OR-Tools using
`make bin/echo bin/wayfinder`.

Both local and remote solves use the backend's thread selection when you omit
`--threads` or pass `--threads 0`. Pass a positive count with CP-SAT, HiGHS or SCIP
to request that many threads. Use `--threads 1 --seed 1` for controlled CP-SAT experiments. A fixed seed alone
does not guarantee identical schedules: parallel scheduling, wall-clock limits,
solver versions, and multiple optima can change the result. Other adapters reject
explicit seeds rather than pretend to apply them. CBC and GLPK reject positive
thread overrides. CBC, HiGHS, and GLPK use their native APIs so a stop request
can interrupt search cooperatively and retain an available incumbent. SCIP uses
its OR-Tools adapter with native stop callbacks.

SCIP maximization uses an equivalent minimization objective internally to avoid
a sign error in the bundled solver's concurrent gap test. ORCAS restores the
original objective and bound signs in its results; verbose native SCIP logs can
therefore show the negative of the utility being maximized.

GLPK uses its native API with an objective comparison tolerance of `1e-20`
and a zero relative MIP gap. This prevents its default relative objective
tolerance from discarding small integer improvements at large utility totals.
Its time limit must fit a signed 32-bit millisecond count; larger limits are
rejected with a diagnostic.

## Results and validation

Outcomes are `optimal`, `feasible`, `infeasible`, `unbounded`, `unknown`,
`invalid_model`, and `error`. `feasible` means a schedule exists but optimality
has not been proved; `unknown` means no conclusive result or usable schedule was
returned. `infeasible` requires the solver to report that no feasible assignment
exists. Invalid input and solver failures have separate diagnostics. Solver
proofs retain each backend's numerical tolerances; the integer assignment is
checked exactly before it is accepted.

Only validated feasible or optimal schedules are saved. ORCAS checks each new
solver assignment against every integer model row, independently checks the
schedule's rules and utility, and replays its resources. An embedded schedule
is independently checked against the current problem before it can be retained.
Failure exits nonzero and retains the input file,
including any previous solution. A successful save replaces the file atomically
after checking that its contents have not changed during the solve.

## Stop a local solve

Ctrl-C requests one graceful stop for the whole local job, including hint
completion, the main search and optional uniqueness analysis. All five backends
receive the same cooperative stop request. ORCAS retains the best validated
schedule available, including a valid starting schedule if search has not
improved it. Without a feasible schedule, it leaves the input unchanged and
reports an inconclusive outcome instead of inventing an answer.

Stopping can wait for model preparation to reach a cooperative boundary.
Validation and atomic saving finish before exit; repeated Ctrl-C remains a
graceful request. An interrupted uniqueness check keeps the primary answer and
reports that uniqueness was not established, unless it already obtained a
definitive result. A stopped search does not gain an optimality proof.

For queues, priorities, pause/resume and detachable monitoring on one computer,
run an `orcas-remote` worker there. The worker and NATS broker can both run
locally; this uses the same job controls as a worker on another computer.

## Saved result fields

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

For a proven optimum, `best_bound` equals the independently validated integer
`objective`. For an unfinished solve, a finite upper bound retains its fractional
value; it is not rounded to the incumbent or to a nearby integer. An upper bound
below the validated objective is inconsistent and cannot be saved as valid
evidence.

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

### Hint versus required start

The [replanning model](../problems/replanning/problem_statement.echo) shares one
resource between a three-tick routine check worth 4 and a two-tick priority
event worth 10. Both fit in five ticks. A routine check suggested at time 1
leaves only one free tick at each end, so improving the answer requires moving it.

```bash
bin/echo problems/replanning/problem_statement.echo -o build/replan.json
python3 - <<'PYTHON'
import json
from pathlib import Path

path = Path("build/replan.json")
problem = json.loads(path.read_text())
problem["solution"] = {"event_timeline": {
    "simulation_duration": 5,
    "starts": [[], [1], [], [], [], []]
}}
path.write_text(json.dumps(problem, indent=2) + "\n")
PYTHON
bin/orcas build/replan.json --threads 1
```

The hinted schedule earns **4**; ORCAS can move its start and prove **14**.
To make the same start a requirement instead:

```bash
cp problems/replanning/problem_statement.echo build/committed.echo
printf '\nlock "Routine check" at 1\n' >> build/committed.echo
bin/echo build/committed.echo -o build/committed.json
bin/orcas build/committed.json --threads 1
```

The mandatory time-1 start leaves an optimum of **4**. Reusing a saved schedule
alone never creates that requirement.

## Optional uniqueness check

Use `--uniqueness` to check whether another event schedule attains the same
optimum:

```bash
bin/orcas build/replan.json --uniqueness
```

Without an overall job budget, this check has no time limit. To allow at most
30 seconds for the complete local job and at most 5 of those seconds for
uniqueness, use:

```bash
bin/orcas build/replan.json --time-limit 30 --uniqueness-time-limit 5
```

`--time-limit` covers preparation, hint completion, the main solve, and uniqueness
together. `--uniqueness-time-limit` adds a smaller cap for the analysis; it does
not extend the overall budget. Choose one uniqueness option. The check runs only
after the main optimum is proved and its validated result saved.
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
optimizing how similar the alternative is. A solver error cannot establish
uniqueness; that requires a proof that no alternative exists.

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

The separate uniqueness cap is a command-line control and is not stored.
`solution.settings.time_limit_seconds` records the local whole-job budget,
separately from actual runtime. Remote workers enforce their own active-time
budget, excluding queue and pause time; their child process has no native time
limit, so this saved native setting is null. The requested remote budget appears
in the job status. Budget expiry requests a cooperative stop: validation and
saving can finish afterward, and an already saved primary result is retained.

The primary result is saved before analysis. Adding the report rechecks the file
contents before a second atomic replacement and aborts on detected edits. A backend
analysis failure records `uniqueness.status: "error"` without invalidating the
primary result or changing its success exit code. A failure to save the report
returns nonzero. If interrupted before the second save, the primary result
remains without a report. Without the flag, `uniqueness` is omitted, including
when replacing a result from an earlier run that requested it. An absent report
therefore makes no uniqueness claim.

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
model. Batch expansion does not allocate resource profiles for that inactive
event; its synchronized partners still cannot run without it. Repeated IDs in
sequences retain the existing end/start equality semantics,
including a zero-duration event sequenced with itself.

Saved `solution` metadata is not a model requirement. ORCAS automatically checks
its `event_timeline` for use as a starting schedule, and recomputes and validates
the new result. An unusable optional schedule is skipped; invalid problem
requirements still stop the solve. Explicit `--lock` imports are validated as
mandatory constraints. Invalid model input never authorizes overwriting the
previous result.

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

[The Echo language reference](echo_design.txt) specifies the syntax and
semantics. [The example catalog](echo_examples.md) presents the showcase problems
and links to their solving and viewing instructions.
Keep authored `.echo` files as source and compiled/solved JSON under `build/`.

## Reference models

The [example catalog](echo_examples.md) introduces complete scheduling stories.
These smaller models isolate individual rules and remain useful for learning
and regression checks:

| Input | Rule to inspect | Expected result |
|---|---|---|
| [Completion tokens](../problems/pod/problem_statement.echo) | Consume a token to allow one follow-on event per completed prerequisite. | Follow the token resources through the event chain. |
| [Synchronized finishes](../problems/batch_ends/problem_statement.echo) | Events of different durations finish together. | Optimal utility **120**. |
| [Utility cap](../problems/utility_cap/problem_statement.echo) | Required occurrences can exceed the count that earns utility. | Seven required starts, but only five earn utility: **50**. |
| [Exact final level](../problems/final_resource_bounds/exact.echo) | Require a resource to finish at a specified level. | Three instantaneous increments reach exactly **5**. |
| [Final range](../problems/final_resource_bounds/min_max.echo) | Require a final level within inclusive bounds. | Initial level **2** already satisfies the range **2 to 4**. |
| [Hints and required starts](../problems/replanning/problem_statement.echo) | A hint can move; a required start cannot. | The hinted optimum is **14**; requiring the supplied start leaves **4**. |
| [WAVE reference studies](wave_design.md#run-every-example) | Inspect the supported experiment fields and combinations. | See each study's documented cases. |

The [larger satellite model](../problems/capture_data/problem_statement.echo)
has a measured remote result of feasible utility **300**, upper bound **400**,
after **451.515 active seconds**. This is an unfinished proof, not an optimality
claim. Results and time-limited bounds can differ between runs.

## Wayfinder and mazes

Wayfinder converts grid parameters into an ORCAS problem; ORCAS then solves it.
It supports excluded cells, orthogonal/diagonal/self moves, required endpoints,
move costs, visit/entry limits, and shared per-cell reward caps.

The [seeded maze walkthrough](../problems/maze/README.md) generates an 11x11
maze, solves it, and draws the route from the start to the goal. The shortest
route takes 20 moves and earns 100 points.

`problems/wayfinder/demo_parameters.json` has optimal utility **120**.
The [room walkthrough](../problems/roomba/README.md) covers every floor cell
and returns to the dock. The empty 6x6 room has optimal utility **-36**
(36 moves); the furnished room has optimal utility **-34** (34 moves).

There is one parameter schema: `grid.rows`, `grid.cols`, and
`simulation.simulation_duration`; see `source/wayfinder.cpp` for all fields.
Cell utility defaults to zero, self moves default to enabled, and a negative
`move_cost` penalizes actions. Visits count arrivals including self moves;
entries exclude self moves. Neither includes initial occupancy. Counts use
event-set bounds; occupancy and shared reward pools remain resources.

Unknown parameter fields are rejected. Regenerate problem statements after
changing parameters or the generator; generated event/resource IDs may change.
Keep generated and solved output under ignored `build/`.

## Viewing results with Sonar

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
