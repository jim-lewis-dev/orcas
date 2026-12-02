# Cooperative search benchmarks

Compare each computer alone, both computers running independently (`portfolio`),
and both exchanging discoveries (`shared`). The portfolio control uses the same
per-worker search settings as sharing. It separates the benefit of communication
from the benefit of simply having another computer search.

| Case | Scheduling structure | Reference |
| --- | --- | --- |
| `satellite` | Resource flows, availability windows, coupled activities | Known optimum 400 |
| `production` | 18 orders, 54 events, renewable capacity, prerequisites, release times and deadlines | Optimum unknown |
| `furnished_room` | Coverage, obstacles and repeated movement | Known optimum -34 |

Production is an original deterministic fixture, not a published benchmark.
Fabrication and assembly each have two stations; inspection has one. Four people
are shared across events. Orders earn different rewards only after inspection
within the 90-tick shift. Each event can occur at most once. A simple witness
completes order 1 at ticks 0, 7 and 13, earns 80, and finishes at tick 15.
The witness is checked in tests and is not supplied to benchmark solves.

A fresh local eight-thread, 60-second production pilot found utility 1263 with
upper bound 1361. That establishes this fixture was nontrivial on that run; it is
not a speed claim or a runtime guarantee. The suite covers different structures
but does not establish how frequently they occur in users' workloads. Keep a
separate problem/seed set when tuning search settings to check generalization.

From the repository root, preview without submitting anything:

```bash
.venv/bin/python tools/benchmark_cooperative.py --suite \
  --workers worker-a worker-b --seeds 1 --plan
```

Run the first comparison across all three families:

```bash
.venv/bin/python tools/benchmark_cooperative.py --suite \
  --workers worker-a worker-b --seeds 1 \
  --threads 8 --time-limit 900
```

This is 12 sequential runs with a maximum of three active wall-clock hours plus
startup/communication time. Runs stop earlier when proved. For stronger evidence,
repeat with `--seeds 1 2 3`; its worst-case budget is nine hours. All workers should
be idle before testing. Use `--cases satellite production` to select families or
pass a single model path instead of `--suite`. Increase `--time-limit` when proofs
remain out of reach. The fixed budget is identical for all comparison modes.

Inputs are frozen once and copied unchanged to all runs. Embedded solutions are
removed by default; `--use-hint` retains the same input schedule for every run.
The native solver never receives the known optimum or target values. Each case
uses the same thread count per computer. Two-computer runs therefore consume more
total CPU than single-computer runs. Run order rotates across seeds and models.

`summary.txt` gives the results; `results.json` records input hashes, commands,
progress, time to first feasible answer, selected score targets, time to proof,
active time, available sharing counters and connection interruptions. The summary's
`IMPORTS` column counts discoveries actually accepted by the native solver, not
just messages sent or received. Any rejected sharing data is highlighted and
excludes that run from proof-time ratios until investigated. Discovery
times are observed at the client, including polling and communication delay.
They are not claimed to be exact native discovery timestamps.

Timeouts are marked as censored. A feasible answer equal to a known optimum is
still not a solver proof. Proof-time ratios appear only when both paired runs
prove the same optimum; objective ratios are never reported as speedup. Runs
finishing in under five active seconds are flagged as correctness checks.
Large result schedules are removed after measurements are extracted; add
`--keep-results` to retain them. Prepared inputs, logs and measurements remain.
Ctrl-C stops the benchmark client and prints a command to stop its remote job;
as with ordinary remote monitoring, detaching does not cancel the solve.
