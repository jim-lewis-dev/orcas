# WAVE: decision analysis around ORCAS

This is a proposal for discussion. WAVE is not implemented by this patch.

ORCAS chooses a schedule for stated requirements. WAVE would explore changes to
those requirements and explain which changes are worth making. The first useful
deliverable is a comparison table and selected schedule comparisons; the analysis
should remain usable without a graphical interface.

## Questions it should answer

| Analysis | Decision it supports |
|---|---|
| Marginal gains and losses | What does one more machine or tick buy? What does losing one cost? |
| Thresholds | How much additional capacity is needed before another useful job fits? |
| Interactions | Which pair of changes unlocks value neither delivers alone? |
| Target seeking | What combinations of changes can reach a specified score? |
| Tradeoffs | Which choices remain worthwhile across resource use, deadline, cost, and score? |
| Stress and recovery | Does this plan survive a delay or failed machine, and what can replanning recover? |

Start with a baseline and plus/minus-one sweeps. Extend promising dimensions
around score jumps, then test selected pairs. A discrete scheduling problem can
have long flat regions and abrupt jumps: zero local gain does not establish that
a resource is useless. A resource reaching its bound also does not by itself
establish that more of it would improve utility.

Example: one extra machine may add zero utility and one extra tick may add zero,
while both together permit a valuable job. Interactions should be reported as
the joint improvement beyond the sum of the separate improvements.

Target seeking should return alternative ways to achieve the target. It needs
declared costs before calling one change cheaper than another; machine counts
and time steps are not naturally interchangeable units. Without costs, show the
non-dominated choices: no other tested choice does at least as well on every
declared measure and strictly better on one. Keep proofs of global claims
separate from findings within the scenarios actually explored.

## Define physical changes explicitly

A WAVE dimension must have a name, units, allowed values, and a declared mapping
to model changes. Arbitrary JSON fields do not reliably represent independent
physical controls.

- **Renewable machine count:** changing the count may change initial availability,
  its capacity bound, linked final return requirements, and the number of
  simultaneous action copies available. These relationships must be declared.
- **Consumable stock:** adding initial fuel differs from enlarging tank capacity.
  Both are useful dimensions, but they answer different questions.
- **Event availability:** enabling a method or relaxing an occurrence limit can
  expose a new scheduling choice. This differs from adding a physical resource.
- **Deadline:** changing the horizon leaves the time unit and event durations
  fixed. Calendar windows remain absolute; forbidden windows are intersected
  with the new horizon. Locks and terminal requirements are not silently dropped.
  A commitment that no longer fits makes that scenario invalid or infeasible,
  according to the same model rules used by ORCAS.

The present scheduler prevents one event ID from overlapping itself. Its
two-washer example has two wash-event IDs. Raising washer availability to three
alone cannot represent three concurrent washes. Native concurrent copies are
therefore a useful next modeling extension for honest machine-count experiments.
Duplicating an event also requires preserving the intended aggregate occurrence
limits and dependencies; blind cloning would change the problem.

## Keep comparisons truthful

For maximization, a validated feasible score is a lower bound on the optimum;
the solver's best bound is an upper bound. If baseline bounds are `[L0,U0]` and
scenario bounds are `[L1,U1]`, the change in optimal score is within
`[L1-U0, U1-L0]`. Exact optima make this interval a single value. Missing bounds
remain unknown. Infeasible, invalid, and unfinished scenarios are distinct.

A score at or above a target proves the target attainable. An upper bound below
it proves unattainability. A timeout proves neither. Binary search across a
dimension is justified only when its declared transformation is monotone.

Give WAVE a total compute budget as well as per-solve limits. Spend more on cases
whose bounds could change the decision; stop investigating cases already ruled
out by those bounds. Reuse compatible validated schedules as hints. More solve
time changes confidence or the best schedule found, not the underlying optimum.

Resource comparisons should use a fixed utility definition. Experiments that
change utility weights should show how the chosen schedules score under a common
reference objective, so a changed scoring scale is not mistaken for extra value.

## Stress analysis is two separate questions

First replay the existing plan against the changed conditions. Then optionally
replan under the same change and compare recovered value and altered commitments.
Those results distinguish a fragile plan from a situation that is recoverable.
Start with declared scenarios such as a delay or a missing machine; probabilities
and expected-value claims require explicit probability inputs.

## Suggested order

1. Explicit dimensions, marginal table, honest bounds, and selected Sonar comparisons.
2. Threshold/target search and pairwise interactions using the same scenario machinery.
3. Stress/recovery analysis and operational replanning once in-progress events and
   the executed past have explicit semantics.

Compression remains a later project: translate a coarse schedule back to the
original model, validate it, and use it as guidance for the detailed solve.
