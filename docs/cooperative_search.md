# Cooperative CP-SAT search

The `feature/cooperative_search` branch runs one problem on several computers.
It is experimental. Correctness tests and measured performance are separate
requirements; successful coordination alone does not establish a speedup.
Keep all clients and workers on the same build.

## Run a shared job

With the broker configured and two workers running:

```bash
orcas-remote run problems/capture_data/problem_statement.echo \
  --workers worker-a worker-b --threads 16 --time-limit 900
```

`--workers` selects participating workers, separated by spaces. The first also
supervises the job unless `--supervisor NAME` overrides it. Use registered names
from `orcas-remote workers`. The run prints the selected supervisor. An ordinary
single-computer run uses `--worker NAME` or the saved default.

The supervisor must answer before submission. An unavailable supervisor causes
an error; another worker is not silently selected. This applies to both the
first-listed default and an explicit `--supervisor`. Once accepted, available
participants can start while others join later. There is no supervisor failover
or durable recovery after a supervisor restart.

Supervision is a role of the existing worker service, not an extra solver
process. Include the supervisor in `--workers` if it should also search.
The client computer only searches when its worker is listed.

`--threads` is the count **per participating computer**. Omit it or use `0` for
automatic selection. Each computer needs memory for its own complete model;
this feature does not pool RAM. Continuous cooperation currently supports
CP-SAT. All five backends remain available for ordinary single-worker solving.

The limit applies to the whole shared job. Its active clock estimates periods
when at least one participant is running; simultaneous work is counted once.
Queue waits and confirmed pauses are excluded. A last-known running participant
continues consuming the budget during connection loss. Summed worker time is
reported separately: two workers running for 120 seconds can consume 240
worker-seconds. Native searches continue until completion, stop, or the shared
budget; they are not restarted every minute.

## Information exchanged

The default `--cooperative-strategy shared` starts full-model CP-SAT searches
immediately, with reproducibly different seeds on the selected workers. Each
keeps CP-SAT's own portfolio, presolve, and accumulated search information.
Workers exchange improvements while those native searches continue:

- Feasible schedules are validated before their assignments and objective are
  imported. A better schedule improves the shared score and can tighten the
  objective threshold used by the other search.
- Globally valid objective bounds tighten the shared proof bound. Full-model
  searches solve identical requirements, so their upper bounds can be combined
  by taking the smallest. Bounds from restricted subproblems cannot be used
  this way.
- Updates are monotonic, revisioned, and sent only when new information is
  available. Polling does not resend an unchanged full schedule.

The bridge validates original-model variable assignments and handles their
mapping into CP-SAT's presolved model. An assignment enters the native solution
repository only when that mapping is complete and validates with the same
objective. Otherwise, a valid original schedule can still tighten the active
objective cutoff and is retained for the final result. The import counters
distinguish those effects. Presolve remains enabled.

Proof bounds come from the selected workers solving the same model; the bridge
checks their numeric range and consistency with known schedules, not independent
proof certificates. It does not broadcast arbitrary learned
clauses or assume independently presolved variable numbers are interchangeable.
A network connection transports information; native import is what makes it
useful to a running search.

Live status reports imported schedules, tightened cutoffs, and imported proof
bounds. These counters show that information reached the native search. They
are not themselves evidence that the exchange improved solve time. The
benchmark includes a no-sharing control to measure that difference.

## Inspect and control the shared job

Use the parent number printed by `run` and its supervisor:

```bash
orcas-remote list --all --live
orcas-remote status JOB --supervisor worker-a --live
orcas-remote get JOB --supervisor worker-a -o current-best.result.json
orcas-remote pause JOB --supervisor worker-a
orcas-remote priority JOB 10 --supervisor worker-a
orcas-remote resume JOB --supervisor worker-a
orcas-remote stop JOB --supervisor worker-a
```

The queue labels supervisor and participant rows. A supervisor row represents
the shared job; participant rows represent its actual searches. They are not
three separate solves. Continuous participants use the parent budget. Detailed
status reports per-worker progress and summed worker time.

Ctrl-C in a monitoring client detaches without cancelling. Stopping preserves
the best validated schedule available. Without a feasible schedule there is no
answer to save. Results are saved on the client, with a unique filename in its
current directory unless `-o` specifies another path. Use `get` to copy the
current best schedule without stopping.

Keep the supervisor service running. Participants use a 30-second supervisor
lease; a longer interruption stops their tasks to prevent orphaned searches.
An interrupted or missing search is never treated as a proof. Restarting a
worker loses its native search state. Shared `--uniqueness` is not implemented;
ordinary single-worker uniqueness checks remain available.

Bash completion follows the command parser, including strategy choices,
space-separated worker lists, supervisor names, and job selectors. Enable it
in the current shell with `source completions/orcas.bash`.

## Measure performance

Use the same input, thread allocation, and budget for every configuration, with
unrelated work off the selected computers. The default benchmark compares each
computer alone, both computers without exchange (`portfolio`), and both with
exchange (`shared`). Portfolio and shared use the same seed diversification.
The no-sharing control separates the value of communication from the value of
simply adding another computer.

```bash
.venv/bin/python tools/benchmark_cooperative.py \
  problems/capture_data/problem_statement.echo \
  --workers worker-a worker-b --threads 16 \
  --seeds 1 2 3 --time-limit 900
```

For the representative [three-case suite](../benchmarks/README.md), preview the
plan and then run a first comparison:

```bash
.venv/bin/python tools/benchmark_cooperative.py --suite \
  --workers worker-a worker-b --seeds 1 --threads 16 --time-limit 900 --plan

.venv/bin/python tools/benchmark_cooperative.py --suite \
  --workers worker-a worker-b --seeds 1 --threads 16 --time-limit 900
```

This runs the satellite, a production scheduling fixture, and the furnished
room in four configurations each: 12 runs, up to three active wall-clock hours
plus startup and communication. Proved runs finish earlier. Use
`--cases satellite production` to select cases; use `--seeds 1 2 3` for stronger
evidence, with up to nine hours for all cases. These are maximum budgets, not
predicted completion times.

Runs are sequential and their order rotates across seeds. The tool records time
to the first schedule, time to objective targets, time to proof, final score and
bound, elapsed time, and available sharing/worker-time counters. Progress times
observed by the client include reporting delay. A timed-out run is censored,
not a completed solve with a measured time to optimum. Compare time to the same
answer; a 50% higher objective does not mean a 1.5x speedup.

Prepared inputs, logs, `summary.txt`, and `results.json` stay in the printed
benchmark directory. Large saved schedules are removed after their measurements
are extracted unless `--keep-results` is specified. Embedded hints are removed
by default; `--use-hint` retains the same hint for every configuration. Known
optima and score targets are for measurement and are not given to the solver.

Use a varied suite: resource flows and windows, prerequisites with shared crews
or equipment, and coverage as a secondary stress case. Small washer/camera
examples check correctness, not speed. Pilot each case to find a useful budget;
then keep the workload and settings fixed. Longer runs and repeated seeds are
necessary when a problem normally needs several minutes. Do not tune only to
one satellite instance or claim general improvement from one successful seed.

The earlier `partition` and `neighborhood` strategies remain explicit
experimental references. They exchange discoveries at task boundaries and can
lose learned search state on restart. They are not the default or a substitute
for live native cooperation. Partition bounds cover separate regions and must
be combined differently from full-model bounds.

## Update and validate

Stop each ORCAS worker service before updating its Git checkout. Rebuild with
`./install.py --remote --install-command` and the installation's existing worker
service options, then restart the service. `--remote-only` does not rebuild the
native solver. Keep NATS running. Queue contents are held in memory, so stop any
jobs whose results matter before restarting a worker.

Before merging, run the full regression suite, native import correctness tests,
and physical two-computer checks for pause/resume, priorities, temporary
connection loss, client detachment, and graceful stop. Test invalid and stale
updates, mismatched requirements, and proof completion with a shared incumbent.
A passing test suite establishes tested behavior, not a performance claim.

The supervisor's native plan/task commands are internal interfaces. Users
continue to use `orcas` for local solving and `orcas-remote` for remote work.
