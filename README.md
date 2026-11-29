# ORCAS

**Schedule valuable events within real resource limits.**

ORCAS chooses which events to run and when to run them to maximize utility over
an integer time horizon. Describe the resources, event effects, and requirements;
ORCAS finds a schedule, checks it independently, and saves the result for inspection.
Use the same event/resource model for production, data processing, mission
planning, or movement through a grid.

- Model resources that are consumed, produced, reserved, or released over time.
- Express dependencies, availability windows, occurrence limits, synchronized
  events, sequences, and required final resource levels.
- Solve through CP-SAT, CBC, HiGHS, GLPK, or SCIP, with CP-SAT as the default.
- Reuse a previous solution as a hint, or check whether an optimum is unique.
- View schedules with Sonar, compare experiments with WAVE, or send work to a
  remote worker through Agent Messenger and NATS.

## Install and see a result

The verified installation target is **Ubuntu 24.04, x86_64, Python 3.12**.
From a complete source checkout or extracted source archive:

```bash
./install.py
```

Run it as your normal user. It installs missing system prerequisites, prepares
`.venv`, builds all five solver backends and ORCAS, runs the tests, and solves
the washer example. Plotting is included; remote messaging is an optional add-on. The first native build downloads dependencies and takes longer;
later runs reuse a compatible build. Build parallelism is selected from
available CPU and RAM, and the complete log is at `build/install.log`.

A successful install reports **optimal utility 200** and saves
`build/demo/washer.json`. On a desktop, open the result:

```bash
.venv/bin/python sonar.py build/demo/washer.json
```

If installation is interrupted, rerun the same installer command in the same directory.
See the [installation guide](docs/install.md#install-from-source) for obtaining
the source, prerequisites, troubleshooting, and source-archive installation.
The installer leaves your shell configuration and global Python environment alone.

## Describe a problem in Echo

This complete model has six time units and five battery units. Each capture
lasts two time units, consumes two battery units, and earns utility 10.
Save it as `capture.echo`:

```text
simulation duration 6

add resource "Battery" min 0 max 5 initial level 5

add event "Capture" duration 2 utility 10
using resources
  "Battery" -2 at start
```

Compile, solve, and view it:

```bash
bin/echo capture.echo -o build/capture.json
bin/orcas build/capture.json
.venv/bin/python sonar.py build/capture.json
```

The optimum is **20**: two captures fit, while a third would require more
battery than is available. The solver chooses their start times. Echo supports
readable names and comments; JSON is also accepted directly by ORCAS.

**A solved JSON contains the problem and its `solution`.** ORCAS writes the
answer into its input JSON, so keep authored models as source and compiled or
copied working files under `build/`. Echo leaves its source untouched.

| Tool | What it does |
|---|---|
| Echo (`bin/echo`) | Converts readable `.echo` definitions to model JSON and back. |
| ORCAS (`bin/orcas`) | Solves the model and saves a checked event/resource schedule. |
| Sonar (`sonar.py`) | Plots events, resource levels, and accumulated utility. |
| Remote ORCAS (`orcas-remote`) | Queues and monitors jobs on this computer or another, with priorities and pause/resume. |
| WAVE (`wave.py`) | Compares the effect of specified changes to a model. |
| Wayfinder (`bin/wayfinder`) | Generates scheduling models from grid-planning parameters. |

The [Echo example catalog](docs/echo_examples.md) covers resource handoff,
prerequisites, conversions, synchronized events, and more. The
[language reference](docs/echo_design.txt) documents the full syntax.

## Trust and reuse the answer

ORCAS checks the returned integer assignment, independently validates the event
schedule and utility, and replays resource levels before saving. `optimal`
means the backend proved optimality; `feasible` means a checked schedule was
found but optimality remains unproved. Infeasibility, an inconclusive search,
invalid input, and solver errors remain distinct outcomes.

Run ORCAS again on a solved JSON to use its embedded event schedule as a hint:

```bash
bin/orcas build/capture.json
```

A problem without a `solution` starts from scratch. With a saved solution,
ORCAS checks it against the current requirements and can move, add, or remove
starts. No hint file or hint switch is needed. A new solve does not inherit the
previous run's optimality claim.

Press Ctrl-C during a local solve to request a graceful stop and save the best
validated schedule available. If none is available, the input remains unchanged.
ORCAS finishes checking and saving before it exits. For pause/resume, priorities,
or detachable monitoring, use a remote worker on the same computer or another.

To see whether a schedule has an equally good alternative, use the bundled
camera mission:

```bash
bin/echo docs/drafts/camera_mission_example.echo -o build/camera.json
bin/orcas build/camera.json --uniqueness
.venv/bin/python sonar.py build/camera.json
```

Expected result: **optimal utility 26**, **uniqueness multiple**. Sonar
shows the two event schedules in aligned panels and overlays their utility
curves. Its resource plot shows the primary schedule. A uniqueness check can
also prove `unique` or report that it did not establish either conclusion.

![Sonar compares two optimal camera mission schedules, with primary events in orange and alternative events in teal.](docs/images/camera_schedule.png)

*Actual Sonar output for the camera mission: both schedules achieve utility 26.*

[Model and result details](docs/model_and_results.md) explain saved fields,
validation, hint behavior, uniqueness, backend differences, and modeling limits.

## Clean a furnished room

Visit every accessible floor cell, steer around the couch and coffee table,
and return to the charging dock with as little movement as possible. This
6x6 room has 32 accessible cells; revisits are allowed when the route needs them.

![Two optimal cleaning routes: an empty 6x6 room on the left takes 36 moves, and the furnished room on the right takes 34. Both cover every floor cell and return to the dock.](docs/images/roomba_furniture.png)

*Left: 36 floor cells in 36 moves. Right: 32 floor cells around furniture in
34 moves. Both routes return to the dock and are proved optimal.*

Wayfinder turns the room into ordinary events and resources: each move
transfers occupancy between neighboring cells. Required entries ensure full
coverage, a final resource level brings the robot home, and a cost of one
point per move favors shorter routes. Follow the
[furnished-room walkthrough](problems/roomba/README.md) to generate, solve,
and plot it locally or on a remote worker.

## Run jobs remotely

Use `orcas` for local solving and `orcas-remote` to manage remote jobs. Include
remote support during installation and save the client defaults once:

```bash
./install.py --remote --install-command
orcas-remote config --server nats://BROKER_HOST:4222 --worker orcas-dibbles
```

For an existing local installation, use `./install.py --remote-only --install-command`
to add remote support without rebuilding the native solvers. The installer reports
if `~/.local/bin` needs adding to your PATH. Without the
optional command links, use `bin/orcas` and `.venv/bin/orcas-remote` from the
project directory.

Command installation also adds Bash tab completion for both commands. It
completes options, input files, solver backends, discovered workers, and jobs
on the selected worker. Open a new terminal, or enable it immediately with
`source completions/orcas.bash` from the project directory. Completion stays
quiet when a worker is unavailable.

The remote worker does the solving. The NATS broker carries messages between
clients and workers; it can run on the same computer as a worker. Remote installation adds
[Agent Messenger](https://github.com/jim-lewis-dev/agent_messenger) for communication
and uses an existing NATS broker. On the solving computer:

```bash
orcas-remote worker --name orcas-dibbles --server nats://BROKER_HOST:4222
```

For optional startup after reboot, configure a worker service on the solving
computer instead:

```bash
./install.py --remote-only --worker-service orcas-dibbles \
  --remote-server nats://BROKER_HOST:4222
```

This runs the worker as your user. Ordinary installer reruns do not restart
an active worker. The [installation guide](docs/install.md) explains service
control and broker authentication.

On the client:

```bash
orcas-remote run docs/drafts/camera_mission_example.echo --uniqueness
```

`run` prints the job name and output path, follows progress, and saves the
validated answer. The default is a unique `<job-name>.result.json` in the
client's current directory; use `-o FILE` to choose another path. It waits for
requested uniqueness, updates the saved answer, then removes the delivered job
from the worker. CP-SAT selects its search thread count on the worker unless
you specify it, for example `--threads 8`.

Use `workers` to discover solving computers, `list --live` to watch the selected
queue, and `status JOB --live` to follow a job. Ctrl-C detaches without cancelling
accepted work. `get JOB` copies the best available checked answer while search
continues; `result JOB` reattaches for final delivery. `stop JOB` finishes early
and retains the best schedule on all five backends. Pause, resume, and priority changes
control which job runs. Paused searches retain RAM and do not survive worker exit.

Add `--time-limit 60` to `run` for a 60-second active job budget, including any
requested uniqueness check. Waiting and paused time do not count. The default
is unlimited. At expiry, the worker stops gracefully and delivers its best
validated answer; with no feasible answer, it reports that no result was saved.
Validation and saving can take a little extra time. Local `orcas --time-limit`
also shares its budget across solving and uniqueness.

The [remote execution guide](docs/remote_execution.md) explains setup, all
commands, multiple workers, result delivery, and connection recovery.

## Explore worthwhile changes with WAVE

WAVE runs experiments on copies of a model: change initial resource levels,
event resource profiles, occurrence limits, or complete event alternatives,
then compare the attainable utility. It can also test combinations of changes.

```bash
.venv/bin/python wave.py problems/wave/model.echo problems/wave/study.json \
  --threads 1 -o build/wave.json
```

The supplied study demonstrates complementary resources: the original earns
**10**, increasing either resource alone changes nothing, and increasing both
unlocks **25**. WAVE distinguishes proved results from bounds and unfinished
searches. See the [WAVE guide](docs/wave_design.md) for the study format and
interpretation of its comparisons.

## Build and test

After installation, rebuild and run all project tests with:

```bash
make -j2 test PYTHON=.venv/bin/python
```

Tests cover all five solver adapters, independent schedule validation, saved
results, Echo, WAVE, Sonar rendering, remote job lifecycle, and grid generation.
Real remote integration tests require `nats-server`; the
[remote test instructions](docs/remote_execution.md#run-the-integration-checks)
show how to require those checks rather than skip unavailable prerequisites.
Echo and Wayfinder can also be built without OR-Tools:
`make bin/echo bin/wayfinder`.

## Documentation

| Guide | Start here for |
|---|---|
| [Installation](docs/install.md) | Setup, dependencies, updates, and troubleshooting. |
| [Echo reference](docs/echo_design.txt) | Every authoring statement and its meaning. |
| [Examples](docs/echo_examples.md) | Runnable event/resource models and expected behavior. |
| [Models and results](docs/model_and_results.md) | Scheduling semantics, validation, hints, and saved answers. |
| [Remote execution](docs/remote_execution.md) | Workers, live queues, priorities, pause/resume, and retrieving answers. |
| [WAVE](docs/wave_design.md) | Designing and comparing experiments. |
| [Wayfinder](docs/WAYFINDER/Wayfinder%20README.txt) | Grid-planning model generation. |

## License

Copyright (c) 2026 Jim Lewis. [MIT License](LICENSE).
Bundled code and installed dependencies retain their own licenses; see
[third-party notices](THIRD_PARTY_NOTICES.md).
