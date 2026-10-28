# Plan for remote ORCAS execution

The goal is to submit a problem from another computer, have Dibbles solve it,
and retrieve a validated answer. Dibbles already hosts NATS. Reuse Agent
Messenger for communication and keep job management in ORCAS.

Optimize the development order for the earliest useful remote result. The
limited resources are development attention and Dibbles' CPU and RAM. Complete
each dependency before adding the next feature; prepare GitHub in parallel.
This is a dependency plan, not a mathematically proven optimal calendar:
implementation durations and resource estimates have not been measured.

Source export is implemented. The Dibbles installation and washer optimum of
200 have been confirmed. The single-solve worker and client are now implemented
using the pinned GitHub Agent Messenger package; the remaining deployment check
is the actual client-to-Dibbles round trip. See the
[remote execution guide](remote_execution.md) for its commands.
Waiting queues, priorities, pause/resume and live candidates are still planned.

## Implementation order

| Step | Work | Depends on | Pass condition |
|---|---|---|---|
| 1 — complete | Export complete source from the repository and document installation | Existing local solver | Export contains the installable source and executable scripts, excludes generated dependencies and builds, and passes archive tests. |
| 2 — confirmed | Install that export on Dibbles | 1 | Installation builds successfully and the washer example returns optimal utility 200. |
| 3 — implemented; deployment check next | Run one remote solve through Agent Messenger | 2 | The camera mission submitted from another computer returns validated optimal utility 26 from Dibbles. Client disconnection does not stop the solve. |
| 4 | Manage an in-memory queue | 3 | Multiple accepted problems run one at a time; clients can inspect jobs, retrieve retained results, and cancel work. |
| 5 | Add priority scheduling and process pause/resume | 4 | Higher-priority eligible work preempts; the same paused process later continues; manual pause remains held. CPU and RAM admission limits are enforced. |
| 6 | Add live candidate checkpoints where needed | 5 | An adapter can report a feasible schedule during a solve; ORCAS independently validates it before exposing it as the latest candidate. Unsupported adapters are identified explicitly. |

Step 3 is the first useful network milestone. Start with one active solve and
return a clear busy response for additional submissions. Step 4 adds waiting
jobs; it does not require SQLite, JetStream, a distributed scheduler, or a
second queue in the transport.

## First remote solve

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
diagnostics. Keep optional uniqueness analysis out of the first remote milestone
so its separate completion behavior does not complicate this boundary.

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

Use a stable submission ID. While its record is retained, retrying that ID with
the same request returns the existing job instead of launching another solve.
Reject reuse of the ID with different content. Explicitly forgetting a completed
job deletes its record and ends this duplicate-submission protection. Give each
worker start a new instance identity so clients can distinguish reconnecting to
the same session from encountering a restarted worker. A restarted worker
rejects the former handle; the client can deliberately submit a new job.

Retain completed results in memory for the worker session, subject to an explicit
result-count or memory limit. Allow clients to release results and report when
a result has been discarded. Neither queue entries nor retained results are
promised to survive worker exit.

The worker owns its solver subprocesses. Cancellation and shutdown must terminate
and reap them, including paused processes, and clean their temporary directories.
Test unexpected worker exit as well: select a supervision or child-lifetime
mechanism that prevents abandoned solver processes from continuing unnoticed.

Queue acceptance cases: FIFO order, querying a running job without blocking,
cancellation, retained-result retrieval, duplicate requests after a lost reply,
restart detection, result retention limits, and child cleanup.

## Priorities and pause/resume

Initially allow one active solve per worker. Use highest priority first and
submission order for equal priorities. Only a strictly higher-priority eligible
job preempts the running job; equal priorities must not cause repeated switching.
An automatically preempted job remains eligible. A manually paused job remains
held until explicitly resumed. Completion, cancellation, or a priority change
causes the worker to select the next eligible job.

On Linux, stop and continue the owned solver process to preserve its current
search. A paused process retains RAM. Set an explicit resident-process limit and
memory admission budget before allowing more paused work to accumulate. If
another process cannot be admitted, leave its job queued and explain the resource
limit. Measure memory on representative problems; a small example is not a
reliable upper bound. Do not silently kill paused work to make room.

Use unlimited internal solver time limits for this phase. Backend timers can
include time spent stopped. A later worker-managed allowance can count only
unpaused elapsed time and pause a job when its allocation is exhausted. Pausing
does not itself retrieve an answer.

Pass criteria include unchanged process identity across resume, no solver CPU
work while stopped, higher-priority execution, eventual resumption of preempted
work, manual holds, cancellation of paused work, and explicit admission refusal
when the configured capacity is reached.

## Live candidates are separate from process resume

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
