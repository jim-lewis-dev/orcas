# Install and run ORCAS

The primary installation target is Ubuntu 24.04 on Intel/AMD 64-bit computers,
with Python 3.12. Ubuntu 22.04 with Python 3.10 is also an intended target, but
needs a separate fresh-computer verification. Keep the project in a path
without spaces, such as `~/projects/orcas`.

## Create the source archive

Run this in your existing Git checkout:

```bash
cd "$HOME/projects/orcas" &&
python3 export.py --source
```

The result is `ORCAS-source.tar.gz` in the checkout. It contains the current
working contents of Git-tracked source files, including local edits and newly
staged files. It omits unrelated untracked files. If you authored a new source
file, add that specific file to Git before exporting it. The exporter itself
never stages or commits files.

Stage intended deletions before exporting. A tracked file missing from the
working tree stops the export; so does an included symlink or Git submodule.
An unsuccessful export leaves the previous archive intact.

The archive has one top-level `orcas/` directory and preserves executable
permissions. It excludes Git history, snapshot metadata, build outputs, Python
environments, archives, and the downloaded OR-Tools tree. Use
`python3 export.py --source -o PATH.tar.gz` for a different output location.
Export from the main Git checkout; an extracted source archive alone is not a
Git repository.

## Install on another computer

Copy the **complete `ORCAS-source.tar.gz`** into `~/Downloads` on the other
computer. With Python 3 available (standard on Ubuntu), paste this entire block
into a terminal there. You can start in any directory; `~/projects/orcas` does
not need to exist:

```bash
mkdir -p "$HOME/projects" &&
tar -xzf "$HOME/Downloads/ORCAS-source.tar.gz" -C "$HOME/projects" &&
cd "$HOME/projects/orcas" &&
./install.py
```

The first line creates the parent directory. The archive itself contains
`orcas/`, so the second line creates `~/projects/orcas` and extracts **all of the
source files** into it. The last two lines enter the new directory and run the
executable installer. Each `&&` stops the sequence if the preceding command
fails. Run it as your normal user; the installer uses sudo only for missing
system packages.

**Do not extract only `install.py`, tests, or documentation.** The installer
builds the complete ORCAS source tree; it does not download the missing ORCAS
source files. It downloads the external dependencies needed to build them.

This same block repairs a newly created directory that contains only a few
partially extracted installer files. It does not require deleting that directory.
For an existing checkout with local source edits, use the update procedure in
the README instead of extracting over it.

## Install from Git after publication

Once the repository is published, use its actual clone URL in place of
`REPOSITORY_URL` below. The URL has not been set in these instructions yet.
This replaces source export, transfer and extraction:

```bash
mkdir -p "$HOME/projects" &&
git clone REPOSITORY_URL "$HOME/projects/orcas" &&
cd "$HOME/projects/orcas" &&
./install.py
```

Git must be installed before running `git clone`. The destination directory must
be new or empty. Keep an existing source-archive installation until any authored
models and results have been copied to the new checkout. A clone includes Git
history and supports the existing update procedure; a source archive does not.
Both installation methods use the same installer and need internet access for
dependencies on a fresh computer.

## What the installer does

This one command:

1. Installs missing Ubuntu build tools and Python/Tk prerequisites through apt.
   It may ask for your sudo password.
2. Creates `.venv` and installs the pinned Matplotlib version for Sonar.
3. Reuses a complete compatible OR-Tools 9.14 build, or downloads and builds
   the pinned OR-Tools source with CP-SAT, CBC, HiGHS, GLPK and SCIP enabled.
4. Builds ORCAS, Echo and Wayfinder and runs the complete project test suite.
5. Compiles the washer Echo example to `build/demo/washer.json`, solves it, and
   checks its proven optimal utility is **200**.

The installer reports five stages with their elapsed times and prints success
only after these checks pass. It checks that Python can import both Matplotlib
and Tk. Example source files are unchanged. The demo is regenerated after tests
pass on each run.

Native dependency downloads, configuration and compilation show periodic
progress instead of every compiler warning. Errors are displayed, and a failed
command also prints its last output and the log location. Complete native and
ORCAS build/test output is saved to `build/install.log`, which is replaced on
each installer run. ORCAS build/test output remains visible in the terminal.
For the full native output in the terminal as well:

```bash
./install.py --verbose
```

The first native build downloads several dependencies and can take a substantial
amount of time. Later runs reuse them. All project binaries, native dependencies
and Python packages stay inside the project. There are no PATH, shell profile,
global pip, or system-wide OR-Tools installation changes. Apt prerequisites are
ordinary system packages.

The source archive preserves executable permissions, so `./install.py` runs
directly. A fresh installation needs no native-dependency archive from another
computer.

## Which file do I need?

| File | Purpose |
|---|---|
| `ORCAS-source.tar.gz` | Created by `python3 export.py --source` for a new installation. Extract the entire archive using the block above. |
| `ORCAS.zip` | Changed files for an existing Git checkout, applied by `update.py`. It is not a complete installation. |
| `ORCAS-snapshot.zip` | Created by `python3 export.py` for review, including source and Git/environment context. It is not the installer update package. |

The source archive does not include Git history. `update.py` requires an existing
Git repository; extracting a source archive does not create one.

## Use the installation

View the solved demonstration on a desktop:

```bash
.venv/bin/python sonar.py build/demo/washer.json
```

Compile and solve an Echo model:

```bash
bin/echo problems/wave/model.echo -o build/demo/wave.json
bin/orcas build/demo/wave.json --time-limit 15
.venv/bin/python sonar.py build/demo/wave.json
```

Preview or run a WAVE study:

```bash
.venv/bin/python wave.py problems/wave/model.echo problems/wave/study.json --preview
.venv/bin/python wave.py problems/wave/model.echo problems/wave/study.json -o build/demo/study.json
```

No virtual-environment activation is required. On a server without a desktop,
solving, WAVE and tests still work; Sonar's interactive window needs a graphical
session. The installer runs rendering tests with Matplotlib's headless backend.

The native executables find their libraries relative to themselves, so their
absolute paths work from another directory. Keep the project tree together.
Moving an already-built source tree may require rebuilding its CMake build
directory before further native dependency compilation.

## Installation choices and recovery

If an installation stopped during a download, build, or test, fix the reported
cause and rerun:

```bash
cd "$HOME/projects/orcas" &&
./install.py
```

Completed work is reused where possible. Do not delete the project to retry.

| Message or symptom | What to do |
|---|---|
| `cd: .../orcas: No such file or directory` | Run the complete new-computer block above. It extracts the archive before changing into the directory. |
| Installer reports an incomplete ORCAS source tree | Run that same block to extract the whole source archive. Extracting four selected files is insufficient. |
| `tar` cannot open the archive | Check that the download completed and its filename is exactly `~/Downloads/ORCAS-source.tar.gz`. If the browser renamed it, use that actual filename in the command. |
| `./install.py: Permission denied` | From the complete source directory, run `chmod u+x install.py`, then `./install.py`. |
| A build or test fails | Read the reported error and `build/install.log`, fix the cause, then rerun `./install.py`. |

The default selects parallel compile jobs from usable CPUs and available memory.
It budgets 3 GiB per job and leaves 1 GiB of available memory as headroom, with a
minimum of one job. CPU affinity and enclosing Linux cgroup v2 limits are taken
into account. If memory information is unavailable, it uses at most two jobs.
The selected count and detected resources are printed at startup. This is a
resource estimate, not a guarantee of peak compiler memory use.

To choose the count explicitly:

```bash
./install.py --jobs 4
```

`--jobs` overrides automatic selection. Build concurrency affects installation
speed; it does not change solver thread settings for your models.

If prerequisites are already provided, skip all apt/sudo activity:

```bash
./install.py --no-system-packages
```

The package list is `build-essential git cmake pkg-config patch python3-venv
python3-tk ca-certificates`. Other Linux distributions need equivalent tools;
their automatic package installation is not supported.

If an existing dependency directory is incomplete, belongs to another source
revision, or has tracked source edits, the installer stops instead of replacing it. Its diagnostic
identifies the directory needing attention. An incomplete Python environment is
also left intact for explicit repair.

To repeat the full ORCAS source-install test, remove its generated `bin/`,
`build/`, `.venv/`, and `third_party/or-tools/` directories, then rerun
`./install.py`. Keep wanted results from `build/` first. This retains the project
source and Git history. Ubuntu packages and user download caches remain on the
computer, so this repeats the native compilation but does not reproduce a fresh
operating system.

For ordinary source updates after installation:

```bash
make -j2 test PYTHON=.venv/bin/python
```

## Removing the installation

A separate uninstaller is unnecessary: the installer puts ORCAS executables,
native dependency sources/libraries, and its Python environment inside the
project directory. It does not install a service or add shell/PATH settings.

To discard generated build files while keeping source and models, use
`make clean`. This also removes results stored under `build/`, including the
installation demo; keep any results you want before cleaning. The downloaded
native dependency tree (`third_party/or-tools/`) and Python environment
(`.venv/`) can be removed separately when you want to reclaim their space.

To remove ORCAS completely, keep any authored models or results you want and
delete its project directory. Ubuntu packages installed through apt remain
system-managed prerequisites; they may be used by other software and are not
automatically removed with ORCAS. Package-manager download caches are also
managed by Ubuntu. Python/Matplotlib may create their normal user cache files.

## Dependency identity and verification

New source builds use Google's official `v9.14` tag, checked against commit
`0d60e8afe450ec817f510aae965ab8898310cb41`. The complete Git history lets OR-Tools
compute its own build number, **9.14.6206**. Source and generated files live at
`third_party/or-tools` and `third_party/or-tools/build` respectively.

The previously supplied native archive identifies itself as **9.14.6213**; its
source commit was not included. A complete existing 9.14 build with the required
backend settings and headers is reused and checked by the project tests. This
does not assert that it is byte-identical to a new build from the pinned tag.

The CMake configuration builds dependencies and shared C++ libraries, explicitly
enables all five adapters, and disables OR-Tools language wrappers, examples,
samples and unrelated executables. OR-Tools 9.14 requires its Gurobi loader and
MathOpt components for a complete MPSolver link, so those upstream defaults stay
enabled. This builds OR-Tools interface code; it does not install the commercial
Gurobi solver or require a Gurobi license. ORCAS exposes the five backends listed
above and does not need the OR-Tools Python wheel.
Matplotlib is pinned in `requirements.txt`; its transitive dependencies are
resolved by pip for the host Python version.

Fresh installation has completed on Ubuntu 24.04 x86_64, including automatic
apt setup, Python environment creation, downloading and compiling OR-Tools,
the full project tests, and the demonstration's proven optimum of 200.
Additional source-build verification used Ubuntu 24.04.3, GCC 13.3, CMake 3.28.3
and Python 3.12.14. End-to-end checks passed for all five solver backends, Echo,
hints, locks, uniqueness, Wayfinder, a 16-case WAVE study, and all three Sonar
plots rendered without a display. Executables were exercised from another
working directory, and rerunning the installer reused the native build.
Opening an interactive Sonar window still needs confirmation on a desktop.

Upstream references:

- [OR-Tools v9.14 release](https://github.com/google/or-tools/releases/tag/v9.14)
- [C++ source build instructions](https://developers.google.com/optimization/install/cpp/source_linux)
- [Pinned CMake options](https://github.com/google/or-tools/blob/0d60e8afe450ec817f510aae965ab8898310cb41/CMakeLists.txt)

Dependency source trees retain their own license files. This installer builds
them locally; this update does not redistribute their compiled libraries.
