# WAVE: discover worthwhile changes

WAVE asks how changing an ORCAS model affects the utility we can achieve. It
solves the original model, then solves copies containing the changes you
request. Every case starts from the original model. Changes never accumulate
from one experiment to the next.

## Start with a camera mission

The [camera example](../problems/camera_mission/README.md) compares two battery
budgets while keeping a six-unit final reserve. Starting with 20 units permits
two imaging/downlink cycles for optimal utility **26**; starting with 13 permits
one for **13**.

```bash
.venv/bin/python wave.py problems/camera_mission/problem_statement.echo \
  problems/camera_mission/battery_study.json --threads 1 -o build/camera_battery.json
```

The small models below are reference examples for the study format.

## The files and the command

```bash
make -j2
python3 wave.py problems/wave/model.echo problems/wave/study.json --preview
python3 wave.py problems/wave/model.echo problems/wave/study.json \
  --threads 1 -o build/wave.json
```

| File | Purpose |
|---|---|
| `model.echo` or `model.json` | The original resources, events, and requirements. The supplied files describe the same model. |
| `study.json` | The alternatives WAVE should investigate. This is a separate schema from an ORCAS model. |
| `build/wave.json` | The optional output report: results, utility comparisons, and findings. |

The model and study are read-only. A model may be ordinary ORCAS JSON or Echo;
the study is JSON. Any solution saved inside the model is ignored: WAVE solves
the baseline afresh. The ordinary ORCAS model format is unchanged.

`--preview` validates the original model and study structure, then lists the
exact planned changes and case count without launching the solver. The changed
models receive native model validation when their cases run. It does not write a report or scenario
files; combining it with `-o` or `--save-scenarios` is an error. Normal runs show
the plan count, progress for each case, and a final comparison table. `-o`
additionally saves the JSON report.

Use `--save-scenarios NEW_DIRECTORY` to retain the individual models and
results for inspection with ORCAS or Sonar. The directory must be new or empty.
It contains `baseline.json` and numbered case files. Cases with a validated
schedule include a saved solution; infeasible or invalid cases have no schedule
to display. Cases that never start are not exported.

## The original model

The reference examples below use [model.echo](../problems/wave/model.echo), also
provided as [model.json](../problems/wave/model.json).

There are two resources, R (ID 1) and S (ID 2). Each initially has 3 units and
must remain between 0 and 5. The horizon is 4 time steps.

| Event | ID | Duration | R profile | S profile | Utility | Maximum occurrences |
|---|---:|---:|---|---|---:|---:|
| Basic product | 1 | 1 | `[-2, 0]` | `[-2, 0]` | 10 | 1 |
| Premium product | 2 | 2 | `[-4, 0, 0]` | `[-4, 0, 0]` | 25 | 1 |

A profile contains **changes in resource level** at offsets from each event
start. Negative numbers consume the resource; positive numbers add it.

| Profile for a duration-two event | At start | One step after start | At completion |
|---|---:|---:|---:|
| `[-4, 0, 0]` | Consume 4 | No change | No change |
| `[-2, 0, 1]` | Consume 2 | No change | Return 1 |

A profile has `duration + 1` entries, including the start and completion
boundaries. The chosen profile applies to every occurrence of that event in
that case. It is not a list of experiments. ORCAS continues to combine the
resource effects that occur at the same boundary using its usual rules.

The original model earns **10**: it can run the basic event once. Its initial
resources cannot support the premium event.

## 1. Independent experiments

A study has an `experiment` array. Each entry identifies a target and supplies
exactly one field containing alternatives. For example:

```json
{
  "experiment": [
    {"resource_id": 1, "initial_levels": [1, 2, 4]}
  ]
}
```

This requests four cases: the original, then starting R at 1, 2, and 4.
Each value is an absolute replacement. Starting S remains 3, resource bounds
remain 0–5, and event definitions remain as written in the original model.
The resulting optimal utilities are 10, 0, 10, and 10 respectively.

For event/resource experiments, supply complete replacement profiles.
[profile_study.json](../problems/wave/profile_study.json) contains:

```json
{
  "experiment": [
    {
      "name": "Premium R profile",
      "event_id": 2,
      "resource_id": 1,
      "resource_use_profiles": [[-2, 0, 0], [-3, 0, 0]]
    },
    {
      "name": "Premium S profile",
      "event_id": 2,
      "resource_id": 2,
      "resource_use_profiles": [[-2, 0, 0], [-3, 0, 0]]
    }
  ],
  "target": 25
}
```

There are five cases: one baseline and four individual alternatives. Changing
R's profile keeps S's original consumption of 4. Changing S's profile keeps
R's original consumption of 4. Every case therefore still earns 10.

The outer array under `resource_use_profiles` is the list of alternatives.
**Each inner array is one alternative**, containing all the time-relative
resource changes for that resource. The two experiments are independent by
default. There is no pairing by matching array positions.

## 2. Explicit combinations

Add `combine` when any pairing of two experiments' alternatives is meaningful.
Each pair refers to two explicitly supplied experiment names. For the profile
study above, adding this field alongside `experiment` and `target` requests
all four joint changes:

```json
"combine": [["Premium R profile", "Premium S profile"]]
```

| Premium R consumption | Premium S consumption | Optimal utility |
|---:|---:|---:|
| 2 | 2 | 25 |
| 2 | 3 | 25 |
| 3 | 2 | 25 |
| 3 | 3 | 25 |

The study now has **nine cases**: one baseline, four individual alternatives,
and four combinations. The individual cases remain because they let WAVE
measure what the combination achieves beyond the individual changes.

The runnable [study.json](../problems/wave/study.json) uses the same principle
for starting levels:

```json
{
  "experiment": [
    {"name": "R stock", "resource_id": 1, "initial_levels": [1, 2, 4]},
    {"name": "S stock", "resource_id": 2, "initial_levels": [1, 2, 4]}
  ],
  "combine": [["R stock", "S stock"]],
  "target": 25
}
```

This requests **16 cases**: one baseline, six individual alternatives, and
nine combinations.

| Change | Optimal utility | Meaning |
|---|---:|---|
| Baseline: R=3, S=3 | 10 | One basic event fits. |
| R=2, S=3; or R=3, S=2 | 10 | Either tested initial-level reduction retains the score. |
| R=2, S=2 | 10 | These reductions also work together. |
| Either initial level reduced to 1 | 0 | Neither event can run. |
| Only R=4 or only S=4 | 10 | More of one resource alone adds no value. |
| R=4, S=4 | 25 | Increasing both makes the premium event possible. |

A zero gain from an individual change does not imply that the change is
worthless in combination. Conversely, reductions that work individually may
fail together. WAVE tests only the combinations explicitly requested.

## 3. Complete event alternatives

Sometimes two resource profiles belong to the same event design. For example,
one design consumes R=2/S=3 and another consumes R=3/S=2. We want those two
designs tested as supplied. A combination study would additionally invent
R=2/S=2 and R=3/S=3.

Use `event_alternatives` to keep each duration and complete resource-use map
together. [event_study.json](../problems/wave/event_study.json) contains:

```json
{
  "experiment": [
    {
      "event_id": 2,
      "event_alternatives": [
        {
          "duration": 2,
          "resource_use": {"1": [-2, 0, 0], "2": [-3, 0, 0]}
        },
        {
          "duration": 2,
          "resource_use": {"1": [-3, 0, 0], "2": [-2, 0, 0]}
        }
      ]
    }
  ],
  "target": 25
}
```

This requests **three cases**: the baseline earns 10, and either complete
alternative earns 25. WAVE does not mix profiles between alternatives.

Every alternative must supply `duration` and the **complete** `resource_use`
map. A resource omitted from that map has no effect from the event in that
alternative; its original profile is removed. An empty map removes all resource
effects. Each provided profile must fit the alternative's duration. WAVE does
not stretch, truncate, or interpolate profiles. The event's ID, utility, and
other settings come from the original model.

An event-alternative experiment can have a `name` and appear in `combine`, just
like a starting-level experiment. Each selected event alternative remains one
package while it is combined with each alternative from the other experiment.

## Field reference

| Study field | Meaning |
|---|---|
| `experiment` | Required array of experiments. An empty array requests the baseline only. |
| `combine` | Optional list of pairs of explicitly named experiments. Each pair tests every pairing of their nonbaseline alternatives, in addition to the individual cases. |
| `target` | Optional integer utility to ask whether each case can achieve. |
| `utility_floor` | Optional integer utility to preserve. Defaults to the baseline's validated score, when available. |

`target` and `utility_floor` classify results; they do not add constraints to
the model. They can differ: aim for 25 while checking which reductions retain
10, for example.

Each experiment has optional `name`, the selectors below, and **exactly one**
alternatives field. A name is a nonempty, unique label used in reports and in
`combine`. Unnamed experiments receive readable labels automatically, but
`combine` must refer to names you supplied. IDs refer to the original model.
There are no `kind` or generic `values` fields.

| Alternatives field | Selectors | One alternative replaces |
|---|---|---|
| `initial_levels` | `resource_id` | One initial resource level. |
| `minimum_levels` | `resource_id` | One minimum resource level, enforced throughout the schedule. |
| `maximum_levels` | `resource_id` | One maximum resource level, enforced throughout the schedule. |
| `final_minimum_levels` | `resource_id` | One minimum final resource level. |
| `final_maximum_levels` | `resource_id` | One maximum final resource level. |
| `final_levels` | `resource_id` | One exact final resource level. |
| `simulation_durations` | None | The overall horizon, preserving the time unit. |
| `minimum_occurrences` | `event_id` or `event_ids` | One minimum event count, or a minimum total across an event set. |
| `maximum_occurrences` | `event_id` or `event_ids` | One maximum event count, or a maximum total across an event set. |
| `resource_use_profiles` | `event_id`, `resource_id` | That resource's complete event profile. |
| `event_alternatives` | `event_id` | An object with the event's duration and complete resource-use map. |
| `forbidden_intervals` | `event_id` | The event's complete list of forbidden absolute intervals. |
| `dependencies` | `event_id` | The dependent event's complete list of prerequisite rules. |
| `locked_starts` | `event_id` | The event's complete list of required absolute start times. |
| `resource_deltas` | `event_id`, `resource_id`, `offset` | One signed delta at an event-relative offset in an existing profile. Advanced alternative to replacing the entire profile. |

All alternatives are explicit arrays. WAVE does not silently generate one-less
and one-more values. An empty alternatives array requests no changes for that
experiment. An alternative equal to the original setting adds no case because
the baseline already covers it; duplicate alternatives within an experiment
are rejected. An empty list *inside* the alternatives array is itself a
replacement value where the field accepts lists.

For example, these are individual entries that can appear in `experiment`:

```json
[
  {"event_id": 1, "minimum_occurrences": [0, 1, 2]},
  {"event_id": 1, "maximum_occurrences": [0, 1, 2]},
  {"event_id": 1, "locked_starts": [[0], [2], []]},
  {"event_id": 1, "forbidden_intervals": [[[0, 3]], [[0, 4]], []]},
  {"event_id": 1, "dependencies": [[{"antecedent": 2}], []]},
  {"event_id": 2, "resource_id": 1, "offset": 0, "resource_deltas": [-3, -2]}
]
```

- `minimum_occurrences: [0, 1, 2]` separately tests a minimum of zero, one,
  or two starts. `maximum_occurrences` separately tests each upper limit;
  a maximum of zero forbids the event.
- `locked_starts: [[0], [2], []]` separately requires a start at 0, requires
  a start at 2, or clears this event's locks. Locks permit additional starts.
- Each candidate under `forbidden_intervals` is a complete list of intervals.
  Each candidate under `dependencies` is a complete list of prerequisite rules.
  `[]` clears the selected event's list.
- `resource_deltas: [-3, -2]` separately replaces the specified offset with
  -3 or -2. Other offsets and resources retain their original effects. Use
  `resource_use_profiles` to add a previously absent resource profile.

Use a `null` alternative to remove a final requirement, a maximum-occurrence
limit, or a selected resource-use profile. For example,
`{"resource_id": 1, "final_minimum_levels": [1, null]}` tests a final minimum
of 1 and removal of that minimum. `null` is not a general way to clear every
field; use the explicit empty list for list-valued requirements.

An event set uses `"event_ids": [1, 2]` in place of `event_id`; its occurrence
limit counts the combined starts across the distinct event IDs. A resource
maximum limits its level; increasing it neither adds initial resource nor
permits an event ID to overlap itself.

Dependency rules use the ORCAS shape
`{"antecedent": 2, "delay": 0, "one_time_gate": true}`. Only `antecedent` is
required. Omitted `delay` means wait for completion; an explicit delay is
measured from the antecedent's start. `one_time_gate` defaults to false.

Final requirements apply after effects at the final boundary. Horizon changes
keep calendar times absolute. WAVE intersects each forbidden window with
`[0,T)` for a positive-duration event or `[0,T+1)` for an instantaneous event,
where `T` is the new horizon. It discards empty intersections. An explicitly
authored empty or reversed interval is invalid.

For example, `[2,5)` forbids an instantaneous event at ticks 2, 3 and 4.
Shorten the horizon to 3 and WAVE writes `[2,4)`, preserving the ban at 2 and 3.
Shorten it to 2 and `[2,3)` still forbids tick 2. At a horizon of 1, none of
the forbidden ticks remain and WAVE drops the interval. For a positive-duration
event, shortening the horizon to 2 clips `[1,4)` to `[1,2)`.

Existing locks and final requirements remain in force. A lock that no longer
fits is invalid. Shortening an event's duration also keeps its locks at their
original times. WAVE does not assume that horizon changes are monotone.

`combine` supports pairs, not triples. A pair that overwrites the same model
field is rejected; this includes combining a whole event alternative with an
individual profile change to that same event. WAVE does not silently adjust
other bounds to make a requested change valid.

## Run every example

Each study uses the same original model:

| Study | Purpose | Planned cases |
|---|---|---:|
| [study.json](../problems/wave/study.json) | Initial levels, combinations, and value-preserving reductions. | 16 |
| [profile_study.json](../problems/wave/profile_study.json) | Independent event/resource profiles. | 5 |
| [event_study.json](../problems/wave/event_study.json) | Two complete event alternatives. | 3 |
| [constraint_study.json](../problems/wave/constraint_study.json) | Bounds, final requirements, horizon, counts, profiles, single deltas, windows, locks, prerequisites, and a shorter event. | 22 |

```bash
python3 wave.py problems/wave/model.echo problems/wave/profile_study.json --preview
python3 wave.py problems/wave/model.echo problems/wave/profile_study.json
python3 wave.py problems/wave/model.json problems/wave/event_study.json
python3 wave.py problems/wave/model.json problems/wave/constraint_study.json
```

The constraint study distinguishes a resource change from a requirement change.
A final R minimum of 1 still permits the basic event; a minimum of 2 prevents
it. Forbidding the basic event throughout the horizon lowers the optimum to
zero. Requiring the premium event makes the original resource levels
infeasible. Requiring a basic start while setting its maximum count to zero
also makes that combined case infeasible. These are meaningful case outcomes.

## Interpret the report

An optimal case has an exact score. A merely feasible schedule establishes a
lower bound on the optimum, and a solver best bound supplies an upper bound.
For baseline bounds `[L0,U0]` and case bounds `[L1,U1]`, the change in optimal
utility lies within `[L1-U0, U1-L0]`. Missing information stays unknown.
Subtracting two unfinished schedules' scores does not prove a change's value.

ORCAS saves a proven optimum's upper bound as the validated integer score.
Unfinished solves retain finite fractional upper bounds. WAVE preserves that
reported `best_bound`, then rounds it down when constructing utility intervals
because all achievable utility values are integers. For example, a bound of
`15.9` implies an integer upper bound of `15`; a bound of `-6.2` implies `-7`.
When reading native ORCAS output, WAVE rejects an upper bound below the incumbent,
even by one floating-point step, rather than accepting contradictory evidence.

A validated score at or above `target` proves that target reachable for that
case. An upper bound below it proves it unreachable there. An unfinished search
alone proves neither. A reported improvement threshold is the nearest
**tested value** in either direction proved to improve utility; unresolved
nearer samples remain identified. It does not prove that untested values or
combinations cannot do better. Initial levels, duration, and event profiles
need not have monotone effects when upper bounds and final requirements apply.

For a pair, the interaction is `f11 - f10 - f01 + f00`: the joint improvement
beyond the individual improvements. WAVE uses all four cases' bounds before
claiming positive or negative interaction. In the starting-level example the
exact interaction at 4/4 is `25 - 10 - 10 + 10 = 15`.
Positive interaction does not necessarily mean an overall utility gain:
reducing both levels to 1 loses 10 in total, while either individual reduction
also loses 10. Their interaction is positive because the two losses do not add
together. The terminal shows interaction and total utility change separately.

The reduction summary covers lower initial resource levels, lower resource
maximums, and shorter horizons. Every other experiment still receives a
utility-preservation assessment. These results do not imply monetary savings.
A retained baseline score is a proven retained optimum only when the baseline
was itself proved optimal.

The JSON report gives each case a `target_status` and `preservation_status`:
`attained`, `excluded`, or `undetermined` where applicable, with separate invalid
and failed-case outcomes. Its `utility_interval` and `delta_interval` contain
`lower` and `upper` bounds. Interaction results also carry intervals; reduction
summaries identify tested candidates and non-dominated choices. The `study`
field uses the same public `experiment`/`combine` format as the input.

| Case status | Meaning |
|---|---|
| `optimal` | A validated schedule and proven optimal utility. |
| `feasible` | A validated schedule; optimality remains unproved. |
| `infeasible` | The solver proved that no valid schedule exists. |
| `unknown` | The solve was inconclusive, including a case stopped during solving. |
| `invalid_model` | The proposed change produced an invalid ORCAS model. |
| `error` | Validation/solver execution or result processing failed. |
| `unbounded` | The backend reported an unbounded objective. |
| `not_run` | The case could not reach the solve within the overall budget. |

An invalid transformed model is recorded and other cases can continue. A
malformed study or invalid baseline is rejected before experiments begin.
An unfinished or failed solve never becomes a claim of proven infeasibility.

## Control the work

Defaults are a five-second per-case solver limit, a 60-second overall study
budget, and at most 200 planned cases. Override them with `--time-limit`,
`--budget`, and `--max-cases`. Planning rejects oversized studies before
materializing the case models. Cases run sequentially: baseline, individual
alternatives in study order, then combinations in study order. A short overall
budget may leave later cases unstarted.

The overall budget begins after study loading and baseline model validation;
it includes each case's validation and solve. It can stop a case before its
nominal solver limit expires. Input validation has its own 60-second timeout.

`--backend` accepts `cp_sat`, `cbc`, `highs`, `glpk`, or `scip`. `--threads`
follows the selected adapter's support; CBC and GLPK reject a nonzero thread
setting. `--seed` is CP-SAT-only. The same case definitions and checks apply
across backends, but a backend can fail to establish an outcome another proves.
The bundled constraint study has 19 optimal cases and three infeasible cases
on all five backends, including GLPK. WAVE preserves an actual backend failure
as an error instead of declaring that case infeasible.

Compatible starts from the newly validated baseline are reused as soft
guidance. Explicit locks continue to constrain each case unless an experiment
changes them. WAVE validates models and checks resulting schedules through the
same ORCAS paths as ordinary solves.

## Scope of this implementation

WAVE evaluates the alternatives you supply. It does not generate ranges,
adaptively search between supplied values, allocate extra solve time to
promising cases, or search triples and larger combinations. It does not infer
monetary costs or optimize a complete Pareto frontier. Utility definitions and
caps remain those of the original model so the scores stay comparable.

WAVE replans each changed model. Replaying an unchanged old schedule under
changed conditions is a separate stress-test question. Executed history,
in-progress events, probabilistic risk, and coarse-to-fine time compression
remain separate work.
