# Install and run ORCAS

The tested installation target is **Ubuntu 24.04, x86_64, Python 3.12**.
The installer requires Linux and Python 3.10 or newer; Ubuntu 22.04 has not yet
had the same fresh-install verification. Use a project path without spaces,
such as `~/projects/orcas`.

## Install from source

From a complete ORCAS checkout, run:

```bash
./install.py
```

Run it as your normal user. The installer uses `sudo` only when Ubuntu system
packages are missing. A fresh installation needs internet access to download
Python packages and native dependencies. No Docker, virtual-environment
activation, or manual OR-Tools setup is needed.

The first native build takes substantially longer than later runs. Progress
appears in the terminal, and full build output is written to
`build/install.log`. Rerunning the same command reuses a compatible dependency
build and resumes an interrupted source build where possible.

When the GitHub repository is published, obtain the checkout with:

```bash
mkdir -p "$HOME/projects" &&
git clone https://github.com/jim-lewis-dev/orcas.git "$HOME/projects/orcas" &&
cd "$HOME/projects/orcas" &&
./install.py
```

Git and Python 3 must already be available for this block. The clone destination
must be new or empty. A complete [source archive](#install-from-a-source-archive)
uses the same installer.

## What gets installed

The installer performs five stages:

1. Install missing Ubuntu build tools and Python/Tk prerequisites.
2. Create `.venv` and install plotting dependencies. Remote messaging is added only
   when requested with `--remote`.
3. Reuse a compatible OR-Tools 9.14 build, or build its pinned source with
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
profiles or PATH, install global Python packages, start services, or install a
NATS broker. System prerequisites installed by apt remain system-managed.
For remote solving, use an existing reachable NATS server and install the optional
remote support described below. A plain local install does not install messaging
packages, create a remote launcher, or ask for a broker address.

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

A first interactive installation with `--remote` can offer optional remote
defaults and command links. Local-only installation never asks broker questions.
Existing installations, noninteractive runs, CI and explicit setup options do
not prompt.

Save the client's broker address and default worker once:

```bash
.venv/bin/orcas-remote config --server nats://BROKER_HOST:4222 --worker orcas-dibbles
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
  --remote-server nats://BROKER_HOST:4222 --remote-worker orcas-dibbles
```

`--remote-server` and `--remote-worker` require `--remote` or `--remote-only`.
`--remote-only` requires an already installed native ORCAS project; it is an
add-on installation, not a separate lightweight client package.

A worker's registration name is selected separately with
`orcas-remote worker --name NAME`. Saving a default worker on a client does not
start a worker or change another computer's name. Each worker has its own queue;
all clients and workers should use the same ORCAS version. Follow the
[remote guide](remote_execution.md) to start workers, inspect them, and run jobs.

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
bin/echo problems/wave/model.echo -o build/demo/wave.json
bin/orcas build/demo/wave.json --time-limit 15
.venv/bin/python sonar.py build/demo/wave.json
```

ORCAS writes its checked solution into the input JSON. Keep authored models in
`problems/` or your own source directory and generated results under `build/`.
Compiling Echo first keeps the original text unchanged.

Preview or run an experiment study:

```bash
.venv/bin/python wave.py problems/wave/model.echo problems/wave/study.json --preview
.venv/bin/python wave.py problems/wave/model.echo problems/wave/study.json -o build/demo/study.json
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
selected dependencies and reuses compatible native dependencies. Do not delete the project to update it.

Echo and Wayfinder can be built independently of OR-Tools:

```bash
make bin/echo bin/wayfinder
```

## Install from a source archive

Copy a complete `ORCAS-source.tar.gz` to `~/Downloads` on the destination
computer, then run:

```bash
mkdir -p "$HOME/projects" &&
tar -xzf "$HOME/Downloads/ORCAS-source.tar.gz" -C "$HOME/projects" &&
cd "$HOME/projects/orcas" &&
./install.py
```

The archive contains an `orcas/` directory and preserves executable permissions.
Extract the whole archive: `install.py` builds the ORCAS files beside it and
downloads dependencies, not missing ORCAS source files. Extracting over an
existing installation replaces matching source files but does not remove
files retired from an older release. Preserve local edits first and follow any
release-specific removal instructions when updating an archive installation.

A source-archive installation has no Git history. To move to a clone later,
keep authored models and wanted results, clone into a new directory, and copy
those files across. The same installer works in either installation.

## Maintainer updates and source exports

The maintainer's local `update.py` and `export.py` helpers support the existing
ZIP workflow. They and their two tests are excluded from the public repository;
they are not required to build or run ORCAS from a Git checkout.

| File | Purpose |
|---|---|
| `ORCAS-source.tar.gz` | Complete source for installation on another computer |
| `ORCAS.zip` | Changed files for an existing Git checkout; not a complete installation |
| `ORCAS-snapshot.zip` | Source and Git/environment context for review |

To apply an update saved as `~/Downloads/ORCAS.zip`, run from the main checkout:

```bash
python3 update.py
```

The updater applies the package, runs `make -j2 test` using `.venv/bin/python`
when available, commits changed versioned project files, and removes the ZIP
after the checks and any required commit succeed. The four known maintenance
files can be updated while ignored and untracked without being added to Git;
an update affecting only those local files needs no commit. Already tracked
helpers stay tracked until the explicit publication preparation step. The
updater refuses existing tracked changes and other conflicting untracked
destinations; unrelated untracked files are preserved.
If checks fail, the applied changes and ZIP remain, and no update commit is
made. Inspect `git status` and finish or undo those changes before retrying.
See `python3 update.py --help` for an explicit archive path or destination.

Create the installation archive from the main checkout:

```bash
python3 export.py --source
```

This writes `ORCAS-source.tar.gz` in the project directory. It exports current
contents of tracked source files, including local edits and newly staged files.
Add intended new source files and stage deletions before exporting. The four
known local maintenance files (`update.py`, `export.py`, `tests/test_update.py`
and `tests/test_export.py`) are also included when present, even if untracked.
Other untracked files are omitted. The exporter itself does not stage or commit.
It preserves executable permissions and excludes Git history, generated results,
builds, environments, other archives and the downloaded OR-Tools tree. A missing
tracked file, included symlink, submodule or unresolved conflict stops the
export; an unsuccessful export preserves any previous archive.

To prepare an independent review snapshot, run:

```bash
python3 export.py
```

The snapshot includes uncommitted project work and `project-state.json` with
Git/environment context, while excluding generated builds and dependencies.
Both export types exclude `.creds`, `.env`, and `.env.*` credential files;
`.env.example` remains included. Snapshot Git diffs also omit credential
contents, including when those files are tracked.
For custom output paths, use `python3 export.py --help`.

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

Compile parallelism does not change solver thread settings. The Ubuntu package
list is `build-essential git cmake pkg-config patch python3-venv python3-tk
ca-certificates`. Other Linux distributions need equivalent tools; their package
managers are not automated.

| Symptom | Action |
|---|---|
| Incomplete ORCAS source tree | Restore missing files from the checkout or extract the complete source archive. |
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

To remove ORCAS completely, preserve wanted models/results and remove its
project directory. If you installed the optional command links, remove those
links from `~/.local/bin` as well. Saved remote defaults can be removed from
`$XDG_CONFIG_HOME/orcas/remote.json` or `~/.config/orcas/remote.json`. ORCAS does
not install a service or change shell profiles. Apt prerequisites remain
available to other software, and Ubuntu manages its own package caches. Python
and Matplotlib may also create normal user cache files.

## Dependency identity

New native builds use Google's official `v9.14` tag, verified against commit
`0d60e8afe450ec817f510aae965ab8898310cb41`. Full Git history lets OR-Tools compute
its build number, **9.14.6206**. A compatible existing 9.14 build is reused when
its required backend settings, headers and libraries are present, then checked
by the project tests. Reuse does not claim byte-for-byte identity with the
pinned source build.

The native configuration builds shared C++ libraries and their dependencies.
OR-Tools 9.14 requires its Gurobi loader and MathOpt components for the complete
MPSolver link; these build interface code without installing the commercial
Gurobi solver. ORCAS exposes CP-SAT, CBC, HiGHS, GLPK and SCIP and does not need
the OR-Tools Python wheel.

The GLPK adapter links directly to the GLPK library built with OR-Tools, so it
can set the integer-objective comparison tolerance. Reused native builds must
include `build/_deps/glpk-src/src/glpk.h` and `build/lib/libGLPK.so`.

`requirements.txt` pins Matplotlib. `requirements-remote.txt` pins Agent
Messenger to a reviewed Git commit, whose dependency in turn pins NATS
Transport. Pip resolves transitive Python packages for the host interpreter.
Dependency source trees retain their own license notices. See the
[third-party notices](../THIRD_PARTY_NOTICES.md) for the project's dependency
license inventory.

- [OR-Tools v9.14 release](https://github.com/google/or-tools/releases/tag/v9.14)
- [C++ source build instructions](https://developers.google.com/optimization/install/cpp/source_linux)
- [Pinned CMake options](https://github.com/google/or-tools/blob/0d60e8afe450ec817f510aae965ab8898310cb41/CMakeLists.txt)
