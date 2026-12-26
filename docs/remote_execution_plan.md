# Remote execution design

The [remote execution guide](remote_execution.md) is the command reference.
This document explains the ownership and scheduling rules behind that interface
and the checks required when changing it.

## Computers and communication

An ORCAS worker owns an independent queue on one solving computer. It runs one
solver process at a time; that process can use multiple search threads. Several
workers can solve separate jobs at once. Clients select a default worker and
can override that choice for a command. Discovering other workers does not
assign or move jobs automatically.

NATS carries messages. Agent Messenger supplies named requests and discovery.
ORCAS owns the queue, priorities, subprocesses, and result delivery. The broker
can share a computer with a worker, but does not need to. All ORCAS clients and
workers use the same ORCAS version.

`remote.py` implements the `orcas-remote` interface. `remote_worker.py` owns the
solver processes and job state; `remote_config.py` stores client defaults.
The Messenger dependency is declared in `requirements-remote.txt`.

Worker discovery reports observed resources and queue information. CPU count,
load, and available RAM help a person choose a worker, but do not predict solver
runtime. Different models can behave very differently on the same computer.

## Submission and identity

The submitted model is ordinary ORCAS JSON. Echo input is compiled on the
client. Execution settings and job identity travel outside the model schema.
An embedded solution remains the usual hint; no separate hint format is needed.

The worker accepts a request without waiting for the solve to finish. Each
accepted job gets a private temporary directory and a name based on the input
filename, such as `problem_statement-00001`. Commands accept the full name,
`1`, or `00001`. Numbers belong to one worker session and are not reused during
that session. A worker restart clears its queue and restarts numbering.

Internally, each submission has a unique ID. Repeating the same protocol request
can identify the same retained job; conflicting contents are rejected. Clients
do not automatically resubmit after an uncertain acceptance. They report the
uncertainty and direct the user to inspect the queue first.

Once a client resolves a job, subsequent requests identify both the exact job
and worker instance. Reconnection must never attach to a different job that
happens to receive the same short number after a restart.

## Scheduling and process ownership

Each worker runs the highest-priority eligible job. A strictly higher priority
preempts the current job; an equal priority does not. When choosing the next
job, equal priorities use submission order.

A manually paused job stays held until resumed. Automatic preemption leaves a
job eligible to run again. Changing priority does not release a manual hold.
Resuming removes the hold and lets the scheduler decide whether the job runs
immediately. There is no separate switching operation.

On Linux, pause and resume stop and continue the same solver process. They
preserve the live search, including its RAM. Queued jobs have no solver process
until selected. Active time excludes paused time; elapsed time includes it.
The age of the last score improvement uses active time, derived from monotonic
publication timestamps and the worker's active intervals. Queue waits and pauses
cannot inflate it, and it stops advancing after the primary search completes.
The remote interface keeps native solver timers unlimited because those timers
can count time spent paused. An optional `run --time-limit N` is enforced by the
worker using the same active clock. It covers the whole running job, including
uniqueness; queue and pause time do not consume it. Expiry requests orderly stop
on all five backends and uses ordinary result delivery, without a new job status.
Validation and saving finish safely after the budget, rather than being killed
at an exact deadline. Omitted or zero means unlimited.

The retained-job limit counts queued, running, paused, and undelivered terminal
jobs. It limits job count, not bytes. The worker rejects new work when full and
does not silently kill paused searches or discard answers to make room.
Cancellation and worker shutdown terminate and reap owned solver processes,
including paused ones, and clean their temporary files.

## Progress and checked answers

Progress distinguishes a found schedule from a proof about the best possible
score. For maximization, the best feasible score is a lower bound and the
solver's upper bound can decrease as search rules out better answers. A missing
score means no reported incumbent; zero is a valid score.

For CP-SAT, the native solver publishes a complete incumbent candidate before
exposing its matching score. Publication replaces the candidate atomically.
The worker can then copy a candidate even while the solver process is paused.
A separate native validation mode checks it against the original requirements
and reconstructs the ordinary saved result without continuing the search.

`get` copies the best available checked answer. It does not stop or resume the
job, change priority, release a hold, acknowledge delivery, or remove the job.
A snapshot is a reusable solution, not a checkpoint of the solver's internal
search. It is reported as feasible unless optimality has actually been proved.
Live incumbent copying is a CP-SAT capability. Graceful early finish and
completed answers are available across all five supported backends.

The worker does not mistake a submitted hint for a newly completed result.
Normal completion still requires the current process to produce a new saved
answer, which is checked against the submitted model. During uniqueness
analysis, that completed primary answer can be saved before the final report
is ready.

## Monitoring and delivery

`status` inspects once, while `status --live` follows progress without delivering
the result. `list --live` monitors the selected queue; `list --all` includes
discovered workers. Read-only monitors can reconnect after a transient request
failure while retaining the original job and worker identity. Control commands
do not blindly retry an action whose acknowledgement might have been lost.

`run` submits and waits for final delivery. `result` reattaches to an existing
job for the same delivery flow. Both save the completed primary answer as soon
as available, then wait for requested uniqueness and update the same file.
Ctrl-C detaches without cancelling accepted work.

Automatic output files are created in the client's invocation directory with a
unique name ending in `.result.json`. An explicit `-o` selects another path.
The client prints the destination. A local save or validation failure leaves
the worker's answer available for another attempt.

Successful terminal delivery acknowledges that exact outcome, allowing the
worker to remove the record and answer. Intermediate saves and `get` do not
acknowledge delivery. A failure or cancellation is reported as such, even when
a completed primary answer is retained. Failed acknowledgement does not
invalidate an already saved local answer; the client reports that the worker
record may remain.

`stop` asks the selected backend to finish and retain its best answer. An attached delivery
client saves it; otherwise it remains available for `result`. `stop -o FILE`
requests early finish and attaches to save the answer. `cancel` ends the search
without requesting a current incumbent.

## Resource and connection limits

The queue and retained results belong to the worker's current process. They do
not survive worker exit. Temporary files support the native executable
interface and do not turn the queue into a durable database.

Small requests and replies use one broker message. Larger documents travel in
verified blocks on the same connection. The client acknowledges a terminal
result after saving it. Network reply deadlines apply to individual requests.
See the [remote guide](remote_execution.md) for broker permissions and limits.

Memory admission rules, active-time budgets, automatic worker placement,
migration, and splitting one solve across computers are outside this interface.
They should be added only after a concrete need and agreed behavior.

## Acceptance checks

Use an isolated real NATS broker for integration tests. The checks should cover:

- Fresh models, embedded hints, changed requirements, invalid input, and all
  supported backends.
- Exact thread settings, automatic thread selection, and explicit rejection
  of unsupported backend settings.
- Two independent workers, discovery, default selection, and explicit override.
- Responsive status and queues while solving, valid zero scores, and live
  score, bound, gap, and active-time output.
- Nonstopping incumbent retrieval, including a paused solver, candidate
  validation failures, and completion during a copy request.
- Strict priority preemption, FIFO selection, manual holds, priority changes,
  stable process identity across pause/resume, and child cleanup.
- Whole-job budget expiry across all five backends, pauses that consume no
  budget, requested uniqueness within the same budget, and both incumbent and
  no-incumbent outcomes. Natural completion must win an expiry race.
- Reconnection without resubmission, an uncertain acceptance, and a worker
  restart that reuses a short job number.
- Unique automatic output paths, explicit destinations, failed saves, final
  delivery cleanup, and a primary answer retained during uniqueness.
- Queue capacity, oversized requests and results, and missing workers.

The installer and public documentation must use the same command names and
behavior as those tests. Source-archive installations use the same code and
installer as checkouts; a worker does not need a Git repository to run ORCAS.
