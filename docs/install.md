# Install and run ORCAS

The installer targets Ubuntu 22.04 and 24.04 with Python 3.10 or newer. Keep the
project in a path without spaces, such as `~/projects/orcas`.

From the complete source directory:

```bash
python3 install.py
```

This one command:

1. Installs missing Ubuntu build tools and Python/Tk prerequisites through apt.
   It may ask for your sudo password.
2. Creates `.venv` and installs the pinned Matplotlib version for Sonar.
3. Reuses a complete compatible OR-Tools 9.14 build, or downloads and builds
   the pinned OR-Tools source with CP-SAT, CBC, HiGHS, GLPK and SCIP enabled.
4. Builds ORCAS, Echo and Wayfinder and runs the complete project test suite.
5. Solves a fresh copy of the washer example at `build/demo/washer.json` and
   checks its proven optimal utility is **200**.

The installer prints success only after these checks pass. Example source files
are unchanged. The demo copy is regenerated on each successful run.

The first native build downloads several dependencies and can take a substantial
amount of time. Later runs reuse them. All project binaries, native dependencies
and Python packages stay inside the project. There are no PATH, shell profile,
global pip, or system-wide OR-Tools installation changes. Apt prerequisites are
ordinary system packages.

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

The default uses at most two parallel compile jobs, reduced to one when available
memory is low. A larger computer can opt into more:

```bash
python3 install.py --jobs 4
```

If prerequisites are already provided, skip all apt/sudo activity:

```bash
python3 install.py --no-system-packages
```

The package list is `build-essential git cmake pkg-config patch python3-venv
python3-tk ca-certificates`. Other Linux distributions need equivalent tools;
their automatic package installation is not supported.

For a download or build interruption, fix the reported cause and rerun the same
command. Completed downloads and build work are normally reused. If an existing
dependency directory is incomplete, belongs to another source revision, or has
tracked source edits, the installer stops instead of replacing it. Its diagnostic
identifies the directory needing attention. An incomplete Python environment is
also left intact for explicit repair.

For ordinary source updates after installation:

```bash
make -j2 test PYTHON=.venv/bin/python
```

## Dependency identity and verification

New source builds use Google's official `v9.14` tag, checked against commit
`0d60e8afe450ec817f510aae965ab8898310cb41`. The complete Git history lets OR-Tools
compute its own build number. Source and generated files live at
`third_party/or-tools` and `third_party/or-tools/build` respectively.

The previously supplied native archive identifies itself as **9.14.6213**; its
source commit was not included. A complete existing 9.14 build with the required
backend settings and headers is reused and checked by the project tests. This
does not assert that it is byte-identical to a new build from the pinned tag.

The CMake configuration builds dependencies and shared C++ libraries, explicitly
enables all five adapters, and disables OR-Tools language wrappers, examples,
samples and unrelated executables. ORCAS does not need the OR-Tools Python wheel.
Matplotlib is pinned in `requirements.txt`; its transitive dependencies are
resolved by pip for the host Python version.

The supplied native-build path and installer failure/recovery behavior are
tested. A complete cold native source build on a fresh computer remains to be
verified; the installer runs the same tests before declaring that installation
successful. This is an automated source installation, not a prebuilt binary
distribution.

Upstream references:

- [OR-Tools v9.14 release](https://github.com/google/or-tools/releases/tag/v9.14)
- [C++ source build instructions](https://developers.google.com/optimization/install/cpp/source_linux)
- [Pinned CMake options](https://github.com/google/or-tools/blob/0d60e8afe450ec817f510aae965ab8898310cb41/CMakeLists.txt)

Dependency source trees retain their own license files. This installer builds
them locally; this update does not redistribute their compiled libraries.
