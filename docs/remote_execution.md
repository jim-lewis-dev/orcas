# Remote ORCAS

`orcas` solves locally. `orcas-remote` sends work to a selected computer and
manages its queue. Both use the same model, backends and checked result format.
Install the same ORCAS version on every client and worker.

A **worker** runs ORCAS and owns its queue. The **NATS broker** carries messages
between clients and workers; it does not solve models. One broker can serve
several workers, and it can run on one of those computers. Agent Messenger
provides discovery and request/reply messaging over NATS. ORCAS uses the pinned
[Agent Messenger](https://github.com/jim-lewis-dev/agent_messenger) dependency in
`requirements-remote.txt`; it does not bundle or start a broker.

## Set up once

Follow the [installation guide](install.md) on each computer. Remote support is
optional; a plain local installation does not need it. To include remote support,
install both command names in `~/.local/bin` and save the client's default destination:

```bash
./install.py --remote --install-command \
  --remote-server nats://dibbles.local:4222 --remote-worker orcas-dibbles
```

For an existing installation that already builds and runs, add or update the remote
dependencies and commands without rebuilding native dependencies:

```bash
./install.py --remote-only --install-command \
  --remote-server nats://dibbles.local:4222 --remote-worker orcas-dibbles
```

The installer reports if `~/.local/bin` is not on PATH; it does not edit shell
profiles. The project-local remote command is `.venv/bin/orcas-remote`.
Change or inspect the saved defaults at any time:

```bash
orcas-remote config --server nats://dibbles.local:4222 --worker orcas-dibbles
orcas-remote config
```

Settings are per user, in `$XDG_CONFIG_HOME/orcas/remote.json` or
`~/.config/orcas/remote.json`. An explicit `--server` or `--worker` wins over
`ORCAS_NATS_SERVER` or `ORCAS_WORKER`, which win over saved settings. Without
any setting, the defaults are `nats://127.0.0.1:4222` and `orcas-dibbles`.
`127.0.0.1` always refers to the computer running that command.

On Dibbles, start the worker and keep its terminal open:

```bash
orcas-remote worker --name orcas-dibbles --server nats://127.0.0.1:4222
```

Wait for its ready message. On another solver computer, use a different name
and a broker address that computer can reach:

```bash
orcas-remote worker --name orcas-second --server nats://dibbles.local:4222
```

A worker's `--name` is its registration identity. The client's saved worker
selects a destination; it does not rename a service. Every worker needs a
unique name. Ctrl-C in the worker terminal stops the service and its running
and paused solver processes. Save wanted results before updating and restarting
workers. Source-archive installations do not need a Git checkout.

## Run and inspect a job

On Custard, with the defaults saved above:

```bash
orcas-remote run docs/drafts/camera_mission_example.echo --uniqueness
```

The client compiles Echo locally, submits the model and stays attached. It prints
the accepted name, such as `camera_mission_example-00001`, and the absolute
output path. This example reaches optimal utility **26** and finds multiple
optimal schedules. View its saved JSON with Sonar:

```bash
.venv/bin/python sonar.py camera_mission_example-00001.result.json
```

By default, output is saved **on the client, in the directory where the command
was invoked**, using `<job-name>.result.json`. An existing automatic filename is
never overwritten; another unique filename is chosen. Use `-o FILE` for an
explicit destination, such as `-o build/camera.json`. The displayed path is the
one to use for Sonar. Generated `.result.json` files are ignored by Git and source
exports. The authored input is unchanged unless you explicitly choose it as
output.

Only `run` creates a new job. Short numbers, padded numbers and exact full names
all select an existing job: `5`, `00005` and `roomba_furniture_rewards_hint-00005`.
Numbers belong to the selected worker, so include `--worker NAME` when needed.

| Command | Behavior |
|---|---|
| `workers` | Discover responding workers and inspect their hardware, memory and queue information. |
| `list` | Show the selected worker's jobs and live best scores, bounds and gaps. |
| `list --all` | Show queues for discovered workers. |
| `status JOB` | Show one snapshot of a job's state and progress. |
| `status JOB --live` | Follow progress; Ctrl-C detaches. |
| `get JOB` | Save the best available checked answer without changing the job. |
| `result JOB` | Reattach for completed-answer delivery and any requested uniqueness analysis. |
| `pause JOB` | Hold the job until explicitly resumed. |
| `resume JOB` | Release its hold; priority determines when it runs. |
| `priority JOB N` | Change priority, including while running or paused. |
| `stop JOB` | Finish a CP-SAT search early and retain its best answer. |
| `cancel JOB` | Cancel remaining work; live search improvements are discarded. |

Use `orcas-remote` before each command. `workers --live` and `list --live` refresh
their displays until Ctrl-C. `list --all --live` monitors multiple queues.
No command silently moves a job to another worker.

For example:

```bash
orcas-remote workers
orcas-remote list --live
orcas-remote status 5 --live
orcas-remote get 5 -o build/roomba-progress.json
orcas-remote pause 5
orcas-remote priority 4 20
orcas-remote resume 4
```

Use numbers from your own queue. To send a separate job to the second computer:

```bash
orcas-remote run docs/drafts/camera_mission_example.echo --worker orcas-second
```

Each worker runs one solver process at a time; that process can use multiple
threads. Omitting `--threads`, or specifying `--threads 0`, lets the backend
select its thread count **on the worker**. An explicit count such as
`--threads 8` applies to CP-SAT, HiGHS or SCIP. CBC and GLPK use their defaults.
Only CP-SAT accepts `--seed`. Saved settings distinguish automatic selection
(`threads: null`) from an explicit count.

## Progress and copying the best answer

ORCAS maximizes utility. A feasible schedule's **Best** score is a lower bound
on the optimum. The **Upper** bound limits how good any schedule can be. Their
difference is the absolute **Gap**, in utility points. Before the first schedule,
Best and Gap are absent; zero is a real score. A falling upper bound is useful
progress even when the best score is unchanged. Equal bounds establish
optimality only when supported by the solver's completed proof and validation.

For CP-SAT, every published best score has a complete candidate available for
copying. `get` checks that candidate against the original model and saves a
normal ORCAS JSON, including replayed resource levels. It also works while the
search is paused. It neither resumes nor stops the job, changes its priority,
releases a hold, nor removes it from the queue. A live copy is normally marked
`feasible`; it does not invent an optimality or uniqueness claim. If no candidate
exists, `get` explains that and leaves the destination untouched.

Live incumbent copying is available for CP-SAT. For every backend, `get` can
copy an already completed primary or final answer that is still retained.
A copy is a schedule to inspect or reuse as a hint, not a resumable search
checkpoint. Passing its JSON to a later `run` starts a new search with that hint;
it does not continue the previous search's internal state.

`stop JOB` asks CP-SAT to return through normal validation and answer delivery.
An attached `run` or `result` client saves the answer at its chosen destination.
If no client is attached, stop and receive it in one command:

```bash
orcas-remote stop 5 -o build/roomba-final.json
```

Without `-o`, `stop` leaves the outcome retained for `result JOB`. If there is no
validated answer, no result file is fabricated. A completed optimum remains
optimal when only its later uniqueness check is interrupted. `cancel` is the
hard stop; use `stop` when the live CP-SAT answer matters.

## Queues, memory and priorities

Higher nonnegative priorities run first; the default is 0. A strictly higher
priority preempts the running job. Equal priority does not interrupt it; when
selecting the next eligible job, original submission order breaks ties.
Priority changes never release a manual hold. `resume` makes a held job eligible
and reports whether it runs or is waiting behind another job.

A manual pause remains held even if the worker would otherwise be idle. An
automatically preempted job resumes when higher-priority work finishes, is
paused, is cancelled or loses priority. Check `status` for the confirmed paused
state. Active time excludes queued and paused time; elapsed time includes both.
Last improvement uses that active clock too: ten seconds of search, an hour
paused, and five more seconds of search means fifteen seconds since improvement.
It freezes while paused and after the primary search finishes. This measures
active elapsed seconds, not CPU seconds summed across solver threads.

Pausing keeps the process and its internal search state in RAM. It does not
free that memory. Queued jobs have no solver process until first selected.
`workers` reports available system memory and current queue/load information;
these are observations, not predicted solve speed or completion time. A worker
missing from discovery did not reply within that discovery window; it is not
proof that the machine has crashed.

The worker defaults to a maximum of 16 retained jobs (`worker --max-jobs N`).
Running, paused, queued and completed jobs awaiting delivery all count. This
is a **job-count limit, not a RAM limit**. There is no automatic RAM-based
admission rule or eviction of paused jobs. Large models can use several GiB
each. Watch available memory and save/finish unwanted searches before exhausting
it. The saved scheduler state is in memory, not durable across a worker restart.

Remote solves and uniqueness checks have unlimited engine time because backend
wall-clock limits can expire while their processes are paused. Stop or cancel
remote work deliberately; local ORCAS time-limit options are unchanged.

## Disconnects and answer delivery

Ctrl-C in a client detaches without cancelling accepted work. `status --live`
only observes; `get` only copies. Neither confirms delivery or removes a job.
`result` attaches to the existing job, saves its completed answer, waits for any
requested uniqueness check, then saves the final report and confirms delivery.
The worker removes the delivered job. Attaching never releases a manual hold.
An internal delivery receipt briefly lets other already-attached clients receive
the same terminal outcome, including a stop before any answer was found. Receipts
expire after two minutes without reads and are count-limited; they do not appear
in the queue or provide a permanent result archive. Two clients saving the same
answer to the same path are accepted; a different intervening edit is preserved.

Live monitoring and attached answer delivery retry transient connection failures
and display that progress is temporarily unavailable. They retain the exact job
and worker-session identity. If a worker restarts and reuses job number 5, the
old client does not follow the new job. Restarting the worker loses its in-memory
queue and undelivered answers; files already saved on a client remain intact.

Submission and control commands are not blindly retried after an uncertain
reply. If a `run` acceptance reply is lost, check `list` before submitting again.
For a timed-out pause/resume/priority request, inspect `status` before retrying.
A timeout is not evidence that a solve failed.

Explicit output files are atomically replaced. If a user edits an output while
an attached client is waiting, ORCAS preserves the edit and leaves the answer
available for retrieval to a different destination. Confirmation follows a
successful final save. A failed save or disconnect before confirmation leaves
the answer available. If saving succeeded but cleanup could not be confirmed,
the client says so; the saved answer remains valid.

If uniqueness fails or is cancelled after the primary schedule was completed,
answer delivery saves that schedule and reports the actual failure or
cancellation. A job with no answer leaves the destination untouched. Completed
outcome delivery also removes failed/cancelled job records. The worker is a
queue, not a permanent result archive.

## Connections and limits

`--server`, `--worker` and `--request-timeout` apply to an individual command.
The request timeout defaults to five seconds per network operation; it does not
limit a solve. Existing NATS authentication uses `NATS_TOKEN` or `NATS_CREDS`.
Credentials-file authentication also needs the optional signing dependency:

```bash
.venv/bin/python -m pip install 'nats-py[nkeys]>=2.15,<3'
```

ORCAS uses the actual broker payload limit, including the Messenger envelope.
Transfers are not split into chunks. A model can fit while its larger result
does not. An oversized reply does not acknowledge or discard a retained answer;
an oversized native output can prevent successful result capture. Increase the
broker's configured limit before submitting workloads that need larger documents.

| Symptom | Check |
|---|---|
| Hostname cannot resolve | Use the broker's reachable LAN hostname or IP. |
| Connection refused or connection timeout | Broker address, port and network. |
| Broker connects but worker does not reply | Worker ready message and exact registered name. |
| Job capacity reached | Receive retained outcomes or finish/cancel unwanted jobs and receive their outcomes. |
| Worker restarted | Previous session was lost; deliberately decide which jobs to run again. |
| No best answer yet | Let the search continue, or provide a valid hint in a new run. |

## Run the integration checks

With remote dependencies and a `nats-server` executable available:

```bash
REQUIRE_NATS_SERVER=1 .venv/bin/python -m unittest discover -s tests -p 'test_remote*.py' -v
```

The tests start isolated loopback brokers and do not contact Dibbles. Set
`NATS_SERVER_BIN` if the executable is not on PATH. Without the required flag,
normal project tests skip broker integration if prerequisites are unavailable.
