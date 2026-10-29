# Remote ORCAS execution

Submit problems to Dibbles, control their priorities, and retrieve checked answers
from another computer.
The worker uses your existing NATS server through
[Agent Messenger](https://github.com/jim-lewis-dev/agent_messenger), pinned to
`ec34a8cb25623a6b7675830d739fa82c4dcbf157` in `requirements-remote.txt`.
Its transport dependency is also pinned by Agent Messenger. No copy of either
library is bundled into ORCAS.

## Prepare both computers

Update both the client on Custard and the worker on Dibbles: the new client
requires the updated worker's progress fields. Both need a working ORCAS
installation. Apply `ORCAS.zip`
with `python3 update.py` in the main Git checkout. If Dibbles was installed from
a source archive, it has no Git history and cannot use that updater directly.
Create a new archive with `python3 export.py --source` in the updated checkout,
then copy it to `~/Downloads` on Dibbles. Stop the old worker before updating.
This update changes Python code and documentation; an existing current
installation needs no native rebuild or dependency reinstall. Extract it:

```bash
tar -xzf "$HOME/Downloads/ORCAS-source.tar.gz" -C "$HOME/projects"
```

Restart the worker with the updated source using the command below. Preserve
local source edits before extracting over an installation. For a fresh computer, follow the
[source installation instructions](install.md) instead.

For a first remote setup, install the optional messaging dependency in each
ORCAS environment:

```bash
cd "$HOME/projects/orcas" &&
.venv/bin/python -m pip install -r requirements-remote.txt
```

The examples below assume the existing broker listens on port 4222 and the
client can resolve the hostname `dibbles.local`. Substitute your actual broker URL
where necessary. One reachable broker serves both computers.

## Start the worker on Dibbles

```bash
cd "$HOME/projects/orcas" &&
.venv/bin/python remote.py worker --server nats://127.0.0.1:4222
```

Wait for the `orcas-dibbles ready` message. Keep this worker terminal open.
Ctrl-C stops the worker and all its running or paused solver processes. Each
worker must have a unique name; `--name` changes the default `orcas-dibbles`.

## Submit the camera mission from Custard

```bash
cd "$HOME/projects/orcas" &&
.venv/bin/python remote.py solve docs/drafts/camera_mission_example.echo \
  --server nats://dibbles.local:4222 -o build/remote-camera.json
```

The client compiles Echo locally, sends the problem, prints its job name after
acceptance, then waits for the result. Expect `optimal: utility 26` and a saved
`build/remote-camera.json`. View it with:

```bash
.venv/bin/python sonar.py build/remote-camera.json
```

While waiting, the client prints state changes it observes, such as `queued`,
`running` and `succeeded`. It also prints `Phase: Solving` or
`Phase: Checking uniqueness` when those phases are observed. A short job can
finish between polls; the client does not invent a `running` message afterward.
`status` and `list` also show the current phase and primary-answer availability.

This mission schedules preparation, cooling, capture and downlink events under
battery, camera and image-buffer constraints. At most two capture/downlink
pairs fit its occurrence limits, and each pair is worth 13. A feasible two-pair
schedule attains 26. Different optimal event starts are valid.

The client input stays unchanged when a separate output path is used. Only a
checked result replaces the output, atomically; an output edited
while waiting is preserved. Raw JSON input is forwarded without re-encoding
its numeric tokens or discarding duplicate keys before ORCAS validates it.

Submit a previously solved JSON to use its solution as the hint:

```bash
.venv/bin/python remote.py solve build/remote-camera.json \
  --server nats://dibbles.local:4222 -o build/remote-camera-again.json
```

Omit `solution` for a fresh search. Execution settings remain outside the
problem: `--backend`, `--threads` and `--seed` select this attempt.
The default is CP-SAT with one thread. Remote solves require unlimited engine
time (`--time-limit 0`); nonzero limits are rejected because engine wall-clock
timers can expire while a process is paused. Use `cancel` to stop work you no
longer want. CBC and GLPK do not accept positive thread overrides; explicit
seeds are CP-SAT-only. Local ORCAS time limits are unchanged.

## Check uniqueness

Add `--uniqueness` to `solve` or `submit`:

```bash
.venv/bin/python remote.py solve docs/drafts/camera_mission_example.echo \
  --server nats://dibbles.local:4222 --uniqueness -o build/remote-camera.json
```

After proving the optimum, ORCAS looks for a different event schedule with the
same utility. The camera example returns optimal utility **26** and
`Uniqueness: multiple` on all five backends. Its saved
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

The uniqueness check has no time limit and can be paused with its job. `solve`
waits for its completed report. A separate `result --primary` request can retrieve
the completed, validated primary answer while the check runs or is paused;
see below. No improving candidates are exposed during the main search.
The local executable also accepts
`--uniqueness`; local `--uniqueness-time-limit S` remains available for a bounded
check. Choose one of those local options.

Open the completed JSON with the same Sonar command. For `multiple`, it compares
the event schedules in aligned primary and alternative panels: shared starts
are gray, primary-only starts orange, and alternative-only starts teal. The
utility plot overlays both schedules and checks that both recomputed totals
equal the saved optimum. The resource plot is explicitly primary-only.
Other uniqueness outcomes keep the existing plots.

## Retrieve a result later

`solve` waits in the client. Ctrl-C or closing that client does not cancel the
accepted remote job. Use `submit` instead of `solve` to exit immediately after
acceptance; it takes the same input and solver options without `-o`.

Jobs use the submitted filename plus a number. On a fresh worker, the first
submission of `camera_mission_example.echo` becomes
`camera_mission_example-00001`; the next job receives number 2, whatever its
filename. The worker assigns these numbers, so simultaneous submissions cannot
claim the same one.

Use `list` to see the current jobs. Commands accept either the full name or the
number, with or without leading zeros. For job 1:

```bash
.venv/bin/python remote.py list --server nats://dibbles.local:4222
.venv/bin/python remote.py status 1 --server nats://dibbles.local:4222
.venv/bin/python remote.py result 1 --server nats://dibbles.local:4222 -o build/remote-camera.json
```

`status camera_mission_example-00001` addresses that same job. If other jobs were
submitted first, use the number shown by `list` instead of 1.

Ordinary `result` retrieves only a completed result. It exits 2 while work is
queued, running, paused or cancelling and leaves the output unchanged. After
successful completion it exits 0 and saves the answer. A failed or cancelled
solve exits 1 and does not save an answer.

To reattach and wait for that complete result, including requested uniqueness:

```bash
.venv/bin/python remote.py result 1 --wait \
  --server nats://dibbles.local:4222 -o build/remote-camera.json
```

This prints observed state and phase changes just like `solve`. Ctrl-C stops
waiting without cancelling the job.

To save the completed primary answer before uniqueness finishes:

```bash
.venv/bin/python remote.py result 1 --primary \
  --server nats://dibbles.local:4222 -o build/camera-primary.json
```

Add `--wait` to that command to wait until the primary is available. Without
`--wait`, an unfinished job with no primary yet exits 2 and leaves the output
unchanged. The primary is the answer saved after the main search and independent
validation, not a snapshot of a search still improving its answer. It can be
retrieved after uniqueness is paused, cancelled or fails; the client still
reports the actual job state. Successfully saving it exits 0. If the job ends
without a validated primary, the request exits 1.

When the complete result is already available, `--primary` returns that result
with its uniqueness report. A primary saved before the report is available has
no uniqueness claim; retrieve the complete result later to obtain the report.
Neither retrieval mode returns an old embedded solution as this run's answer.

`cancel 1` cancels job 1, including a queued or paused job.
`forget 1` releases its terminal record and result; cancel or finish
work before forgetting it. Both use the same connection options as `status`.

## Queue, priorities and pause/resume

Every accepted problem enters the worker's in-memory queue. Higher numeric
priorities run first; `--priority` defaults to 0 and accepts nonnegative integers.
When choosing the next job, equal priorities use original submission order.
Only a strictly higher-priority eligible job preempts running work. The worker runs one solver at a time.

Set the broker URL once for these commands:

```bash
export ORCAS_NATS_SERVER=nats://dibbles.local:4222
.venv/bin/python remote.py submit docs/drafts/camera_mission_example.echo --priority 10
.venv/bin/python remote.py list
```

For job 1, these commands control its progress:

| Command | Effect |
|---|---|
| `remote.py status 1` | Inspect its state, priority and process ID. |
| `remote.py pause 1` | Hold it until explicitly resumed; pause its process if it has started. |
| `remote.py resume 1` | Release the manual hold; it runs when its priority wins. |
| `remote.py priority 1 20` | Change its priority to 20 and reconsider which eligible job should run. |
| `remote.py cancel 1` | Cancel it, including a queued or paused job. |
| `remote.py result 1 -o build/answer.json` | Retrieve its successful final result. |
| `remote.py result 1 --wait -o build/answer.json` | Reattach and wait for the final result. |
| `remote.py result 1 --primary -o build/primary.json` | Retrieve its completed primary answer; add `--wait` to wait for it. |
| `remote.py forget 1` | Release its terminal record and retained result. |

Run each command with `.venv/bin/python`. `list` shows all retained jobs in a
compact table. Status distinguishes an explicit manual hold from an automatic preemption.
A manually paused job stays held even when the worker would otherwise be idle.
Pausing a job before it starts also holds it, without starting a process.
Commands acknowledge the requested change promptly; check `status` for `paused`
to confirm that a running process has stopped. Status reports active time
separately from total elapsed time, excluding time queued or paused from the
active count.
A preempted job remains eligible and resumes automatically when higher-priority
work finishes, is paused, is cancelled, or loses priority.

A waiting job has no solver process until first selected. Once started, pausing
keeps that same process and its internal search state in RAM. Resume continues
that search. Pausing does not create a saved candidate or checkpoint. If the
primary solve already finished, `result --primary` can retrieve that answer
while uniqueness remains paused. Submitting an embedded solution starts a new
search with that candidate; it is a separate operation.

The worker retains at most 16 jobs by default (`--max-jobs` changes this).
Queued, running, paused and terminal jobs all count toward this limit. When
full, new submissions are rejected; retrieve wanted results and `forget`
terminal jobs to make room. This bounds the number of solver processes, not
their RAM usage. Paused processes still consume memory, and one large problem
can require more memory than several small ones. The worker does not discard
paused search state to make room.

To check preemption, generate the larger route-planning example on Custard:

```bash
mkdir -p build
bin/wayfinder problems/roomba/weighted_obstacles.json > build/remote-route.json
.venv/bin/python remote.py submit build/remote-route.json --priority 1
```

1. Find its job number with `list`, then check `status` for its process ID once
   it is running. The name is `remote-route-00001` if this is job 1.
2. Submit the camera example with `--priority 10`. The first job pauses; the
   camera job returns optimal utility 26.
3. Check the original job again: it resumes with the same process ID.
4. Manually `pause` it and verify it remains held, then `resume` it and retrieve
   its final result, or `cancel` it.

The camera example can finish too quickly to catch its running state in a
separate status request. Use a longer problem for the first job; increasing
priority changes execution order, not the problem's utility.

## Session lifetime and retries

The worker assigns the name when it accepts a submission. If the acceptance
reply is lost, run `list` before submitting again: the job may already be
running. A new `submit` or `solve` command creates a new job. Use the listed name
or number to inspect and retrieve an existing one.

Numbers increase throughout the worker session and are never reused after
`forget`. Five digits is the minimum padding; numbering does not wrap at 99999.
Jobs and results live in the worker's memory. Restarting it clears them and
starts numbering again. Names and numbers always address the current worker
session, so check `list` after a restart. The client detects a restart between
connecting and acting rather than applying that request to the new session.

Closing a client leaves accepted jobs running. Stopping the worker loses
unfinished searches and retained results, including completed primary answers
not yet retrieved. This interface does not expose improving candidates during
the main search.

## Connection checks and limits

Check the worker without submitting a problem:

```bash
.venv/bin/python remote.py ping --server nats://dibbles.local:4222
```

| Message or symptom | Check |
|---|---|
| Cannot resolve `dibbles.local` | Use the broker's reachable LAN hostname or IP. |
| Connection refused or connection timeout | Check the existing broker address, port and network access. `127.0.0.1` on the client means the client itself. |
| Broker connects but worker does not reply | Confirm the worker's ready message, its `--name`, the client's `--worker`, and matching `--prefix` values. |
| Retained-job capacity reached | Retrieve wanted results and `forget` completed jobs. |
| `worker_restarted` | The previous worker session is gone; deliberately submit a new job. |
| Document or encoded-message size error | The document or full Messenger envelope exceeds its limit; this version does not split large transfers. |

`--request-timeout` defaults to five seconds per network operation. It does not
set the solver time limit and a timeout does not cancel accepted work.
Only `--time-limit 0` is accepted for remote solves. The default document limit is
1 MiB (`--max-document-bytes` on the worker); the broker's negotiated payload
limit also applies to the full encoded request or reply.

Use `ORCAS_NATS_SERVER` to supply the default broker URL instead of repeating
`--server`. Existing token or credentials-file configurations can use the
`NATS_TOKEN` or `NATS_CREDS` environment variables. The default Messenger prefix
is `agents`; use matching `--prefix` values when your deployment uses another.
Credentials-file authentication also needs the client's optional signing
dependency: `.venv/bin/python -m pip install 'nats-py[nkeys]>=2.15,<3'`.

## Run the integration checks

With the remote dependencies and a `nats-server` executable available:

```bash
REQUIRE_NATS_SERVER=1 .venv/bin/python -m unittest discover -s tests -p 'test_remote*.py' -v
```

These tests start their own isolated loopback broker. They do not contact the
configured Dibbles server. Set `NATS_SERVER_BIN` if its executable is not on
PATH. Without the required flag, normal project tests skip broker integration
when its optional prerequisites are missing.
