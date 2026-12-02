# Cooperative search benchmarks

Test whether exchanging discoveries improves CP-SAT, and which exchange channel
helps. The primary control is the same two computers searching independently,
with identical inputs, thread counts, participant seeds and budgets.

| Mode | Discoveries imported into each search |
| --- | --- |
| `portfolio` | None; the two-computer control |
| `solutions` | Validated schedules, or objective cutoffs when a complete schedule cannot enter the presolved model |
| `bounds` | Global objective proof bounds |
| `shared` | Both channels |

Each computer also runs alone. Those comparisons measure the benefit of using
another computer, not the isolated effect of sharing. Single-computer baselines
run concurrently on separate computers; each cooperative run gets its own wave.
The experiment does not exchange learned clauses or variable-domain bounds.

All five problems are included:

| Problem | What it exercises | Reference |
| --- | --- | --- |
| `satellite` | Resource flows and windows; finding better schedules after an early tight bound | Optimum 400 |
| `production` | Profitable order selection, precedence, shared capacities and deadlines | Optimum unknown |
| `furnished_room` | Complete coverage, return to dock, and proving minimum movement | Optimum -34 |
| `furnished_room_hard` | Large room; first complete route, then less repeated movement | Feasible -188; optimum unknown |
| `furnished_room_rewards` | Large room; improve partial coverage, then reduce movement | Feasible 28153; optimum unknown |

Satellite tests whether schedule/cutoff exchange helps when proof bounds already
agree. Production tests the two channels on a richer sequence of utilities and
resource tradeoffs. The furnished room tests finding and proving a shortest
complete route; it is the original 6x6 example, not the larger reward experiment.
Five instances cannot establish a general speedup across scheduling workloads.
Repeated seeds measure variation within these instances.

The two large rooms are the original archived 12x14 models: 26 furniture cells,
142 accessible cells, a 200-tick horizon and return to dock. The hard model
requires every floor cell to be visited; its utility is minus the move count.
The reward model gives 201 points for the first visit to each non-dock floor
cell and charges one point per move. Revisits earn no additional reward, and
partial coverage is feasible. Neither fixture contains an embedded solution.
The validated 188-move route and reward score 28153 are reference milestones,
not hints submitted to the solver or claims of optimality. The archived reward
encoding is preserved exactly; regenerating it with a newer wayfinder would
change its search formulation. These are benchmark fixtures, not new public
showcase examples.

Production is a deterministic 18-order, 54-event fixture. Fabrication and assembly
each have two stations, inspection has one, and four people are shared across
operations during a 90-tick shift. Only completed inspections earn utility. A
checked witness earns 80; it is not supplied as a hint.

Preview and save the full experiment without submitting jobs:

```bash
.venv/bin/python tools/benchmark_cooperative.py --suite \
  --workers worker-a worker-b --threads 8 \
  --seeds 1 2 3 --time-limit 900 \
  --warmup-seconds 30 --warmup-repeats 3 --order-seed 1729 --plan
```

Start the exact plan in the directory printed by that command:

```bash
.venv/bin/python tools/benchmark_cooperative.py --resume build/PRINTED_DIRECTORY
```

This is **90 comparison runs in 75 waves**, plus seven measured warmup runs in
four waves. The maximum active wall budget is **18 hours 47 minutes**, with
startup, queuing and communication added. Proofs stop early. Keep the selected
workers free of unrelated solves. The 900-second limit is an observation window,
not a guarantee that every run will prove optimality.

Warmup comprises three identical single-computer repetitions on each host,
with the hosts running concurrently, followed by one shared repetition. Each
uses the first selected problem and a 30-second budget. All warmup scores,
bounds, timings, progress and imports are retained separately. These are initial
measurements, not guaranteed cold-cache runs; caches are never flushed. A faster
repeat alone does not distinguish warming from search variation. Warmups do not
enter the main paired comparisons.

Problem/seed blocks and the waves within them use a reproducible randomized
order, frozen in the saved plan by `--order-seed`. This is not a claim of a
balanced Latin-square design. The order seed is separate from solver seeds.
Single-computer runs use the requested solver seed; cooperative worker `i` uses
`(seed + 104729 * i) % 2147483648`. All four cooperative modes use that same
allocation, recorded per case. Inputs are frozen, embedded solutions are removed
by default, and targets and known optima are never passed to the solver.

`summary.txt` shows scores, bounds, first-answer and proof times, target times,
interruptions, and each worker's accepted schedule, cutoff and bound imports.
`results.json` retains exact commands, applied and requested settings, seeds,
input hashes, case order, warmup data, progress and worker reports. A cutoff
import is not a complete schedule import. Zero-import runs remain in the
comparison; missing telemetry is unavailable, not zero. A received message or
an import count alone does not establish a performance benefit.

Stored trajectories also give client-observed wall checkpoints at 60, 300 and
600 seconds and the chosen limit, when applicable. These compare the same
observation time, including startup, network and polling delay. An early proof
remains valid at later checkpoints; an early unproved termination is not
extrapolated. Final scores at the active-time limit and wall checkpoints are
different measurements. Score ratios are never reported as speedup.

Timeouts, runs without a feasible answer, and unavailable proofs remain visible.
An unfinished proof has no measured completion time. Clean timing comparisons
require valid results and complete worker health and sharing telemetry. They
exclude monitoring interruptions, participant communication failures, search
restarts, lease losses, replaced worker sessions, resumed measurements and
proofs under five active seconds. Excluded outcomes remain in the report.
Repeated-pair summaries state how many pairs completed; they are descriptive,
not a universal speedup guarantee.

Ctrl-C detaches every client in the current wave without cancelling remote jobs.
The benchmark prints commands to inspect or stop them. `--resume` skips finished
cases and reattaches unfinished cases to their recorded worker session; it never
resubmits an uncertain job. Missing receipts, changed sessions, still-running
clients or failed validations require inspection. Frozen inputs, settings and
the Git revision must match the saved plan.

Rebuild an existing report from its logs and measurements without solving:

```bash
.venv/bin/python tools/benchmark_cooperative.py --reanalyze build/PRINTED_DIRECTORY
```

Original settings and timings are preserved: 16-thread evidence stays 16-thread
evidence. Older reports without a saved plan can be reanalyzed but not resumed.
Full result schedules are removed unless `--keep-results` was selected; logs,
structured reports and measurements remain.

Methodological background: [Beiranvand, Hare and Lucet](https://arxiv.org/abs/1709.08242)
discuss test selection, fair comparisons and reporting limitations;
[Hoos and Stutzle](https://arxiv.org/abs/1301.7383) explain why randomized-search
runtime distributions and unfinished runs matter. [Berthold and Csizmadia](https://optimization-online.org/wp-content/uploads/2020/07/7910.pdf)
motivate examining solution quality over time rather than ranking solvers solely
at an arbitrary cutoff. ORCAS records trajectories and checkpoints; it does not
implement their confined primal integral or infer a runtime distribution from
three samples.
