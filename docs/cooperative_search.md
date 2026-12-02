# Cooperative CP-SAT search

ORCAS can run one problem on several computers.
It is experimental. Correctness tests and measured performance are separate
requirements; successful coordination alone does not establish a speedup.
Keep all clients and workers on the same build.

## Run a shared job

With the broker configured and two workers running:

```bash
orcas-remote run problems/capture_data/problem_statement.echo \
  --workers worker-a worker-b --threads 8 --time-limit 900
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
objective cutoff. The worker retains that schedule and reports it as its best
answer while searching for an improvement, even if it cannot insert the full
assignment into the presolved solution repository. The import counters
distinguish those effects. Presolve remains enabled.

`--cooperative-strategy` selects what reaches the running searches:

| Strategy | Validated schedules and objective cutoffs | Proof bounds |
|---|---|---|
| `shared` (default) | Yes | Yes |
| `solutions` | Yes | No |
| `bounds` | No | Yes |
| `portfolio` | No | No |

These four strategies use identical full models and the same seed allocation. An original
user-supplied hint is treated identically; `bounds` and `portfolio` never receive
a hint or objective cutoff learned by another worker. The supervisor collects
scores and proofs in every mode so it can report the best answer and recognize
completion. The table controls imports into each native search.

On the trials branch, `domains` sends bounds on individual variables, and
`clauses` sends selected binary logical deductions. Both use original variable
indices and a bounded proof check. This can discard valid deductions that
would be expensive to verify. A receiver checks the imported deduction in its
own model. A donor may also suggest a variable bound it could not certify.
The receiver may narrow that variable only after proving that its own incumbent
and every solution at least as good satisfy the proposed bound. The benchmark
records these acceptances separately. A region's local deductions can travel with that region into its
descendants. A region's proof bound applies only to the work it covers.

The staged benchmark gives all arms the same initial presolve seed. Each
participant then uses its assigned search seed. Its solo baseline uses that
same pair. This improves the chance of matching variable layouts while allowing
two different searches.

For schedules, the donor can also send its presolved assignment. When the
receiver's coordinates match, ORCAS checks feasibility and objective value
before inserting it into CP-SAT. Per-worker receipts distinguish native
insertion, projection, an already-known candidate, and cutoff-only use.
Selection by a neighborhood search is a further event. A run can receive a
score of 300 while still having no imported assignment in its solution pool.

The full [trial matrix and commands](../benchmarks/README.md) cover the
independent channels, work division, threshold probes and combinations.

Proof bounds come from the selected workers solving the same model; the bridge
checks their numeric range and consistency with known schedules, not independent
proof certificates. It does not broadcast arbitrary learned
clauses or assume independently presolved variable numbers are interchangeable.
A network connection transports information; native import is what makes it
useful to a running search.

Live status reports imported schedules, tightened cutoffs, and imported proof
bounds. Detailed status shows totals and per-worker counters. A received update
and a native import are different: `received_envelopes` counts checked messages,
`imported_solutions` counts assignments inserted into CP-SAT, `imported_cutoffs`
counts tightened incumbent thresholds, and `imported_bounds` counts tightened
proof bounds. Rejection counters identify updates that were not accepted.
These counters demonstrate delivery and use, not a speedup.

CP-SAT's [solution repository and bound APIs](https://or-tools.github.io/docs/cpp/synchronization_8h_source.html)
serve different purposes: complete assignments can guide neighborhood searches;
a scalar cutoff supplies no such assignment. Research such as
[Streamlining Distributed SAT Solver Design](https://drops.dagstuhl.de/entities/document/10.4230/LIPIcs.SAT.2025.27)
also shows that communication and preprocessing choices matter. Its SAT results
are background for the design, not performance evidence for ORCAS.

## Inspect and control the shared job

Use the parent number printed by `run` and its supervisor:

```bash
orcas-remote list --all --live
orcas-remote status JOB --supervisor worker-a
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

The primary comparison is `solutions`, `bounds`, and `shared` against
`portfolio` on the same computers, inputs, threads, seeds, and budgets. This
isolates the effect of each exchange channel from the benefit of merely running
another search. Comparing against each computer alone answers the separate
question of whether using both machines is worthwhile; it changes total CPU
resources and cannot by itself establish that sharing helped.

Preview the [benchmark suite](../benchmarks/README.md):

```bash
.venv/bin/python tools/benchmark_cooperative.py --suite \
  --workers worker-a worker-b --seeds 1 2 3 --threads 8 --time-limit 900 \
  --warmup-seconds 30 --warmup-repeats 3 --order-seed 1729 --plan
```

The complete default experiment includes satellite, production, the original
furnished room, and both large furniture models (full coverage and rewards):
90 comparison runs plus seven measured warmup runs, with a maximum active wall
budget of 18 hours 47 minutes. Proofs stop early; setup and
communication add overhead. The 900-second limit is an observation window,
not a promise of completed proofs. The suite guide covers execution, warmup,
resuming interrupted measurements, and result files. Keep unrelated solves off
the selected workers. Embedded hints
are removed by default; `--use-hint` retains the same original hint for every
configuration. Known optima and score targets are measurement references,
never extra solver constraints.

Compare time to the same score and time to a complete optimality proof, along
with final score and bound at the budget. A timed-out run has no measured time
to optimum. Client-observed progress includes reporting delay; repeated seeds
and several model families are needed before claiming a reliable improvement.
Use small washer/camera cases for correctness, not speed. The furnished room
provides a different coverage and proof workload alongside the two scheduling
models. The large rooms test full-coverage feasibility and partial-coverage
improvements without supplied hints. These five instances are not a
representative sample of all workloads.
Zero-import runs remain in comparisons; failed or incomplete measurements are
reported rather than silently discarded. Clean timing comparisons also require
participant health records so hidden restarts or communication failures cannot
be mistaken for search performance.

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
