#!/usr/bin/env python3
"""Install ORCAS locally, run its checks, and solve the washer example."""

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parent
ORTOOLS_URL = "https://github.com/google/or-tools.git"
ORTOOLS_TAG = "v9.14"
ORTOOLS_COMMIT = "0d60e8afe450ec817f510aae965ab8898310cb41"
NATIVE_FLAGS = (
    "BUILD_DEPS", "BUILD_SHARED_LIBS", "BUILD_CXX",
    "USE_COINOR", "USE_GLPK", "USE_HIGHS", "USE_SCIP",
)
APT_PACKAGES = (
    "build-essential", "git", "cmake", "pkg-config", "patch",
    "python3-venv", "python3-tk", "ca-certificates",
)


class InstallError(Exception):
    pass


def run(command, *, cwd=ROOT, env=None, capture=False):
    command = [str(part) for part in command]
    print("+ " + shlex.join(command), flush=True)
    return subprocess.run(command, cwd=cwd, env=env, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout


def default_jobs():
    """Keep source builds modest; allow an explicit override on larger hosts."""
    jobs = min(2, os.cpu_count() or 1)
    try:
        memory = Path("/proc/meminfo").read_text()
        available_kib = int(re.search(r"MemAvailable:\s+(\d+)", memory)[1])
        jobs = min(jobs, max(1, available_kib // (3 * 1024 * 1024)))
    except (OSError, TypeError, ValueError):
        pass
    return jobs


def check_platform(root=ROOT):
    if sys.platform != "linux" or sys.version_info < (3, 10):
        raise InstallError("This installer needs Linux and Python 3.10 or newer.")
    if any(character.isspace() for character in str(root)):
        raise InstallError("Use a project path without spaces; the native build requires it.")
    if not (root / "source/main.cpp").is_file():
        raise InstallError("Run the install.py supplied with the complete ORCAS source tree.")


def missing_packages():
    if not shutil.which("dpkg-query"):
        raise InstallError("Automatic prerequisite installation supports Ubuntu/Debian. "
                           "Provision the tools yourself and use --no-system-packages.")
    missing = []
    for package in APT_PACKAGES:
        result = subprocess.run(["dpkg-query", "-W", "-f=${Status}", package],
                                capture_output=True, text=True)
        if result.returncode or result.stdout.strip() != "install ok installed":
            missing.append(package)
    return missing


def ensure_prerequisites(no_system_packages):
    if not no_system_packages:
        missing = missing_packages()
        if missing:
            if not shutil.which("apt-get"):
                raise InstallError("apt-get is unavailable; use --no-system-packages after provisioning.")
            prefix = [] if os.geteuid() == 0 else ["sudo"]
            if prefix and not shutil.which("sudo"):
                raise InstallError("Missing packages: " + ", ".join(missing) +
                                   ". Install them as administrator, then rerun.")
            print("Installing missing system prerequisites: " + ", ".join(missing), flush=True)
            run(prefix + ["apt-get", "update"])
            run(prefix + ["apt-get", "install", "-y", *missing])
    missing = [name for name in ("g++", "make", "git") if not shutil.which(name)]
    if missing:
        raise InstallError("Missing commands: " + ", ".join(missing) + ". See docs/install.md.")


def ensure_python(root=ROOT):
    venv = root / ".venv"
    python = venv / "bin/python"
    if venv.exists() and not (venv / "pyvenv.cfg").is_file():
        raise InstallError(f"{venv} already exists but is not a Python virtual environment; leaving it unchanged.")
    if not venv.exists():
        run([sys.executable, "-m", "venv", venv], cwd=root)
    if not python.is_file():
        raise InstallError(f"{venv} is incomplete. Repair or remove that environment, then rerun.")
    run([python, "-m", "pip", "install", "--disable-pip-version-check",
         "-r", root / "requirements.txt"], cwd=root)
    env = os.environ.copy()
    env["PATH"] = str(venv / "bin") + os.pathsep + env.get("PATH", "")
    # The test suite renders figures without requiring a desktop session.
    env["MPLBACKEND"] = "Agg"
    return python, env


def read_cache(path):
    if not path.is_file():
        return {}
    values = {}
    for line in path.read_text().splitlines():
        match = re.match(r"([^#/:][^:=]*):[^=]+=(.*)$", line)
        if match:
            values[match[1]] = match[2]
    return values


def native_ready(source):
    cache = read_cache(source / "build/CMakeCache.txt")
    if not cache.get("CMAKE_PROJECT_VERSION", "").startswith("9.14."):
        return False
    if any(cache.get(flag) != "ON" for flag in NATIVE_FLAGS):
        return False
    required = (
        "ortools/sat/cp_model.h", "build/ortools/sat/cp_model.pb.h",
        "build/_deps/protobuf-src/src/google/protobuf/message.h",
        "build/_deps/absl-src/absl/base/config.h", "build/lib/libortools.so",
    )
    return all((source / name).is_file() for name in required)


def configure_command(source):
    return [
        "cmake", "-S", source, "-B", source / "build",
        "-DCMAKE_BUILD_TYPE=Release",
        "-DCMAKE_BUILD_RPATH_USE_ORIGIN=ON",
        *[f"-D{flag}=ON" for flag in NATIVE_FLAGS],
        "-DBUILD_PYTHON=OFF", "-DBUILD_JAVA=OFF", "-DBUILD_DOTNET=OFF",
        "-DBUILD_SAMPLES=OFF", "-DBUILD_EXAMPLES=OFF", "-DBUILD_TESTING=OFF",
        "-DBUILD_FLATZINC=OFF", "-DBUILD_MATH_OPT=OFF",
        "-DUSE_GUROBI=OFF", "-DUSE_XPRESS=OFF", "-DUSE_CPLEX=OFF",
    ]


def ensure_native(jobs, env, root=ROOT):
    source = root / "third_party/or-tools"
    if native_ready(source):
        version = read_cache(source / "build/CMakeCache.txt")["CMAKE_PROJECT_VERSION"]
        print(f"Reusing OR-Tools {version}; all five adapters will be tested.", flush=True)
        return
    if not shutil.which("cmake", path=env["PATH"]):
        raise InstallError("A fresh native build needs cmake. Install the system prerequisites and rerun.")
    if not source.exists():
        source.parent.mkdir(parents=True, exist_ok=True)
        # Full history preserves OR-Tools' own patch-number calculation from v9.0.
        run(["git", "clone", "--branch", ORTOOLS_TAG, "--single-branch",
             ORTOOLS_URL, source], cwd=root, env=env)
    if not (source / ".git").is_dir() or not (source / "CMakeLists.txt").is_file():
        raise InstallError(f"{source} is an incomplete or incompatible existing dependency tree. "
                           "It was not replaced. Restore its matching native build, or move it "
                           "aside yourself before rerunning to build the pinned source.")
    revision = run(["git", "rev-parse", "HEAD"], cwd=source, env=env, capture=True).strip()
    if revision != ORTOOLS_COMMIT:
        raise InstallError("Existing OR-Tools source is not the pinned v9.14 revision; "
                           "leaving it unchanged. See docs/install.md.")
    changes = run(["git", "status", "--porcelain", "--untracked-files=no"],
                  cwd=source, env=env, capture=True)
    if changes.strip():
        raise InstallError("OR-Tools has tracked edits; leaving them unchanged.")
    cache = read_cache(source / "build/CMakeCache.txt")
    old_source = cache.get("CMAKE_HOME_DIRECTORY")
    if old_source and Path(old_source).resolve() != source.resolve():
        raise InstallError("The existing OR-Tools CMake cache belongs to another location. "
                           "Remove only third_party/or-tools/build before rebuilding here.")
    print("Building OR-Tools and its solver dependencies. The first build can take a while.", flush=True)
    run(configure_command(source), cwd=root, env=env)
    run(["cmake", "--build", source / "build", "--config", "Release",
         "--target", "ortools", "--parallel", jobs], cwd=root, env=env)
    if not native_ready(source):
        raise InstallError("Native build finished without the required headers, libraries, or solver settings.")


def build_and_check(jobs, python, env, root=ROOT):
    run(["make", f"-j{jobs}", "test", f"PYTHON={python}"], cwd=root, env=env)
    demo = root / "build/demo/washer.json"
    demo.parent.mkdir(parents=True, exist_ok=True)
    problem = json.loads((root / "problems/washer_problem/problem_statement.json").read_text())
    problem.pop("solution", None)
    demo.write_text(json.dumps(problem, indent=2) + "\n")
    # A different working directory also checks the executable-relative library path.
    run([root / "bin/orcas", demo, "--backend", "cp_sat", "--threads", "1",
         "--time-limit", "15"], cwd=demo.parent, env=env)
    result = json.loads(demo.read_text()).get("solution", {})
    if result.get("status") != "optimal" or result.get("objective") != 200:
        raise InstallError("The washer demonstration did not prove its expected optimum of 200.")
    print("\nORCAS is ready. All checks passed; washer optimal utility: 200.", flush=True)
    print("Saved demonstration: " + str(demo))
    print("View it on a desktop:")
    print("  " + shlex.join([str(python), str(root / "sonar.py"), str(demo)]))
    print("WAVE preview:")
    print("  " + shlex.join([str(python), str(root / "wave.py"),
                             str(root / "problems/wave/model.echo"),
                             str(root / "problems/wave/study.json"), "--preview"]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=default_jobs(), metavar="N",
                        help="parallel compile jobs (default: at most 2, limited by available memory)")
    parser.add_argument("--no-system-packages", action="store_true",
                        help="do not invoke apt/sudo; prerequisites must already be installed")
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    try:
        check_platform()
        print(f"Installing in {ROOT}, with {args.jobs} compile job(s).", flush=True)
        ensure_prerequisites(args.no_system_packages)
        python, env = ensure_python()
        ensure_native(args.jobs, env)
        build_and_check(args.jobs, python, env)
    except (InstallError, OSError, subprocess.CalledProcessError) as error:
        print(f"Installation stopped: {error}", file=sys.stderr)
        print("Fix the reported problem and rerun the same command; existing files are retained.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInstallation interrupted. Rerun the same command to continue.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
