# Cooperative search prototype

This feature branch explores sharing one search across several ORCAS workers.
It is experimental: correctness checks and physical two-computer benchmarks
must pass before it is ready for `main`. No speedup has been measured yet.

CP-SAT is the primary performance target. The task interface also supports
CBC, HiGHS, GLPK and SCIP through `--backend`; their cooperative performance is
unmeasured too. All clients and workers must run the same feature build.
Ordinary single-worker jobs remain available.

## Run one shared job

With the existing broker configured and two workers running:

```bash
orcas-remote run problems/capture_data/problem_statement.echo \
  --workers worker-a worker-b \
  --time-limit 600 -o satellite-shared.result.json
```

`--workers` names the computers that perform the shared search. The first
listed worker is also the supervisor unless `--supervisor NAME` overrides it.
Use registered names reported by `orcas-remote workers`, not hostnames unless
they are also the worker names. The run prints the selected supervisor.

The supervisor owns the parent job and continues supervising when its client
detaches. Use `--supervisor NAME` and the printed parent job number for later
commands. Supervision is a role of an existing worker process; no separate
service is needed. Include the supervisor in `--workers` if it should also
search. The client computer does not search unless its worker is listed.

For an ordinary single-worker solve, use `--worker NAME` or the saved default.
`--worker` cannot be combined with `--workers` or `--supervisor`. For a shared
run, the first listed worker is the default supervisor even if the saved
single-worker default names a different computer.

Rebuild each participating installation with `./install.py --remote
--install-command`; `--remote-only` does not rebuild the native solver. Stop the
existing ORCAS worker before updating, then restart it after installation passes
so it loads the new code. Keep the broker running. Restarting a worker clears
its in-memory queue, so finish or stop any jobs whose results you need first.

Each participating worker uses its normal configured thread budget. Add
`--threads N` to set the count per worker. A shared job occupies capacity on
every participating computer; it does not combine their RAM into one pool.

The time limit is the parent job's estimated active budget, rather than a fresh
full budget for each task. It samples the periods when any participant is
running, rather than summing their times. Queue waits and confirmed pauses are
excluded; a last-known running participant conservatively continues consuming
the budget during a connection loss. Stopping or reaching the budget preserves the best
validated schedule found. Without a feasible schedule, there is no answer to
save. Output is written on the client, as with an ordinary remote run.

## What is shared

ORCAS divides the model's possible assignments into separate, exhaustive
regions. Workers receive different regions and return their results. The
supervisor maintains the remaining work and the best validated schedule.
That schedule's utility becomes a score that subsequent tasks must improve.
Regions whose upper bounds cannot improve the answer can be discarded.

The default `--cooperative-strategy partition` divides the exact search.
The alternative `--cooperative-strategy neighborhood` keeps a complete search
and uses extra workers to improve selected parts of the shared best schedule.
Before an incumbent is available, those improvement tasks cannot start.
Restricted neighborhood results never establish a global proof by themselves.

The prototype exchanges discoveries at task boundaries. It does **not** inject
new discoveries into an already-running CP-SAT search. Splitting or restarting
a task can repeat presolve and lose internal learned search information. Those
costs are part of the benchmark, not an assumed benefit.

Because the regions differ, the overall upper bound is the **largest** upper
bound among the remaining regions. Finishing one region does not prove the
whole problem optimal. The supervisor must account for every region before
reporting a proof. A timeout or missing worker reply is not evidence that a
region has been solved.

## Inspect and control the parent

Replace `JOB` with the parent number printed by `run`:

```bash
orcas-remote status JOB --supervisor worker-a --live
orcas-remote get JOB --supervisor worker-a -o current-best.result.json
orcas-remote pause JOB --supervisor worker-a
orcas-remote priority JOB 10 --supervisor worker-a
orcas-remote resume JOB --supervisor worker-a
orcas-remote stop JOB --supervisor worker-a -o stopped-best.result.json
```

These operations target the shared job through its supervisor. Ctrl-C in a
monitoring client detaches; it does not cancel the search. Keep the supervisor
service running. This prototype does not add durable recovery after a worker
or supervisor restart. `--uniqueness` is rejected before shared-job submission;
ordinary single-worker uniqueness checks still work.

Participants use a 30-second supervisor lease. If coordination is lost for
longer than that, a participant stops its task; unfinished regions remain work
to retry, never a proof. This limits orphaned tasks but can repeat search after
a long network interruption.

## Check the controls without replacing existing services

Use two temporary worker names and your existing broker. Replace
`broker.example` with its reachable hostname. Start these in separate terminals
using the feature build:

```bash
orcas-remote worker --name test-a --server nats://broker.example:4222
```

```bash
orcas-remote worker --name test-b --server nats://broker.example:4222
```

Then, in a client terminal:

```bash
export ORCAS_NATS_SERVER=nats://broker.example:4222
orcas-remote run problems/washer_problem/problem_statement.echo \
  --workers test-a test-b --threads 2 \
  --time-limit 60 -o washer-shared.result.json
```

The original washer's optimum is **200**. Compare the saved schedule with an
ordinary solve, and check that the parent finishes and releases both workers.
Use the longer satellite example to exercise live status, `get`, pause,
resume, priority and graceful stop. Verify that a saved intermediate answer is
feasible and that stopping saves the best collected answer.

Two temporary workers on one computer check coordination, not multi-computer
speedup. Stop their worker terminals after their test jobs have finished; this
does not require reinstalling or replacing your regular services.

## Measure useful performance

On two different computers, compare three cases with the same input and budget:

```bash
orcas-remote run problems/capture_data/problem_statement.echo \
  --worker worker-a --seed 1 --time-limit 600 -o satellite-a.result.json

orcas-remote run problems/capture_data/problem_statement.echo \
  --worker worker-b --seed 1 --time-limit 600 -o satellite-b.result.json

orcas-remote run problems/capture_data/problem_statement.echo \
  --workers worker-a worker-b --seed 1 \
  --time-limit 600 -o satellite-shared.result.json
```

Run the shared case after the baseline jobs have finished. Keep per-computer
thread counts and other workloads comparable; repeat with several seeds.
Measure time to the same utility, utility reached within the budget, and time
to prove optimality. Compare against the faster single-computer baseline.
The satellite optimum is **400**, but additional difficult models are needed
before drawing a general performance conclusion.

To automate the comparison, run this from the feature checkout with both
workers idle:

```bash
.venv/bin/python tools/benchmark_cooperative.py \
  problems/capture_data/problem_statement.echo \
  --workers worker-a worker-b --seeds 1 2 3 --time-limit 600
```

For each seed it runs each computer alone, then partition and neighborhood
search, sequentially. Logs, results and a JSON summary go under an ignored
`build/cooperative_benchmark_*` directory. Ctrl-C detaches the current job and
prints how to stop it. Two computers and three seeds mean twelve runs, each
with a budget of up to ten active minutes in this example.

Also test a paused participant, a temporary disconnect, client detachment and
reattachment, and stop before any feasible answer. Check that unresolved work
never becomes a false proof and that paused time does not consume the active
budget. Until those checks and physical benchmarks pass, keep the feature on
its branch.

## Internal task interface

The supervisor uses `bin/orcas --cooperative-plan INPUT OUTPUT` to prepare a
model and `bin/orcas --cooperative-task INPUT TASK OUTPUT` to execute a region.
These are internal prototype interfaces, not replacements for `orcas` or
`orcas-remote`.

## Checks completed during implementation

The native task interface was compiled and checked with all five backends,
including washer optimum 200 and incumbent cutoffs. Both cooperative
strategies also completed that model through a real NATS broker and two worker
processes. Focused ledger, participant, command-line and existing remote tests
passed. This is not a full release regression run or a physical two-computer
performance result.

The follow-up correction fixes the diagnostics test's incomplete fake ping
reply and separates the duplicate-name probe's short reply wait from the
configured broker connection timeout. The latter prevents a half-second probe
budget from cutting off an otherwise valid worker startup connection.

Before merging: run the full suite, the physical control/disconnection matrix,
and repeated performance comparisons. Evaluate longer-lived tasks and live
CP-SAT incumbent exchange if task restarts erase the expected gains.
