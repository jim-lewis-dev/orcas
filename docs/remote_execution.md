# One remote ORCAS solve

Run ORCAS on Dibbles and retrieve the checked answer from another computer.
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
client can resolve the hostname `dibbles`. Substitute your actual broker URL
where necessary. One reachable broker serves both computers.

## Start the worker on Dibbles

```bash
cd "$HOME/projects/orcas" &&
.venv/bin/python remote.py worker --server nats://127.0.0.1:4222
```

Wait for `orcas-dibbles ready; instance ...; one active solve.` Keep this worker
terminal open. Ctrl-C stops the worker and its active solver. Each worker must
have a unique name; `--name` changes the default `orcas-dibbles`.

## Submit the camera mission from the other computer

```bash
cd "$HOME/projects/orcas" &&
.venv/bin/python remote.py solve docs/drafts/camera_mission_example.echo \
  --server nats://dibbles:4222 -o build/remote-camera.json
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
  --server nats://dibbles:4222 -o build/remote-camera-again.json
```

Omit `solution` for a fresh search. Execution settings remain outside the
problem: `--backend`, `--threads`, `--seed` and `--time-limit` select this attempt.
The default is CP-SAT with one thread and unlimited solver time. CBC and GLPK
do not accept positive thread overrides; explicit seeds are CP-SAT-only.

## Retrieve a result later

`solve` waits in the client. Ctrl-C or closing that client does not cancel the
accepted remote job. Use `submit` instead of `solve` to exit immediately after
acceptance; it takes the same input and solver options without `-o`.

Both print `Job: INSTANCE/JOB_ID`. Replace `HANDLE` below with that complete value:

```bash
.venv/bin/python remote.py status HANDLE --server nats://dibbles:4222
.venv/bin/python remote.py result HANDLE --server nats://dibbles:4222 -o build/remote-camera.json
```

`result` exits 2 while work is still running and leaves the output unchanged.
After successful completion it exits 0 and saves the answer. A failed or
cancelled solve exits 1 and does not save an answer. Failed attempts never
return an old embedded solution as if this run succeeded.

`cancel HANDLE` stops an active solve. `forget HANDLE` releases a completed
job's record and result. Both use the same connection options as `status`.
Each worker retains at most 16 jobs by default (`--max-jobs` changes this).
It accepts one active solve; another distinct submission receives `busy` until
that solve finishes. There is no waiting queue in this version.

The handle is printed before the acceptance request is sent, so it remains
available if the reply is lost. A printed handle alone does not prove acceptance:
use `status` to check it. Running `submit` or `solve` again creates a new job ID;
use the existing handle to recover a previous submission. Repeating the exact
protocol submission with the same retained ID returns the existing job; changing
its contents is rejected. `forget` deletes that protection along with the record.

Jobs and results live in the worker's memory. A worker restart changes its
instance identity and rejects old handles. The client can then submit the
problem again. Current adapters return answers after solving; this interface
does not yet expose live candidates, priority scheduling or process pause/resume.

## Connection checks and limits

Check the worker without submitting a problem:

```bash
.venv/bin/python remote.py ping --server nats://dibbles:4222
```

| Message or symptom | Check |
|---|---|
| Cannot resolve `dibbles` | Use the broker's reachable LAN hostname or IP. |
| Connection refused or connection timeout | Check the existing broker address, port and network access. `127.0.0.1` on the client means the client itself. |
| Broker connects but worker does not reply | Confirm the worker's ready message, its `--name`, the client's `--worker`, and matching `--prefix` values. |
| `busy` | Retrieve or cancel the active job, then submit after it finishes. |
| Retained-job capacity reached | Retrieve wanted results and `forget` completed jobs. |
| `worker_restarted` | The previous worker session is gone; deliberately submit a new job. |
| Document or encoded-message size error | The document or full Messenger envelope exceeds its limit; this version does not split large transfers. |

`--request-timeout` defaults to five seconds per network operation. It does not
set the solver time limit and a timeout does not cancel accepted work.
`--time-limit 0` means unlimited solver time. The default document limit is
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
