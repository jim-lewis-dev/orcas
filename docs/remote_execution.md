# Remote ORCAS execution

Submit problems to Dibbles, control their priorities, and retrieve checked answers
from another computer.
The worker uses your existing NATS server through
[Agent Messenger](https://github.com/jim-lewis-dev/agent_messenger), pinned to
`ec34a8cb25623a6b7675830d739fa82c4dcbf157` in `requirements-remote.txt`.
Its transport dependency is also pinned by Agent Messenger. No copy of either
library is bundled into ORCAS.

## Prepare both computers

Both need the updated ORCAS source and a working installation. Apply `ORCAS.zip`
with `python3 update.py` in the main Git checkout. If Dibbles was installed from
a source archive, it has no Git history and cannot use that updater directly.
Create a new archive with `python3 export.py --source` in the updated checkout,
copy it to Dibbles and follow the [source installation instructions](install.md).
Keep any local source edits before extracting over an existing installation.
The installer reuses compatible native dependencies and checks the new source.

Install the optional messaging dependency in each ORCAS environment:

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

Wait for `orcas-dibbles ready; instance ...`. Keep this worker terminal open.
Ctrl-C stops the worker and all its running or paused solver processes. Each
worker must have a unique name; `--name` changes the default `orcas-dibbles`.

## Submit the camera mission from Custard

```bash
cd "$HOME/projects/orcas" &&
.venv/bin/python remote.py solve docs/drafts/camera_mission_example.echo \
  --server nats://dibbles.local:4222 -o build/remote-camera.json
```

The client compiles Echo locally, sends the problem, prints a job handle and
acceptance, then waits for the result. Expect `optimal: utility 26` and a saved
`build/remote-camera.json`. View it with:

```bash
.venv/bin/python sonar.py build/remote-camera.json
```

This mission schedules preparation, cooling, capture and downlink events under
battery, camera and image-buffer constraints. At most two capture/downlink
pairs fit its occurrence limits, and each pair is worth 13. A feasible two-pair
schedule attains 26. Different optimal event starts are valid.

The client input stays unchanged when a separate output path is used. Only a
successful, checked result replaces the output, atomically; an output edited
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

## Retrieve a result later

`solve` waits in the client. Ctrl-C or closing that client does not cancel the
accepted remote job. Use `submit` instead of `solve` to exit immediately after
acceptance; it takes the same input and solver options without `-o`.

Both print `Job: INSTANCE/JOB_ID`. Replace `HANDLE` below with that complete value:

```bash
.venv/bin/python remote.py status HANDLE --server nats://dibbles.local:4222
.venv/bin/python remote.py result HANDLE --server nats://dibbles.local:4222 -o build/remote-camera.json
```

`result` exits 2 while work is queued, running, paused or cancelling and leaves
the output unchanged.
After successful completion it exits 0 and saves the answer. A failed or
cancelled solve exits 1 and does not save an answer. Failed attempts never
return an old embedded solution as if this run succeeded.

`cancel HANDLE` cancels queued work or stops a running or paused solver.
`forget HANDLE` releases a terminal job's record and result; cancel or finish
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

Use the complete printed handle in the following commands:

| Command | Effect |
|---|---|
| `remote.py status HANDLE` | Inspect one job, including its state, priority and process ID. |
| `remote.py pause HANDLE` | Hold the job until explicitly resumed; pause its process if it has started. |
| `remote.py resume HANDLE` | Release the manual hold; the job runs when its priority wins. |
| `remote.py priority HANDLE 20` | Change the job's priority and reconsider which eligible job should run. |
| `remote.py cancel HANDLE` | Cancel the job, including a queued or paused one. |
| `remote.py result HANDLE -o build/answer.json` | Retrieve a successful final result. |
| `remote.py forget HANDLE` | Release a terminal job and its retained result. |

Run each command with `.venv/bin/python`. `list` inspects all retained jobs;
`held` distinguishes an explicit manual hold from an automatic preemption.
A manually paused job stays held even when the worker would otherwise be idle.
Pausing a job before it starts also holds it; its `pid` remains null.
Commands acknowledge the requested change promptly. A `pause` reply can briefly
show `running` with `held: true`; check `status` for `paused` to confirm the stop.
Status reports `active_seconds` separately from total `elapsed_seconds`, excluding time
queued or paused from the active count.
A preempted job remains eligible and resumes automatically when higher-priority
work finishes, is paused, is cancelled, or loses priority.

A waiting job has no solver process until first selected. Once started, pausing
keeps that same process and its internal search state in RAM. Resume continues
that search. It does not create a saved candidate or checkpoint, and `result`
does not provide a partial answer while a job is paused. Submitting an embedded
solution starts a new search with that candidate; it is a separate operation.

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

1. Record its handle and `pid` from `status` once it is running.
2. Submit the camera example with `--priority 10`. The first job pauses; the
   camera job returns optimal utility 26.
3. Check the original job again: it resumes with the same `pid`.
4. Manually `pause` it and verify it remains held, then `resume` it and retrieve
   its final result, or `cancel` it.

The camera example can finish too quickly to catch its running state in a
separate status request. Use a longer problem for the first job; increasing
priority changes execution order, not the problem's utility.

## Session lifetime and retries

The handle is printed before the acceptance request is sent, so it remains
available if the reply is lost. A printed handle alone does not prove acceptance:
use `status` to check it. Running `submit` or `solve` again creates a new job ID;
use the existing handle to recover a previous submission. Repeating the exact
protocol submission with the same retained ID and original priority returns the
existing job; changing its submitted contents is rejected. A later `priority`
command changes scheduling without changing that submission identity. `forget`
deletes that protection along with the record.

Jobs and results live in the worker's memory. A worker restart changes its
instance identity and rejects old handles. The client can then submit the
problem again. Current adapters return answers after solving; this interface
does not yet expose live candidates. Closing a client leaves the worker and its
jobs running; stopping the worker loses unfinished searches and retained results.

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
