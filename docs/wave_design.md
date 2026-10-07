# WAVE: decision analysis around ORCAS

This is a proposal for discussion. WAVE is not implemented by this patch.

ORCAS chooses a schedule for stated requirements. WAVE would explore changes to
those requirements and explain which changes are worth making. The first useful
deliverable is a comparison table and selected schedule comparisons; the analysis
should remain usable without a graphical interface.

## Questions it should answer

| Analysis | Decision it supports |
|---|---|
| Marginal gains and losses | What does changing one resource initial/min/max level, event delta, or horizon tick buy or cost? |
| Thresholds | How far must a parameter change before achievable utility increases? |
| Interactions | Which pair of changes unlocks value neither delivers alone? |
| Target seeking | What combinations of changes can reach a specified score? |
| Resource/time reductions | How far can initial levels, maximum bounds, or horizon be reduced while retaining a chosen utility floor? |
| Tradeoffs | Which changes remain worthwhile across resource levels, horizon, declared costs, and utility? |
| Stress and recovery | Does this plan remain valid with lower initial levels, tighter bounds, or delayed starts, and what can replanning recover? |

Start with a baseline and plus/minus-one sweeps. Extend promising dimensions
around score jumps, then test selected pairs. A discrete scheduling problem can
have long flat regions and abrupt jumps: zero local gain does not establish that
a resource change is useless. A resource reaching its bound also does not by
itself establish that relaxing that bound would improve utility. Gains and losses
are not necessarily symmetric: adding one unit may do nothing while removing one
loses an entire useful event.

Example: resources R and S each start at 1, have minimum 0 and maximum 5. One
optional event consumes 2 units of each at its start and earns utility 10; it can
occur at most once and fits inside the horizon. Baseline utility is 0. Raising
R's initial level alone to 2 still earns 0; raising S alone also earns 0. Raising
both permits utility 10.
This is complementarity: the joint gain exceeds the sum of the individual gains.
With S already at 2, R's initial level has a threshold at 2. The conclusion comes
from feasible schedules and objective bounds, not merely from seeing a low level
in a resource plot.

Target seeking should return alternative ways to achieve the target. It needs
declared costs before calling one change cheaper than another. For example, two
tested scenarios might reach the same target with either two additional units of
R's initial level or three additional horizon ticks. Neither dominates on those
two measures, and their units have no inherent exchange rate. Without costs,
show the non-dominated choices: no other tested choice does at least as well on
every declared measure and strictly better on one. A frontier is provisional
where objective bounds still overlap. Findings within explored scenarios are not
proofs that no better combination exists anywhere in the allowed search space.

Also search in reverse: which reduced initial levels, tighter maximum bounds, or
shorter horizons still attain the current proven optimum or a chosen utility
floor? This identifies requirements that can be reduced without sacrificing the
stated outcome. If the baseline is only feasible, call its score a retained floor,
not an optimum. Joint reductions may compete, so show a frontier rather than
assuming independently safe reductions remain safe together. Report parameter
reductions directly; monetary savings require declared costs.

## Use ORCAS's actual model dimensions

A dimension needs a name, units, allowed values, and an explicit model change.
Initial levels, bounds, and event deltas are independent inputs. WAVE should not
silently change one when asked to change another. A declared combined experiment
may change several, but must explain the combination.

| Dimension | Meaning, with all other inputs fixed |
|---|---|
| Resource initial level | Change the starting level; this does not change its minimum or maximum. A higher initial level can help a lower-bound constraint but conflict with an upper bound or exact final level. |
| Resource minimum | Change the lowest permitted level at every boundary. Lowering it relaxes the envelope; raising it tightens it. It does not add initial units. |
| Resource maximum | Change the highest permitted level at every boundary. Raising it relaxes the envelope; it does not fill the resource. |
| Event resource delta/profile | Change signed integer additions or removals at specified offsets. Deltas change levels; they are not samples of the level itself. A change may help one bound while hurting another or a terminal requirement. |
| Event duration | Change when an event finishes and how long it prevents overlap with itself. Supply each affected resource profile explicitly at the new length `duration + 1`, including its completion delta. |
| Simulation horizon | Change how many ticks may be scheduled, preserving the tick unit and event durations. This is distinct from changing time resolution or allowing more solver time. |

Duration experiments require a stated profile policy: for example, move a
completion delta to the new completion boundary while keeping specified interior
deltas, or supply an entirely new profile. Never silently interpolate, truncate,
append zeros, or assume that total resource effect stays constant. Changing
duration can also change whether windows, dependencies, and locked starts fit.

Horizon experiments need a calendar policy. A reasonable first default keeps
calendar times absolute and intersects forbidden intervals with the new horizon;
it does not scale or invent repeated windows. Locks and final requirements stay
in force. A commitment that no longer fits is reported under ORCAS's existing
invalid/infeasible rules. Changing the horizon does not shift event windows;
extending a calendar pattern needs an explicit transformation.

Final exact/min/max levels, forbidden windows, occurrence limits, dependencies,
batches, and start locks are additional constraint dimensions. They can be useful
experiments, but relaxing a required final reserve or prerequisite is a change to
the requirements, not a gain from additional resource units. An event ID still
cannot overlap itself; raising a resource maximum does not relax that rule.

Utility and utility caps are optional scoring dimensions. Their changes answer
which schedules a different value system favors. Use a common reference scoring
policy, including its caps, before comparing their schedules with resource
experiments; a larger scoring scale is not evidence of additional achieved value.

## Keep comparisons truthful

For maximization, a validated feasible score is a lower bound on the optimum;
the solver's best bound is an upper bound. If baseline bounds are `[L0,U0]` and
scenario bounds are `[L1,U1]`, the change in optimal score is within
`[L1-U0, U1-L0]`. Exact optima make this interval a single value. Missing bounds
remain unknown. Infeasible, invalid, and unfinished scenarios are distinct.

A validated score at or above a target proves the target attainable in that
scenario. An upper bound below it proves unattainability there. A timeout proves
neither. Binary search requires a monotone transformation: increasing a resource
maximum or decreasing its minimum with all other inputs fixed relaxes constraints;
changing initial levels or duration is not automatically a relaxation.

Interactions also need uncertainty bounds. With optima `f00`, `f10`, `f01`, and
`f11` for baseline, either individual change, and both, the extra joint value is
`f11 - f10 - f01 + f00`. If their optimum intervals are `[Lij,Uij]`, its interval
is `[L11-U10-U01+L00, U11-L10-L01+U00]`. Call an interaction positive only when
that interval excludes zero on the positive side; different solve gaps can
otherwise manufacture apparent complementarity.

Give WAVE a total compute budget as well as per-solve limits. Spend more on cases
whose bounds could change the decision; stop investigating cases already ruled
out by those bounds. Reuse compatible validated schedules as hints. More solve
time changes confidence or the best schedule found, not the underlying optimum.
Alongside utility, show which event counts/times changed and which resource bounds
became limiting or gained headroom. Those observations explain a result without
claiming that a tight bound alone proves the cause.

## Stress analysis is two separate questions

First replay the existing plan against the changed conditions. Then optionally
replan under the same change and compare recovered value and altered commitments.
Those results distinguish a fragile plan from a situation that is recoverable.
Start with declared changes to initial levels, bounds, windows, or complete event
profiles. Probabilities and expected-value claims require explicit probability
inputs. A different optimum after freely replanning does not show that the
original schedule itself withstands the change.

## Suggested order

1. Selected initial/min/max, profile, and horizon dimensions; marginal table,
   honest bounds, and selected Sonar comparisons.
2. Threshold/target search and pairwise interactions using the same experiments.
3. Stress/recovery analysis and operational replanning once in-progress events and
   the executed past have explicit semantics.

Compression remains a later project: translate a coarse schedule back to the
original model, validate it, and use it as guidance for the detailed solve.
