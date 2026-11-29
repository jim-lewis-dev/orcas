# Remote ORCAS execution

Start a solve on Dibbles, stay attached for the answer, and reattach if the client
disconnects. The worker uses your existing NATS server through
[Agent Messenger](https://github.com/jim-lewis-dev/agent_messenger), pinned to
`ec34a8cb25623a6b7675830d739fa82c4dcbf157` in `requirements-remote.txt`.
Its transport dependency is also pinned by Agent Messenger. No copy of either
library is bundled into ORCAS.

## Prepare both computers

Install the same ORCAS source on the client and worker using the
[installation guide](install.md). Run this from each complete source directory:

```bash
./install.py
```

The installer prepares both local solving and remote messaging. It installs the
pinned Agent Messenger dependency in `.venv`; it does not install or start a
NATS server. Use an existing broker reachable from both computers.

For an older ORCAS installation that already builds and runs locally, install
just the remote Python dependency if it is missing:

```bash
.venv/bin/python -m pip install -r requirements-remote.txt
```

The examples below use Dibbles as both worker and broker host, and Custard as
the client. The broker listens on port 4222, with `dibbles.local` reachable from
Custard. Substitute your own reachable broker URL where necessary. A client's
`127.0.0.1` refers to that client, not to the worker.

Keep the client and worker on matching source versions. Stop and restart the
worker after updating its code. For the local update/export workflow, see
[maintainer updates](install.md#maintainer-updates-and-source-exports).

## Start the worker on Dibbles

```bash
cd "$HOME/projects/orcas" &&
.venv/bin/python remote.py worker --server nats://127.0.0.1:4222
```

Wait for `orcas-dibbles ready` and keep that terminal open. Ctrl-C stops the
worker and all its running or paused solver processes. Each worker must have a
unique Messenger name; worker `--name` changes the default `orcas-dibbles`.
The client's `--worker` selects that worker. These names do not change job names.
Client Messenger identities are assigned automatically.

## Solve the camera mission from Custard

```bash
cd "$HOME/projects/orcas" &&
.venv/bin/python remote.py solve docs/drafts/camera_mission_example.echo \
  --server nats://dibbles.local:4222 --uniqueness -o build/remote-camera.json
```

The client compiles Echo locally and starts the remote solve. It prints a job
name such as `camera_mission_example-00001` after acceptance and stays attached.
Expect `optimal: utility 26`, `Uniqueness: multiple`, and the saved file
`build/remote-camera.json`. View it with:

```bash
.venv/bin/python sonar.py build/remote-camera.json
```

The attached flow is the same for a new solve and a reattached job:

1. Show observed state and phase changes.
2. Save the completed, validated schedule when it becomes available.
3. If uniqueness was requested, stay attached for that analysis and update the
   same output file with its completed report.
4. After saving the final answer, automatically confirm delivery to the worker.
   The worker removes the job and its retained answer.

A short job may finish between polls, so not every state or phase necessarily
appears. If the final report is already available, the client saves it directly.
During CP-SAT optimization, `status` reports the best feasible score, the
solver's upper bound, their absolute gap, and the age of the latest score
improvement when available. Either score or bound can arrive first. The gap
is measured in utility points. A long interval between score improvements
can occur while the solver tightens the upper bound.

The client input stays unchanged when a separate output path is used. Checked
results replace the output atomically. If you edit the output while the client
is waiting, your edit is preserved and the remote answer remains available for
retrieval to another path. Raw JSON input and result numeric tokens are
preserved; malformed input is left for ORCAS's strict validation.

This mission schedules preparation, cooling, capture and downlink events under
battery, camera and image-buffer constraints. At most two capture/downlink
pairs fit its occurrence limits, and each pair is worth 13. A feasible two-pair
schedule attains 26. Different optimal event starts are valid.

Use a previously solved JSON as the input to make its embedded solution the
hint for a new search:

```bash
.venv/bin/python remote.py solve build/remote-camera.json \
  --server nats://dibbles.local:4222 -o build/remote-camera-again.json
```

Omit `solution` for a fresh search. The default backend is CP-SAT. Omitting
`--threads` or passing `--threads 0` lets the backend choose its thread count
on the worker computer. For a specific count, pass a positive value such as
`--threads 8` with CP-SAT, HiGHS or SCIP. CBC and GLPK use their own defaults.
The saved `solution.settings.threads` is `null` for automatic selection and
records an explicit count when applied. Only CP-SAT accepts `--seed`.
Remote main solves and uniqueness checks use unlimited engine time
because backend wall-clock timers can expire while a process is paused. Use
`cancel` to stop unwanted work. Local ORCAS time-limit options are unchanged.

## Reattach and inspect jobs

Ctrl-C or closing an attached client stops waiting without cancelling its
accepted job. Use `list` to find the name or number, then `result` to reattach:

```bash
.venv/bin/python remote.py list --server nats://dibbles.local:4222
.venv/bin/python remote.py status 1 --server nats://dibbles.local:4222
.venv/bin/python remote.py result 1 --server nats://dibbles.local:4222 -o build/remote-camera.json
```

Use the actual number shown by `list`. The full name, such as
`camera_mission_example-00001`, works too. Numbers accept leading zeros.
`result` attaches to the existing job; it does not start another solve. It saves
an available completed answer, stays attached for requested uniqueness, then
saves the final report and confirms delivery. Attaching does not release a
manual pause; use `resume` when you want the held process to continue.

| Command | When to use it |
|---|---|
| `worker` | Start the solver service on Dibbles. |
| `solve FILE -o OUTPUT` | Start a new solve and stay attached through all requested work. |
| `list` | Find jobs, inspect the queue, or check that the worker responds. |
| `status JOB` | Inspect one job immediately without consuming its answer. |
| `result JOB -o OUTPUT` | Reattach to an existing job and receive its answer and requested uniqueness report. |
| `pause JOB` | Hold a job until explicitly resumed. |
| `resume JOB` | Release its manual hold; it runs when its priority wins. |
| `priority JOB N` | Change its priority; higher numbers run first. |
| `stop JOB --keep-best` | Finish an existing CP-SAT search early and keep the best schedule available for delivery. Add `-o FILE` to attach and save it here. |
| `cancel JOB` | Stop its remaining work, including queued or paused work. |

Run these commands with `.venv/bin/python remote.py` and the appropriate
connection options. `solve` is the only command that starts a new job. Delivery
cleanup is automatic; there is no separate submit, ping, or forget command.
`list`, `status`, and control commands without an output path leave delivery
to the attached client.

### Finish a CP-SAT job early

If the original `solve` or `result` client is still waiting, issue this from
a second terminal. The waiting client writes the answer to its original path.

```bash
.venv/bin/python remote.py stop 1 --keep-best --server nats://dibbles.local:4222
```

If you have disconnected, request the stop and receive the answer in one command:

```bash
.venv/bin/python remote.py stop 1 --keep-best --server nats://dibbles.local:4222 -o build/best.json
```

ORCAS lets CP-SAT return, validates the schedule, and uses its normal answer
delivery. An unfinished proof yields `feasible` and the available upper bound.
If the optimum has already been proved, it stays `optimal` even if uniqueness
is still unresolved. If the solver has found no feasible schedule and there is
no validated starting schedule, it leaves the output path untouched. A hard
cancel or worker shutdown can discard improvements that exist only in memory.

## Answer delivery and failures

The worker keeps a job until an attached client confirms the terminal outcome.
For an answer, confirmation follows a successful local save, not just sending
bytes. A disconnect or failed save before confirmation leaves the job available
for reattachment. Saving the first answer does not remove a job whose requested
uniqueness analysis is still running.

If uniqueness is cancelled or fails after the primary schedule was completed,
the attached client saves that schedule, reports the actual job state and any
unfinished uniqueness, then confirms delivery and removes the worker record.
A failed or cancelled job exits 1 even if it supplied a usable answer. A job
ending without a validated answer leaves the output unchanged, reports its
outcome, and is also removed after confirmation. An embedded input solution is
never returned as this attempt's answer.

A connection can fail after the final file was saved but before cleanup was
confirmed. The client retries cleanup briefly and reports an unconfirmed cleanup
without invalidating the saved answer. The job may still appear in `list`;
reattach to finish delivery. Successful delivery removes it from `list`, and
future inspection uses the saved JSON. The worker is not an answer archive.

## Check uniqueness

`--uniqueness` asks ORCAS to look for another event schedule with the same utility
after proving the optimum. The camera example returns optimal utility **26**
and `Uniqueness: multiple` on all five backends. Its saved
`solution.uniqueness.alternative_event_timeline` contains another checked
schedule worth 26.

The check fixes the proven utility and excludes the primary event/start
assignment. It clears solver hints because that assignment is excluded;
forwarding it has no demonstrated speed benefit.

| Result | Meaning |
|---|---|
| `unique` | ORCAS proved that no different event schedule attains the optimum. |
| `multiple` | It found and checked a different schedule with the same optimum. |
| `undetermined` | The analysis did not establish either conclusion. |
| `not_checked` | The primary solve did not prove optimality, so uniqueness was not checked. |
| `error` | The analysis failed; this does not invalidate the saved primary schedule. |

The check can be paused with its job. An attached client saves the completed
schedule even while uniqueness is paused, then waits for the requested report.
`Uniqueness: pending` and `Uniqueness: unfinished` describe progress in the
terminal; they are not uniqueness claims written into the JSON.
The local executable accepts either `--uniqueness` for unlimited analysis or
`--uniqueness-time-limit S` for a bounded check.

For `multiple`, the existing Sonar command compares event schedules in aligned
primary and alternative panels: shared starts are gray, primary-only starts
orange, and alternative-only starts teal. The utility plot overlays both
schedules and checks that their recomputed totals equal the saved optimum.
The resource plot is explicitly primary-only. Other uniqueness outcomes keep
the existing plots.

## Queue, priorities and pause/resume

Every accepted problem enters the worker's in-memory queue. Higher numeric
priorities run first; `--priority` defaults to 0 and accepts nonnegative integers.
When choosing the next job, equal priorities use original submission order.
Only a strictly higher-priority eligible job preempts running work. The worker
runs one solver at a time.

Set the broker URL once in each client terminal to avoid repeating `--server`:

```bash
export ORCAS_NATS_SERVER=nats://dibbles.local:4222
```

To check preemption, start the larger route-planning example in one terminal:

```bash
mkdir -p build
bin/wayfinder problems/roomba/weighted_obstacles.json > build/remote-route.json
.venv/bin/python remote.py solve build/remote-route.json --priority 1 -o build/remote-route-answer.json
```

In a second client terminal:

1. Run `list`, then `status JOB` for the route job's process ID once it is running.
2. Run the camera `solve` command above with `--priority 10`. The route job pauses
   while the camera job runs and returns optimal utility 26.
3. Check the route job again: if unfinished, it resumes with the same process ID.
4. Use `pause JOB` to hold it and `resume JOB` to release the hold, or `cancel JOB`
   to stop it. The first terminal remains attached for its outcome.

Use `.venv/bin/python remote.py` before each command. The camera example can
finish too quickly to catch its running state in a separate status request.
Priority changes execution order, not the problem's utility.

A manually paused job stays held even when the worker would otherwise be idle.
Pausing before it starts holds it without starting a process. Check `status`
for `paused` to confirm that a running process has stopped. Status distinguishes
manual holds from automatic preemption and reports active time separately from
total elapsed time. Active time excludes time queued or paused.
A preempted job remains eligible and resumes automatically when higher-priority
work finishes, is paused, is cancelled, or loses priority.

A waiting job has no solver process until first selected. Pausing an existing
process keeps its internal search state in RAM; resume continues that search.
Pausing does not create a saved candidate or checkpoint. Submitting an embedded
solution starts a new search with that candidate.

The worker retains at most 16 jobs by default (`--max-jobs` changes this).
Queued, running, paused and terminal jobs awaiting delivery all count. Normal
answer delivery frees the slot automatically. If full, retrieve completed
outcomes or finish/cancel unwanted work and receive its outcome before starting
more jobs. The limit bounds job count, not RAM usage. Paused processes retain
memory, and one large problem can use more than several small ones. The worker
does not discard paused search state to make room.

## Session lifetime and retries

The worker names jobs from the submitted filename plus an increasing number.
For example, the first `camera_mission_example.echo` becomes
`camera_mission_example-00001`. Simultaneous submissions cannot claim the same
number. Numbers are never reused within a worker session, even after delivery
cleanup. Five digits is the minimum padding; numbering does not wrap at 99999.

If the acceptance reply is lost, run `list` before submitting again: the job
may already be running. A new `solve` always creates a new job; `result` attaches
to an existing one.

Jobs and undelivered answers live in worker memory. Restarting the worker clears
them and starts numbering again. Check `list` after a restart. The client detects
a restart between lookup and action rather than applying a request to the new
session. Stopping the worker loses unfinished searches and undelivered results;
files already saved on the client remain available.

## Connections and size limits

Use `list` to check the worker without starting a problem:

```bash
.venv/bin/python remote.py list --server nats://dibbles.local:4222
```

| Message or symptom | Check |
|---|---|
| Cannot resolve `dibbles.local` | Use the broker's reachable LAN hostname or IP. |
| Connection refused or connection timeout | Check the broker address, port and network. Client `127.0.0.1` means the client itself. |
| Broker connects but worker does not reply | Confirm the ready message and matching worker `--name` and client `--worker`. |
| Job capacity reached | Receive completed outcomes; finish/cancel unwanted work and receive its outcome. |
| `worker_restarted` | The previous worker session is gone; deliberately start a new solve. |
| Broker payload limit exceeded | The input, saved result, or encoded message is too large for the connection. This version does not split transfers. |

`--request-timeout` defaults to five seconds per network operation. It does not
limit the solve or cancel accepted work. ORCAS uses the actual NATS connection's
payload limit, including the complete encoded Messenger envelope. There is no
separate document-size option. An input fitting the limit does not guarantee its
larger solved document will fit. An oversized encoded reply leaves the retained
answer on the worker; a saved document exceeding the limit produces a job error
instead of a deliverable answer.

`ORCAS_NATS_SERVER` supplies the default broker URL. Existing authentication uses
`NATS_TOKEN` or `NATS_CREDS`. Messenger's shared prefix is fixed to `agents`;
there is no prefix option. Credentials-file authentication also needs the
client's optional signing dependency:
`.venv/bin/python -m pip install 'nats-py[nkeys]>=2.15,<3'`.

## Run the integration checks

With the remote dependencies and a `nats-server` executable available:

```bash
REQUIRE_NATS_SERVER=1 .venv/bin/python -m unittest discover -s tests -p 'test_remote*.py' -v
```

These tests start their own isolated loopback broker and do not contact Dibbles.
Set `NATS_SERVER_BIN` if its executable is not on PATH. Without the required flag,
normal project tests skip broker integration when optional prerequisites are
missing.
