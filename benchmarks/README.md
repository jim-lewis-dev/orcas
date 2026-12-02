# Cooperative search benchmarks

Measure whether sharing discoveries helps CP-SAT, using the same computers,
thread counts, participant seeds, frozen inputs and time budgets.

| Mode | Discoveries shared |
| --- | --- |
| `portfolio` | None; the two-computer control |
| `solutions` | Validated schedules, or their objective cutoffs when a schedule cannot enter the presolved model |
| `bounds` | Global proof bounds |
| `shared` | Both channels |

Each sharing mode is compared primarily with `portfolio`. Single-computer runs
provide context for the benefit of an additional computer. They run concurrently
on separate computers; each cooperative run then occupies its own wave. No wave
oversubscribes a worker. Mode order rotates across problems and seeds.

| Problem | Structure | Reference |
| --- | --- | --- |
| `satellite` | Resource flows, availability windows and coupled events | Optimum 400 |
| `production` | 18 orders, 54 events, renewable resources, precedence and deadlines | Optimum unknown |
| `furnished_room` | Coverage, obstacles and movement | Optimum -34 |

Production is an original deterministic fixture. Fabrication and assembly each
have two stations, inspection has one, and four people are shared across events.
Rewards require completing inspection within a 90-tick shift. A checked witness
completes order 1 at ticks 0, 7 and 13 for utility 80; it is not supplied as a hint.
These are three instances, not a representative sample of every scheduling
workload. Repeated seeds measure variation within these instances.

Preview and save the complete plan without submitting jobs:

```bash
.venv/bin/python tools/benchmark_cooperative.py --suite \
  --workers worker-a worker-b --threads 8 \
  --seeds 1 2 3 --time-limit 900 --plan
```

The printed directory contains frozen inputs and the plan. Start that exact plan:

```bash
.venv/bin/python tools/benchmark_cooperative.py --resume build/PRINTED_DIRECTORY
```

The full default plan has 54 comparison runs in 45 waves, plus three measured
warmup runs in two waves. Its maximum active wall budget is 11 hours 16 minutes;
proofs stop early, while startup, queuing and communication add overhead. Use
`--cases satellite production`, fewer `--seeds`, or a different `--time-limit`
when preparing a smaller plan. `--modes` selects sharing variants; single-worker
baselines are always included. Keep the workers free of unrelated solves.

Initial warmups use the first selected problem: both computers independently,
then together with sharing, for up to 30 seconds each wave. Their full measurements
are retained separately, including progress and imports. They are not labelled
cold-cache runs, and caches are never flushed. `--warmup-seconds 0` disables them.
Warmups have a shorter budget and are excluded from the main paired ratios.

Eight threads per computer is the default. Single-worker runs use the requested
seed; cooperative worker `i` uses `(seed + 104729 * i) % 2147483648`. The same
allocation is used in all four cooperative modes and recorded in each case.
Prepared inputs are identical, and embedded solutions are removed unless
`--use-hint` is selected. Targets and known optima are checked by the benchmark;
they are never passed to the solver.

`summary.txt` shows final scores and bounds, first-answer and proof times, target
times, interruptions, and each worker's accepted schedule, cutoff and bound
imports. A cutoff import is not a complete schedule import. `results.json`
retains exact commands, settings, seeds, input hashes, case order, warmup data,
progress and structured worker reports. Missing telemetry is unavailable, not
zero. Full result schedules are discarded unless `--keep-results` is selected;
logs, reports and measurements remain.

Times are observed at the client and include communication and polling. Active
solver time is separate. Unfinished proofs and unreached targets are censored,
not assigned invented completion times. Ratios exclude invalid runs, monitoring
interruptions, resumed measurements, missing sharing telemetry and proofs under
five active seconds. Zero native imports cannot establish a sharing benefit.
Repeated-pair medians show how many pairs completed; they are descriptive,
not a general speedup guarantee. The next tuning step should follow the observed
channel-specific imports and results, with separate held-out problems later.

Ctrl-C detaches every client in the current wave without cancelling remote jobs.
The benchmark prints commands to inspect or stop those jobs. `--resume` skips
completed cases and reattaches unfinished cases to their recorded worker session;
it never resubmits an uncertain job. A missing receipt, replaced worker session,
still-running client or failed validation requires inspection before continuing.
Settings and frozen inputs stay unchanged.
Resume also requires the plan's original Git revision; a changed or unverifiable
revision requires a new plan so measurements from different code are not mixed.

Rebuild an old report from its existing logs and measurements without solving:

```bash
.venv/bin/python tools/benchmark_cooperative.py --reanalyze build/PRINTED_DIRECTORY
```

This corrects interruption counts from older log messages and preserves the
original settings and timings. In particular, 16-thread evidence stays 16-thread
evidence. Older reports without a saved plan can be reanalyzed but not resumed.
