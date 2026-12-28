# Install and run ORCAS

The tested installation target is **Ubuntu 24.04, x86_64, Python 3.12**.
The installer requires Linux and Python 3.10 or newer; Ubuntu 22.04 has not yet
had the same fresh-install verification. Use a project path without spaces,
such as `~/projects/orcas`.

## Install from source

From a complete ORCAS checkout, install and add the command with:

```bash
./install.py --install-command
```

Omit `--install-command` to use `bin/orcas` directly from the project directory.

Run it as your normal user. The installer uses `sudo` when Ubuntu system
packages are missing, or to enable boot startup when you explicitly request a
worker service and user lingering is not already enabled. A fresh installation needs internet access to download
Python packages and native dependencies. No Docker, virtual-environment
activation, or manual OR-Tools setup is needed.

The first native build takes substantially longer than later runs. Progress
appears in the terminal, and full build output is written to
`build/install.log`. Rerunning the same command reuses a compatible dependency
build and resumes an interrupted source build where possible.

Reviewed HiGHS 1.11 and 1.12 sources receive a narrow correction for contradictory
integer bounds during preprocessing. Installation and ordinary `make` updates
apply it automatically to the matching source and rebuild HiGHS once. A small
native check verifies the corrected behavior before that library is reused.
This keeps preprocessing enabled and does not change solver versions.

Clone the repository and install:

```bash
mkdir -p "$HOME/projects" &&
git clone https://github.com/jim-lewis-dev/orcas.git "$HOME/projects/orcas" &&
cd "$HOME/projects/orcas" &&
./install.py --install-command
```

Git and Python 3 must already be available for this block. The clone destination
must be new or empty. A complete [source archive](#install-from-a-source-archive)
uses the same installer.

## What gets installed

The installer performs five stages:

1. Install missing Ubuntu build tools and Python/Tk prerequisites.
2. Create `.venv` and install plotting dependencies. Remote messaging is added only
   when requested with `--remote`.
3. Reuse a verified native archive or build the current stable OR-Tools source with
   CP-SAT, CBC, HiGHS, GLPK and SCIP enabled.
4. Build ORCAS, Echo and Wayfinder, then run the project tests.
5. Compile and solve the washer example, checking its proven optimum of **200**.

Python imports are checked before the native build. The installer reports
success only after the tests and demonstration pass. Its tests render plots
without a desktop; the remote integration tests require the optional messaging
dependencies and a `nats-server` executable, and otherwise report a skip. See the
[remote integration instructions](remote_execution.md#run-the-integration-checks)
to require those checks. The [CI workflow](../.github/workflows/test.yml) uses
Ubuntu 24.04, installs with `--remote`, and requires the broker tests on each run; cached native dependencies
do not skip the project tests.

| Location | Contents |
|---|---|
| `bin/` | ORCAS, Echo and Wayfinder executables |
| `.venv/` | Project Python packages; remote dependencies and launcher when requested |
| `third_party/or-tools/` | Downloaded OR-Tools source and native build |
| `build/` | ORCAS build files, tests, install log and generated example results |

The installer leaves example source files intact. It does not change shell
profiles or PATH, install global Python packages, or install a NATS broker.
Services are installed and started only when you opt in to worker startup.
System prerequisites installed by apt remain system-managed.
For remote solving, use an existing reachable NATS server and install the optional
remote support described below. A plain local install does not install messaging
packages, create a remote launcher, or ask for a broker address.

Each explicit remote installation refreshes Agent Messenger and NATS
Transport from their default Git branches, even when the package version
has not changed. It checks dependencies, Git origins and required features,
then prints the installed revisions and NATS client version. A remote-only
refresh leaves the native solver and plotting packages alone.

## Commands and remote defaults

To install a user-local command link for local solving:

```bash
./install.py --install-command
```

This links `~/.local/bin/orcas` to the native solver. To include remote support
and both command links in a full installation:

```bash
./install.py --remote --install-command
```

Remote support installs Agent Messenger and its NATS dependencies and creates
`.venv/bin/orcas-remote`. With `--install-command`, both `orcas` and `orcas-remote`
are linked in `~/.local/bin`. All requested destinations are checked before links
are created; unrelated files and links are never replaced. A local-only rerun
leaves already installed remote packages, settings and commands in place.

Keep the project tree in place because the commands use that installation.
The installer reports if `~/.local/bin` is missing from PATH; it does not edit
shell profiles. Without command links, use `bin/orcas` and, after enabling remote
support, `.venv/bin/orcas-remote` from the project directory.

`--install-command` also installs Bash completion for the commands being linked.
It completes options, paths, backends, remote worker names, and job numbers or
names on the selected worker. Live lookups are read-only and bounded; static
completion still works offline. The loaders live under
`${XDG_DATA_HOME:-$HOME/.local/share}/bash-completion/completions` and preserve
unrelated completion files. A normal full installation includes the Ubuntu
`bash-completion` package for automatic loading in new Bash terminals.

For the current shell, or a system without automatic Bash completion loading:

```bash
source completions/orcas.bash
```

This works with the command links and explicit project paths. No shell profile
edits or aliases are added.

A first interactive installation with `--remote` can offer optional remote
defaults and command links. It also offers automatic worker startup, defaulting
to No, including when client settings or command links were requested explicitly.
Local-only installation never asks broker questions. Existing installations,
noninteractive runs and CI do not prompt; use the explicit options below.

Save the client's broker address and default worker once:

```bash
.venv/bin/orcas-remote config --server nats://BROKER_HOST:4222 --worker orcas-worker
```

Replace `BROKER_HOST` with the broker's reachable address. Later commands can
omit both options, or override either one with `--server` or `--worker`.
`orcas-remote config` displays the effective defaults. Explicit options take
precedence over `ORCAS_NATS_SERVER` and `ORCAS_WORKER`, which take precedence
over saved settings. Settings are stored in
`$XDG_CONFIG_HOME/orcas/remote.json`, or `~/.config/orcas/remote.json` when that
variable is unset. NATS authentication continues to use `NATS_TOKEN` or
`NATS_CREDS`; do not put credentials in project files.

For an existing local installation, add or update remote dependencies, configure
the launcher and command links, and save defaults without repeating the native build:

```bash
./install.py --remote-only --install-command \
  --remote-server nats://BROKER_HOST:4222 --remote-worker orcas-worker
```

`--remote-server` and `--remote-worker` require `--remote` or `--remote-only`.
`--remote-only` requires an already installed native ORCAS project; it is an
add-on installation, not a separate lightweight client package.

A worker's registration name is selected separately with
`orcas-remote worker --name NAME`. Saving a default worker on a client does not
start a worker or change another computer's name. Each worker has its own queue;
all clients and workers should use the same ORCAS version. Follow the
[remote guide](remote_execution.md) to start workers, inspect them, and run jobs.

## Optional automatic worker startup

Manual startup remains available. To run a worker now and automatically after
reboot and logout, use a normal login session on a systemd host:

```bash
./install.py --remote-only --worker-service orcas-worker \
  --remote-server nats://BROKER_HOST:4222
```

For a fresh installation, replace `--remote-only` with `--remote`. The service
runs as your normal user and uses absolute paths into this project. Keep that
directory, its virtual environment and its native dependencies in place.
Project paths must not contain spaces, quotes or backslashes.

The service name is `orcas-worker-orcas-worker.service`. Choose a unique worker
registration name for each machine; it is separate from `--remote-worker`, which
selects a client's default target. The service reads the saved broker from
`remote.json` at each startup. `--remote-server` saves that address; without it,
service setup uses the saved address or `nats://127.0.0.1:4222`. Services clear
inherited `ORCAS_NATS_SERVER` and `ORCAS_WORKER` so a forgotten shell override
does not change their boot destination. Manual commands still honor those
environment overrides. The broker URL must not contain credentials, a query or
a fragment. Use a stable LAN IP if hostname resolution is unreliable.

The user unit is saved under `$XDG_CONFIG_HOME/systemd/user`, normally
`~/.config/systemd/user`. Opting in enables user lingering so the user service
manager starts at boot and survives logout. This is a per-user systemd setting
that also applies to that user's other services. If enabling it needs privilege,
the installer uses `sudo loginctl enable-linger` for your account.
With `--no-system-packages`, the installer never invokes sudo: lingering must
already be enabled, or an administrator must enable it before you rerun.
A system without systemd or an available user manager gets a diagnostic; use
manual worker startup there.

Shell authentication does not survive reboot. For an authenticated broker,
create a file outside the project, owned by you with mode `600`, and explicitly
pass its path:

```bash
./install.py --remote-only --worker-service orcas-worker \
  --remote-server nats://BROKER_HOST:4222 \
  --worker-service-env-file "$HOME/.config/orcas/worker.env"
```

This is a systemd `EnvironmentFile`, not a shell script. Its contents can be
`NATS_CREDS=/absolute/path/to/private.creds` or `NATS_TOKEN=your-token`, one
assignment per line. Use absolute paths; `$HOME`, `~` and shell commands are not
expanded. Protect the credentials file too. The installer checks the environment
file's owner and permissions, references its path, and never copies shell secrets
into the unit or `remote.json`. If `NATS_TOKEN` or `NATS_CREDS` is present only in
the installing shell, service setup refuses to guess a boot configuration.

Check the service and its worker connection:

```bash
systemctl --user status orcas-worker-orcas-worker.service
journalctl --user -u orcas-worker-orcas-worker.service -n 30 --no-pager
.venv/bin/orcas-remote workers --server nats://BROKER_HOST:4222
```

The installer requests startup; that does not prove broker connectivity. Look
for the worker's ready message, which includes the broker, and its appearance in
discovery. The worker waits and retries every five seconds if the broker is
unavailable during boot. Once connected, it retains its session and queue while
reconnecting after a network outage. Systemd's `active` means the process is
running, not that it currently has a broker connection.
Boot before login also requires the project and credentials to be accessible;
a home directory unlocked only at login cannot supply those files at boot.

Ordinary installer reruns leave active workers running. Repeating the same
service configuration does not restart it. Saving a new broker with
`orcas-remote config --server ...` takes effect on the next worker startup;
it never moves a live queue. Reconfiguring an active service through the
installer is refused when its settings differ. Retrieve wanted results and stop
the worker explicitly before reconfiguring it. Following a source update, restart
it explicitly when it is safe to discard the old process. Worker queues and
undelivered results are in memory: stopping, restarting, crashing or rebooting
loses them; automatic startup begins with a new queue.

Older generated services embedded the broker address in their startup command.
After saving wanted results, stop that worker and rerun the service installation
above to migrate it. Changing the client setting alone cannot update such a unit.

To stop and disable the service:

```bash
systemctl --user disable --now orcas-worker-orcas-worker.service
```

Keep using manual startup after disabling it, or remove the unit file and run
`systemctl --user daemon-reload` before removing the project. Disable lingering
with `loginctl disable-linger "$USER"` only if you no longer need any user
services to run without login. After enabling startup, reboot and check discovery
from another computer before logging into the worker host.
When moving the project, disable its old service and remove the old unit before
creating the service from the new location. A unit owned by another installation
is never replaced automatically, even when stopped.

## Check the result

A successful installation prints:

```text
ORCAS is ready. All checks passed; washer optimal utility: 200.
```

The solved demonstration is `build/demo/washer.json`. On a desktop, view it with:

```bash
.venv/bin/python sonar.py build/demo/washer.json
```

Compile and solve a different model:

```bash
bin/echo problems/camera_mission/problem_statement.echo -o build/demo/camera.json
bin/orcas build/demo/camera.json --uniqueness
.venv/bin/python sonar.py build/demo/camera.json
```

ORCAS writes its checked solution into the input JSON. Keep authored models in
`problems/` or your own source directory and generated results under `build/`.
Compiling Echo first keeps the original text unchanged.

Preview or run an experiment study:

```bash
.venv/bin/python wave.py problems/camera_mission/problem_statement.echo \
  problems/camera_mission/battery_study.json --preview
.venv/bin/python wave.py problems/camera_mission/problem_statement.echo \
  problems/camera_mission/battery_study.json -o build/demo/study.json
```

On a server without a graphical session, solving, WAVE and tests work normally;
Sonar's interactive window requires a desktop. Native executables locate their
libraries relative to themselves, so keep the project tree together.

## Rebuild and update

After ordinary source changes, rebuild and test:

```bash
make -j2 test PYTHON=.venv/bin/python
```

Pull published updates in a clean checkout with `git pull --ff-only`.
After updates that change dependencies or installation requirements, rerun
`./install.py`, including `--remote` if remote support is enabled. It checks the
selected dependencies and reuses compatible native dependencies. Keep a Git
checkout in place when updating it. See the worker instructions above before
restarting a service after updates.

An existing full native source build can apply the HiGHS correction in place.
An older archive containing only headers and uncorrected libraries cannot:
use a fresh source installation or a corrected native archive. A corrected
archive must retain `build/orcas-native-fixes.json` alongside its matching
libraries inside `third_party/or-tools`. Unknown dependency edits and CMake
caches from another location are preserved, with an error explaining why repair
could not proceed.

Echo and Wayfinder can be built independently of OR-Tools:

```bash
make bin/echo bin/wayfinder
```

## Install from a source archive

Copy a complete `ORCAS-source.tar.gz` to `~/Downloads` on the destination
computer. Use a new or empty destination. If `~/projects/orcas` does not already
exist, run:

```bash
mkdir -p "$HOME/projects" &&
test ! -e "$HOME/projects/orcas" &&
tar -xzf "$HOME/Downloads/ORCAS-source.tar.gz" -C "$HOME/projects" &&
cd "$HOME/projects/orcas" &&
./install.py --install-command
```

The archive contains an `orcas/` directory and preserves executable permissions.
Extract the whole archive: `install.py` builds the ORCAS files beside it and
downloads dependencies, not missing ORCAS source files. If the destination
already exists, preserve it and choose a new parent directory for extraction.
Install source archives fresh rather than overlaying an earlier installation.
Keep authored models and wanted results, then copy those into the new tree.
Recreate optional command links or a stopped worker service explicitly if the
project location changes; the installer preserves destinations owned by another
installation. Do not delete an existing tree until its wanted files are safe.

A source-archive installation has no Git history. To move to a clone later,
keep authored models and wanted results, clone into a new directory, and copy
those files across. The same installer works in either installation.

## Installation choices and recovery

The installer selects compile parallelism from usable CPUs and available RAM.
It budgets 3 GiB per job with 1 GiB of headroom, respects CPU affinity and Linux
cgroup v2 limits, and always allows at least one job. Without memory information,
it uses at most two jobs. This estimate is printed at startup and is not a
measurement of peak compiler memory use.

| Option | Use |
|---|---|
| `./install.py --jobs 4` | Choose compile parallelism explicitly |
| `./install.py --verbose` | Also display complete native build output in the terminal |
| `./install.py --no-system-packages` | Skip apt/sudo when prerequisites are already provided |
| `./install.py --install-command` | Install the user-local `orcas` command link |
| `./install.py --remote --install-command` | Include remote support and both command links |
| `./install.py --remote --remote-server URL --remote-worker NAME` | Include remote support and save client defaults |
| `./install.py --remote-only` | Add or update remote support in an installed project without a native rebuild |
| `./install.py --remote-only --worker-service NAME` | Start a named per-user worker now and at boot/logout |
| `--worker-service-env-file PATH` | Reference a protected boot authentication file with `--worker-service` |

Compile parallelism does not change solver thread settings. The Ubuntu package
list is `build-essential git cmake pkg-config patch bash-completion python3-venv python3-tk
ca-certificates`. Other Linux distributions need equivalent tools; their package
managers are not automated.

| Symptom | Action |
|---|---|
| Incomplete ORCAS source tree | Restore the checkout, or extract the complete source archive into a new or empty directory. |
| Archive cannot be opened | Check its downloaded path and filename. |
| `./install.py: Permission denied` | Run `chmod u+x install.py` in the complete source directory. |
| Build or test failure | Read the error and `build/install.log`, fix the cause, then rerun `./install.py`. |
| Interrupted download or build | Rerun `./install.py`; compatible completed work is reused. |
| Incomplete or incompatible dependency tree | Follow the named-directory diagnostic; the installer preserves existing files. |
| Incomplete `.venv` | Repair that environment or remove it explicitly before rerunning. |
| CMake cache belongs to another location | Remove only `third_party/or-tools/build` before rebuilding native dependencies at the new location. |

A full source rebuild uses a new checkout or removes generated `bin/`, `build/`,
`.venv/` and `third_party/or-tools/` directories before running the installer.
Preserve wanted results from `build/` first. Existing Ubuntu packages and
user download caches mean this is not equivalent to testing a fresh operating
system.

## Removing the installation

To discard ORCAS build files, use `make clean`. This removes `bin/` and `build/`,
including results stored there. The Python environment and downloaded OR-Tools
tree can be removed separately to reclaim their space.

If you enabled a worker service, retrieve wanted results and disable it before
removing files, using the commands above. To remove ORCAS completely, preserve wanted models/results and remove its
project directory. If you installed the optional command links, remove those
links from `~/.local/bin` as well. Saved remote defaults can be removed from
`$XDG_CONFIG_HOME/orcas/remote.json` or `~/.config/orcas/remote.json`. ORCAS does
not change shell profiles. Apt prerequisites remain
available to other software, and Ubuntu manages its own package caches. Python
and Matplotlib may also create normal user cache files.

## Dependency identity

Fresh native builds resolve the latest official stable Google release and verify
its tag against the checked-out commit. The installer prints the revision.
An existing checkout at another revision is preserved. For a new native build
use a separate clean project checkout. A complete verified native archive can
still be used offline. A change in the upstream HiGHS correction site stops
the build until the solver regression has been reviewed.

The native configuration builds shared C++ libraries and their dependencies.
OR-Tools 9.14 requires its Gurobi loader and MathOpt components for the complete
MPSolver link; these build interface code without installing the commercial
Gurobi solver. ORCAS exposes CP-SAT, CBC, HiGHS, GLPK and SCIP and does not need
the OR-Tools Python wheel.

The GLPK adapter links directly to the GLPK library built with OR-Tools, so it
can set the integer-objective comparison tolerance. Reused native builds must
include `build/_deps/glpk-src/src/glpk.h` and `build/lib/libGLPK.so`.

The installer upgrades Matplotlib on full installs. Agent Messenger selects
NATS Transport, which declares the minimum supported `nats-py` version.
Pip resolves the current compatible packages for the host interpreter.
Dependency source trees retain their own license notices. See the
[third-party notices](../THIRD_PARTY_NOTICES.md) for the project's dependency
license inventory.

- [OR-Tools releases](https://github.com/google/or-tools/releases)
- [C++ source build instructions](https://developers.google.com/optimization/install/cpp/source_linux)
- [Pinned CMake options](https://github.com/google/or-tools/blob/0d60e8afe450ec817f510aae965ab8898310cb41/CMakeLists.txt)
