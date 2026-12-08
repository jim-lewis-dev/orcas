# ORCAS -- Killer Scheduling

**Optimal Resource Constrained Activity Scheduler** finds the most valuable
schedule your resources can support.

Describe events, resource use, dependencies and timing requirements; solve
with CP-SAT, CBC, HiGHS, GLPK or SCIP; then inspect the checked schedule in Sonar.
The same model covers production, mission planning and movement through a grid.

## Install and see a result

On Ubuntu 24.04 x86_64:

```bash
git clone https://github.com/jim-lewis-dev/orcas.git
cd orcas
./install.py --install-command
```

From a complete source archive, enter the extracted `orcas` directory and run
the same installer.

Run as your normal user. The installer prepares dependencies, builds all five
backends, runs the tests and solves the washer example: **optimal utility 200**.
It installs the `orcas` command and Bash completion; plotting is included.
The first native build takes longer. Interrupted installs resume when rerun.
See the [installation guide](docs/install.md) for source downloads, command PATH
setup and troubleshooting. The complete log is `build/install.log`.

Open the saved demonstration on a desktop:

```bash
.venv/bin/python sonar.py build/demo/washer.json
```

Remote solving is optional. A local installation needs no broker or worker.

## Examples

| Example | What it shows |
|---|---|
| [Wash and dry clothes](problems/washer_problem/problem_statement.echo) | Reserve shared capacity and turn completed work into value. |
| [Camera mission planning](problems/camera_mission/README.md) | Fit imaging and downlinks within a battery budget; compare equally good schedules. |
| [Clean a room and return to dock](problems/roomba/README.md) | Cover every floor cell, avoid furniture and minimize movement. |
| [Build a house](psplib/housebuilding/problem_statement.echo) | Coordinate prerequisites, shared resources and an inspection window. |
| [Currency conversions](psplib/conversions/problem_statement.echo) | Chain instantaneous exchanges at the same time boundary. |
| [Navigate a maze](problems/maze/README.md) | Turn a repeatable 11x11 maze into events and resources. |
| [Satellite imaging and downlink](problems/satellite_imaging/README.md) | Balance pointing, cooling, processing and transmission; check a bound by hand. |

The [example guide](docs/echo_examples.md) gives commands and expected outcomes,
with an optional larger satellite model at the end. Small feature fixtures are
listed separately in the [model reference](docs/model_and_results.md#reference-models).

### Clean Room and Return to Dock

![Optimal cleaning routes: an empty 6x6 room takes 36 moves; the furnished room takes 34. Both cover every floor cell and return to the dock.](docs/images/roomba_furniture.png)

The empty room has 36 floor cells; furniture leaves 32. Both pictured routes
are proved optimal. Revisits are allowed when the shortest closed route needs
them. [Generate, solve and view either room.](problems/roomba/README.md)

### Camera mission planning

![Sonar compares two camera schedules, each with optimal utility 26.](docs/images/camera_schedule.png)

The camera mission earns **26** in more than one way. `--uniqueness` finds an
alternative optimum, and Sonar shows both schedules. The
[camera walkthrough](problems/camera_mission/README.md) explains why 26 is best.

For a longer mission, the [500-tick satellite example](problems/capture_data/README.md)
coordinates four observations and downlinks for **optimal utility 400**. Its saved
result opens directly in Sonar.

## Describe a model

Echo is ORCAS's readable input language. This model can afford two captures,
earning **20**:

```text
simulation duration 6
add resource "Battery" min 0 max 5 initial level 5
add event "Capture" duration 2 utility 10
using resources
  "Battery" -2 at start
```

Save it as `capture.echo`, then compile, solve and view it:

```bash
bin/echo capture.echo -o build/capture.json
bin/orcas build/capture.json
.venv/bin/python sonar.py build/capture.json
```

Local ORCAS saves the answer into its input JSON. Keep authored models as source
and generated working files under `build/`. Echo leaves its source untouched.
See the [Echo reference](docs/echo_design.txt) for the complete language.

## Trust and reuse the answer

Every saved schedule is independently checked for timing, resource use and
utility. `optimal` means the backend proved optimality; `feasible` means a checked
schedule was found with optimality still unproved. Invalid input, infeasibility,
inconclusive search and solver errors remain distinct outcomes.

Run ORCAS on a solved JSON to use its schedule as a hint. Starts may move unless
the model requires them. Press Ctrl-C during a local solve to stop gracefully
and save the best validated answer; with no answer, the input stays unchanged.
`--time-limit SECONDS` budgets the whole solve, including optional uniqueness.
[Models and results](docs/model_and_results.md) explains the details.

## Run jobs remotely

Remote workers provide queues, priorities, pause/resume and detachable progress.
They can run on this computer or another. A reachable NATS broker carries messages;
the workers do the solving. Install remote support on each participating computer:

```bash
./install.py --remote --install-command
```

On the solving computer, start a worker with a unique name:

```bash
orcas-remote worker --name orcas-worker --server nats://BROKER_HOST:4222
```

On the client, save its destination once and submit a job:

```bash
orcas-remote config --server nats://BROKER_HOST:4222 --worker orcas-worker
orcas-remote run problems/camera_mission/problem_statement.echo --uniqueness \
  -o build/camera_remote.json
```

Replace `BROKER_HOST` with your broker's hostname. `workers` discovers workers;
`list --all --live` watches their queues. `get JOB` copies an available answer
while search continues; `stop JOB -o FILE` finishes and saves the best answer.
Client Ctrl-C detaches. Results are saved on the client. Paused searches retain
RAM, and worker restarts lose queues and uncollected answers.

The [remote guide](docs/remote_execution.md) covers all commands and saved defaults.
[Optional startup after reboot](docs/install.md#optional-automatic-worker-startup)
keeps a worker available without an open terminal.

For a CP-SAT portfolio, give one job to several named workers with
`orcas-remote run MODEL --workers alpha beta`. Each searches the complete model
with its own seed. The supervisor keeps the best schedule and can combine it
with another worker's proof. [Portfolio commands and proof rules](docs/remote_execution.md#run-a-cp-sat-portfolio)

## Compare changes with WAVE

How much does a smaller battery change the camera mission? WAVE solves copies
of the same model while preserving the six-unit final reserve:

```bash
.venv/bin/python wave.py problems/camera_mission/problem_statement.echo \
  problems/camera_mission/battery_study.json --threads 1 -o build/camera_battery.json
```

Starting with **20** battery units allows two imaging/downlink cycles for utility
**26**; starting with **13** allows one for **13**. WAVE also compares resource
profiles, event alternatives and combinations. See the [WAVE guide](docs/wave_design.md).

## Development and documentation

Run the tests after installation:

```bash
make -j2 test PYTHON=.venv/bin/python
```

Tests cover all five backends, validation, saving, Echo, Sonar, WAVE, grid
planning and remote job handling. [Broker integration tests](docs/remote_execution.md#run-the-integration-checks)
require optional remote dependencies and `nats-server`.
The [documentation index](docs/README.md) links the complete guides.

## License

Copyright (c) 2026 Jim Lewis. [MIT License](LICENSE).
Dependencies retain their own licenses; see [third-party notices](THIRD_PARTY_NOTICES.md).
