# Plan for remote ORCAS execution

The goal is to submit a problem from another computer, have Dibbles solve it,
and retrieve a validated answer. Dibbles already hosts NATS. Reuse Agent
Messenger for communication and keep job management in ORCAS.

Optimize the development order for the earliest useful remote result. The
limited resources are development attention and Dibbles' CPU and RAM. Complete
each dependency before adding the next feature; prepare GitHub in parallel.
This is a dependency plan, not a mathematically proven optimal calendar:
implementation durations and resource estimates have not been measured.

Source export and installation on Dibbles are complete; the washer example's
optimum of 200 has been confirmed. Custard has also completed a remote camera
mission through Agent Messenger using `nats://dibbles.local:4222`, returning
optimal utility 26. The current worker has an in-memory priority queue,
live process pause/resume, filename-based job names and optional uniqueness
analysis. See the [remote execution guide](remote_execution.md)
for commands and an end-to-end preemption check.

## Implementation order

| Step | Work | Depends on | Pass condition |
|---|---|---|---|
| 1 — complete | Export complete source from the repository and document installation | Existing local solver | Export contains the installable source and executable scripts, excludes generated dependencies and builds, and passes archive tests. |
| 2 — confirmed | Install that export on Dibbles | 1 | Installation builds successfully and the washer example returns optimal utility 200. |
| 3 — confirmed | Run one remote solve through Agent Messenger | 2 | The camera mission submitted from Custard returns validated optimal utility 26 from Dibbles. |
| 4 — implemented | Manage an in-memory queue | 3 | Multiple accepted problems run one at a time; clients can inspect jobs, retrieve retained results, and cancel work. |
| 5 — implemented | Add priority scheduling and process pause/resume | 4 | Higher-priority eligible work preempts; the same paused process later continues; manual pause remains held; job count is bounded and stopped children are cleaned up. |
| 6 — future, as needed | Add resource budgets and live candidates | 5 | A measured memory policy and pause-aware time allowance bound execution; supported adapters report independently checked feasible schedules during a solve. |

The queue lives in ORCAS. It does not require SQLite, JetStream, a distributed
scheduler, or a second queue in the transport. A job-count limit bounds retained
records and potential solver processes; it is not a memory budget.

## Remote solve boundary

The transport adapter uses the reviewed Agent Messenger revision pinned in
`requirements-remote.txt`. `remote_worker.py` owns the solver process independently
of messaging; `remote.py` supplies the Messenger interface and client commands.

Submit the existing problem JSON, including its optional `solution`. Keep job
identity and execution settings in the surrounding request, outside the model
schema. A supplied solution is already the hint; omitting it starts a fresh
search. No additional hint input is needed.

The worker gives each attempt a private temporary directory, writes its problem
JSON there, and launches the existing `bin/orcas` executable. ORCAS already
validates successful results and atomically replaces its input JSON. Temporary
files support that executable interface; they are not a durable job database.

Submission must acknowledge acceptance promptly instead of blocking until the
solver finishes. Subsequent status and result requests inspect the job. The
worker must remain responsive throughout the solve. Run it independently of
the submitting terminal.

The current CLI retains its original input on failure, including any supplied
solution. Therefore, finding a `solution` member in the working file is not
proof that the current attempt succeeded. Require successful completion of the
current solve and valid output; return failures with their exit status and
diagnostics. Optional `--uniqueness` analysis now runs after the primary optimum
is proved. The remote result is returned after the analysis finishes, with its
status in `solution.uniqueness`. Its unlimited time allowance permits live pause
and resume without exhausting a wall-clock budget.

Check serialized request and result sizes, including their envelopes, against
the actual NATS connection's payload limit. Report oversize messages explicitly.
Do not silently drop them or introduce a chunk-transfer protocol before a real
use case requires one.

Acceptance cases: a fresh problem, an embedded candidate, changed requirements,
invalid input, a backend failure, unavailable worker, client reconnect, duplicate
submission, and oversized request/result. Compare validated objective and
status, rather than requiring identical event starts when several optima exist.

## Queue lifetime and process ownership

[Core NATS provides at-most-once delivery](https://docs.nats.io/learn/core-nats/);
it does not retain messages for disconnected subscribers. The worker's explicit
acceptance reply establishes that a job entered its current in-memory session.

The worker names each job from its submitted filename and an increasing number:
`camera_mission_example.echo` becomes `camera_mission_example-00001` for job 1.
Commands accept the name or number. Numbers are never reused within a session,
including after `forget`; a restart clears the jobs and starts numbering again.

Internal submission IDs preserve retry protection without appearing in normal
commands. Repeating an identical protocol submission returns the same retained
job; changed contents are rejected. Forgetting a completed job ends that
protection. If an acceptance reply is lost, the client directs the user to
`list` before submitting again. Instance checks reject a request if the worker
restarts between lookup and action.

The worker retains completed results in memory for its session. The current
`--max-jobs` limit counts all retained jobs, including completed ones. Clients
explicitly `forget` terminal jobs to release their records and results; the
worker rejects new work when full rather than silently discarding results.
Neither queue entries nor retained results are promised to survive worker exit.

The worker owns its solver subprocesses. Cancellation and shutdown must terminate
and reap them, including paused processes, and clean their temporary directories.
Test unexpected worker exit as well: select a supervision or child-lifetime
mechanism that prevents abandoned solver processes from continuing unnoticed.

Queue acceptance cases: FIFO order, querying a running job without blocking,
cancellation, retained-result retrieval, duplicate requests after a lost reply,
restart detection, result retention limits, and child cleanup.

## Priorities and pause/resume

The worker allows one running solver process at a time. Choose the highest
priority first and use submission order for equal priorities. Only a strictly higher-priority eligible
job preempts the running job; equal priorities must not cause repeated switching.
An automatically preempted job remains eligible. A manually paused job remains
held until explicitly resumed. Completion, cancellation, or a priority change
causes the worker to select the next eligible job.

On Linux, the worker stops and continues the owned solver process to preserve
its current search. A waiting job has no process until first selected; a paused
process retains RAM. The existing job-count limit bounds how many processes can
be retained, but does not enforce a byte budget. No paused work is silently
killed to make room. Measure memory on representative problems before designing
a separate memory admission policy; a small example is not a reliable upper bound.

Remote jobs require unlimited internal solver time limits for this phase;
nonzero limits are rejected. Backend timers can include time spent stopped.
A later worker-managed allowance can count only unpaused elapsed time and pause a job when its allocation is exhausted. Pausing
does not itself retrieve an answer.

Pass criteria include unchanged process identity across resume, no solver CPU
work while stopped, higher-priority execution, eventual resumption of preempted
work, manual holds, cancellation of paused work, and explicit admission refusal
when the configured retained-job capacity is reached.

## Future budgets and live candidates

Memory admission and active-time budgets remain future work. The current worker
reports unpaused `active_seconds` separately from elapsed time, but does not
enforce an active-time allowance. Implement that policy only when its stopping
and result behavior are explicit.

All five current ORCAS adapters expose a blocking solve call. None currently
exports a live candidate through ORCAS. A result returned when a time-limited
solve ends is not a live checkpoint interface.

Audit each adapter's actual callback or interruption capabilities before
promising coverage. Add candidate reporting incrementally, validate each public
schedule against the submitted problem, and retain the latest checked candidate
in memory. Distinguish an intermediate feasible candidate from a final result
and from a proof of optimality. No candidate can be reported before one is found.

Resuming a live process continues its internal search. Starting a new process
with a checked candidate starts a new search using the existing implicit hint
behavior. Checkpoints can preserve a useful answer when a process is stopped
permanently, but do not recreate its search state. Neither mechanism depends on
mandatory event starts or a separate lock facility.

## Prepare GitHub in parallel

1. Keep the README's export, install, solve, and test commands concise and
   reproducible. Link detailed documentation instead of making a new user read
   every feature before the first solve.
2. Choose the repository destination, visibility, and project license. The
   current source has no top-level project license. Review bundled third-party
   notices and dependency requirements before public distribution.
3. Review the files to be published: source, examples, documentation, and tests;
   exclude credentials, personal material, generated results, dependency builds,
   and update packages.
4. Add repeatable CI using the documented build and test commands. Cache expensive
   dependencies without allowing a cache hit to substitute for project tests.
5. Verify installation and the demonstration from a clean clone, then publish
   when the repository and release choices are settled.

Publishing is not required for the first remote solve. Once the repository is
available, cloning replaces source-archive extraction; the same installer and
solver commands follow. No GitHub push is part of this update.
