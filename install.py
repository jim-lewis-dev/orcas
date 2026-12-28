#!/usr/bin/env python3
"""Install ORCAS locally, run its checks, and solve the washer example."""

import argparse
import codecs
from collections import deque
from contextlib import contextmanager
from importlib import metadata
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request


ROOT = Path(__file__).resolve().parent
ORTOOLS_URL = "https://github.com/google/or-tools.git"
NATIVE_FLAGS = (
    "BUILD_DEPS", "BUILD_SHARED_LIBS", "BUILD_CXX",
    "USE_COINOR", "USE_GLPK", "USE_HIGHS", "USE_SCIP",
    # OR-Tools 9.14's MPSolver always references its Gurobi loader; that loader's
    # CMake target also requires MathOpt's protobuf target. Keep both upstream
    # defaults enabled. This builds loader code, not a commercial solver SDK.
    "USE_GUROBI", "BUILD_MATH_OPT",
)
APT_PACKAGES = (
    "build-essential", "git", "cmake", "pkg-config", "patch",
    "python3-venv", "python3-tk", "ca-certificates", "bash-completion",
)
GIB = 1024 ** 3
BUILD_PROGRESS_SECONDS = 15


class InstallError(Exception):
    pass


@contextmanager
def stage(label):
    started = time.monotonic()
    print(f"\n{label}", flush=True)
    yield
    print(f"Finished {label}: {time.monotonic() - started:.1f} seconds", flush=True)


def run(command, *, cwd=ROOT, env=None, capture=False, log_path=None,
        verbose=False, label="Building"):
    command = [str(part) for part in command]
    if log_path is not None and not capture:
        return run_logged(command, cwd=cwd, env=env, log_path=log_path,
                          verbose=verbose, label=label)
    print("+ " + shlex.join(command), flush=True)
    return subprocess.run(command, cwd=cwd, env=env, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout


def run_logged(command, *, cwd, env, log_path, verbose, label):
    """Keep complete build output on disk while reporting bounded progress."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    print(label + ("; full output follows." if verbose else "..."), flush=True)
    started = time.monotonic()
    next_progress = started + BUILD_PROGRESS_SECONDS
    latest_percent = ""
    warning_count = 0
    tail = deque(maxlen=30)
    pending = ""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    with log_path.open("ab", buffering=0) as log:
        log.write(("\n+ " + shlex.join(command) + "\n").encode())
        output_start = log.tell()
        # A separate process group lets Ctrl-C stop compilers as well as make.
        with subprocess.Popen(command, cwd=cwd, env=env, stdout=log,
                              stderr=subprocess.STDOUT, start_new_session=True) as process:
            try:
                with log_path.open("rb") as reader:
                    reader.seek(output_start)
                    while True:
                        try:
                            interval = 0.2 if verbose else min(1, max(0.01, next_progress - time.monotonic()))
                            process.wait(timeout=interval)
                        except subprocess.TimeoutExpired:
                            pass
                        chunk = reader.read(1024 * 1024)
                        done = process.poll() is not None and not chunk
                        text = decoder.decode(chunk, final=done)
                        if verbose and text:
                            print(text, end="", flush=True)
                        pending += text.replace("\r", "\n")
                        lines = pending.split("\n")
                        pending = lines.pop()
                        if done and pending:
                            lines.append(pending)
                            pending = ""
                        for line in lines:
                            tail.append(line)
                            if "warning:" in line.lower():
                                warning_count += 1
                            if command[:2] == ["cmake", "--build"]:
                                match = re.match(r"\[\s*(\d+)%\]", line)
                                if match:
                                    latest_percent = f" {match[1]}%"
                            if not verbose and re.search(
                                    r"(?:fatal error:|error:|CMake Error|undefined reference|FAILED:)", line):
                                print(line, file=sys.stderr, flush=True)
                        now = time.monotonic()
                        if not verbose and process.poll() is None and now >= next_progress:
                            print(f"{label}:{latest_percent} working, {now - started:.0f}s elapsed",
                                  flush=True)
                            next_progress = now + BUILD_PROGRESS_SECONDS
                        if done:
                            break
            except BaseException:
                stop_build(process)
                raise
        if process.returncode:
            if not verbose and tail:
                print("Last build output:\n" + "\n".join(tail), file=sys.stderr)
            raise InstallError(f"{label} failed (exit {process.returncode}). Full output: {log_path}")
    if warning_count and not verbose:
        print(f"{label}: {warning_count} warning line(s); details in {log_path}", flush=True)
    print(f"{label} finished in {time.monotonic() - started:.1f} seconds", flush=True)


def stop_build(process):
    """Stop the build's process group without leaving child compilers running."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def read_system_file(path):
    try:
        return Path(path).read_text()
    except OSError:
        return ""


def cgroup_directories():
    """Include enclosing cgroup v2 limits, including a namespaced mount root."""
    root = Path("/sys/fs/cgroup")
    directories = [root]
    for line in read_system_file("/proc/self/cgroup").splitlines():
        if line.startswith("0::"):
            relative = Path(line[3:].lstrip("/"))
            if ".." not in relative.parts:
                current = root / relative
                while current != root:
                    directories.append(current)
                    current = current.parent
            break
    return directories


def build_resources():
    """Estimate available CPU/RAM, respecting affinity and cgroup v2 limits."""
    cpus = os.cpu_count() or 1
    try:
        cpus = min(cpus, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        pass
    match = re.search(r"^MemAvailable:\s+(\d+)\s+kB", read_system_file("/proc/meminfo"), re.M)
    memory = int(match[1]) * 1024 if match else None
    for directory in cgroup_directories():
        quota = read_system_file(directory / "cpu.max").split()
        if len(quota) == 2 and all(part.isdigit() for part in quota) and int(quota[1]) > 0:
            cpus = min(cpus, max(1, int(quota[0]) // int(quota[1])))
        limit = read_system_file(directory / "memory.max").strip()
        used = read_system_file(directory / "memory.current").strip()
        if limit.isdigit() and used.isdigit():
            # Inactive file cache can be reclaimed; don't count it as busy RAM.
            match = re.search(r"^inactive_file\s+(\d+)",
                              read_system_file(directory / "memory.stat"), re.M)
            cache = min(int(used), int(match[1])) if match else 0
            remaining = max(0, int(limit) - int(used) + cache)
            memory = remaining if memory is None else min(memory, remaining)
    return max(1, cpus), memory


def default_jobs(resources=None):
    """Budget 3 GiB per compiler and retain 1 GiB of available memory."""
    cpus, memory = build_resources() if resources is None else resources
    if memory is None:
        return min(cpus, 2)
    return min(cpus, max(1, (memory - GIB) // (3 * GIB)))


def check_platform(root=ROOT):
    if sys.platform != "linux" or sys.version_info < (3, 10):
        raise InstallError("This installer needs Linux and Python 3.10 or newer.")
    if any(character.isspace() for character in str(root)):
        raise InstallError("Use a project path without spaces; the native build requires it.")
    require_source_tree(root)


def require_source_tree(root):
    required = (
        "Makefile", "requirements.txt", "requirements-remote.txt",
        "native_fixes.py",
        "remote.py", "remote_worker.py", "remote_transfer.py", "portfolio.py", "remote_config.py", "completion.py", "completions/orcas.bash",
        "source/main.cpp", "source/echo.cpp",
        "source/wayfinder.cpp", "source/solver_factory.cpp",
        "include/problem_statement.hpp", "include/solver_api.hpp",
        "third_party/json11/json11.cpp", "third_party/json11/json11.hpp",
        "tests/test_validation.cpp", "sonar.py", "wave.py", "wave_model.py",
        "wave_analysis.py", "problems/washer_problem/problem_statement.echo",
    )
    missing = [name for name in required if not (root / name).is_file()]
    if not missing:
        return
    archive = Path.home() / "Downloads/ORCAS-source.tar.gz"
    download = ("Use the complete source archive in ~/Downloads."
                if archive.is_file() else
                "First download the COMPLETE ORCAS-source.tar.gz into ~/Downloads; "
                "that file is not currently there.")
    raise InstallError(
        f"Incomplete ORCAS source directory: {root}\n"
        "Missing required files:\n  " + "\n  ".join(missing) + "\n\n"
        "install.py needs the whole project. Restore missing files from your Git\n"
        "checkout or the complete source archive. ORCAS.zip is only an update package.\n"
        + download + "\n"
        "Extract every file into a NEW or EMPTY installation directory, not\n"
        "only install.py or the documentation. If ~/projects/orcas is absent, run:\n\n"
        '  mkdir -p "$HOME/projects" &&\n'
        '  test ! -e "$HOME/projects/orcas" &&\n'
        '  tar -xzf "$HOME/Downloads/ORCAS-source.tar.gz" -C "$HOME/projects" &&\n'
        '  cd "$HOME/projects/orcas" &&\n'
        '  ./install.py\n\n'
        "If that destination already exists, preserve it and choose another\n"
        "parent directory for the archive. Nothing needs to be deleted.\n"
        "Keep authored models and wanted results before moving to the new tree."
    )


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


def ensure_python(root=ROOT, *, remote=False):
    venv = root / ".venv"
    python = venv / "bin/python"
    if venv.exists() and not (venv / "pyvenv.cfg").is_file():
        raise InstallError(f"{venv} already exists but is not a Python virtual environment; leaving it unchanged.")
    if not venv.exists():
        run([sys.executable, "-m", "venv", venv], cwd=root)
    if not python.is_file():
        raise InstallError(f"{venv} is incomplete. Repair or remove that environment, then rerun.")
    run([python, "-m", "pip", "install", "--disable-pip-version-check",
         "--upgrade", "-r", root / "requirements.txt"], cwd=root)
    # Import works without a display; an actual window needs a desktop session.
    run([python, "-c", "import tkinter; import matplotlib"], cwd=root)
    if remote:
        ensure_remote_python(root, python)
    env = os.environ.copy()
    env["PATH"] = str(venv / "bin") + os.pathsep + env.get("PATH", "")
    # The test suite renders figures without requiring a desktop session.
    env["MPLBACKEND"] = "Agg"
    return python, env


def verify_remote_install():
    """Verify the installed Git origins and report the actual resolved versions."""
    for name, repository in (("agent-messenger", "agent_messenger"),
                             ("nats-transport-wrapper", "nats_transport")):
        package = metadata.distribution(name)
        try:
            receipt = json.loads(package.read_text("direct_url.json") or "{}")
        except (ValueError, OSError) as error:
            raise InstallError(f"Cannot read the installed Git revision of {name}.") from error
        vcs = receipt.get("vcs_info") if isinstance(receipt, dict) else None
        if (not isinstance(vcs, dict) or vcs.get("vcs") != "git"
                or receipt.get("url") != f"https://github.com/jim-lewis-dev/{repository}.git"
                or vcs.get("requested_revision") or not isinstance(vcs.get("commit_id"), str)
                or not re.fullmatch("[0-9a-f]{40}", vcs["commit_id"])):
            raise InstallError(f"{name} was not installed from its expected default branch.")
        print(f"{name} {package.version} at {vcs['commit_id']}")
    print("nats-py", metadata.version("nats-py"))


def ensure_remote_python(root, python):
    # A new Git commit can have the same package version. Always refresh
    # the small messaging stack on explicit remote installs.
    run([python, "-m", "pip", "install", "--disable-pip-version-check", "--upgrade",
         "--force-reinstall", "-r", root / "requirements-remote.txt"], cwd=root)
    run([python, "-m", "pip", "check"], cwd=root)
    verify = ("from install import verify_remote_install; "
              "from agent_messenger import AgentMessenger; from nats_transport import NatsTransport; "
              "from nats_file_transfer import NatsFileTransfer; "
              "NatsTransport.is_connected; NatsTransport.is_closed; NatsTransport.max_payload; "
              "NatsTransport.publish_live; "
              "NatsFileTransfer.offer_file; NatsFileTransfer.receive_file; NatsFileTransfer.revoke_file; "
              "verify_remote_install()")
    run([python, "-c", verify], cwd=root)


def install_remote_dependencies(root):
    python = root / ".venv/bin/python"
    native = root / "bin/orcas"
    if (not (root / ".venv/pyvenv.cfg").is_file() or not python.is_file()
            or not native.is_file() or not os.access(native, os.X_OK)):
        raise InstallError("--remote-only requires an installed ORCAS project. "
                           "For a fresh installation, run ./install.py --remote.")
    ensure_remote_python(root, python)


def read_cache(path):
    if not path.is_file():
        return {}
    values = {}
    for line in path.read_text().splitlines():
        match = re.match(r"([^#/:][^:=]*):[^=]+=(.*)$", line)
        if match:
            values[match[1]] = match[2]
    return values


def latest_native_release():
    """Resolve one published Google release to its canonical tag and commit."""
    def github(path):
        req = urllib.request.Request("https://api.github.com/repos/google/or-tools/" + path,
                                     headers={"User-Agent": "orcas-installer"})
        with urllib.request.urlopen(req, timeout=35) as response:
            return json.loads(response.read(2_000_000))
    try:
        release = github("releases/latest")
        tag = release["tag_name"]
        if release["draft"] or release["prerelease"] or not re.fullmatch(r"v[0-9]+[.][0-9]+", tag):
            raise InstallError("Expected a stable OR-Tools release")
        target = github("git/ref/tags/" + tag)["object"]
        if target["type"] == "tag" and re.fullmatch("[0-9a-f]{40}", target["sha"]):
            target = github("git/tags/" + target["sha"])["object"]
        if target["type"] != "commit" or not re.fullmatch("[0-9a-f]{40}", target["sha"]):
            raise InstallError("Expected an OR-Tools release commit")
        return tag, target["sha"]
    except (OSError, KeyError, ValueError, TypeError) as error:
        raise InstallError("Cannot verify the official OR-Tools release right now") from error


def native_ready(source, version=None):
    cache = read_cache(source / "build/CMakeCache.txt")
    actual = cache.get("CMAKE_PROJECT_VERSION", "")
    if not re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", actual):
        return False
    if version is not None and not actual.startswith(version + "."):
        return False
    if version is None and not actual.startswith(("9.14.", "9.15.")):
        return False
    if any(cache.get(flag) != "ON" for flag in NATIVE_FLAGS):
        return False
    required = (
        "ortools/sat/cp_model.h", "build/ortools/sat/cp_model.pb.h",
        "build/_deps/protobuf-src/src/google/protobuf/message.h",
        "build/_deps/absl-src/absl/base/config.h", "build/lib/libortools.so",
        "build/_deps/glpk-src/src/glpk.h", "build/lib/libGLPK.so",
        "build/_deps/highs-src/highs/interfaces/highs_c_api.h",
        "build/_deps/highs-build/HConfig.h", "build/lib/libhighs.so",
        "build/_deps/cbc-src/Cbc/src/CbcModel.hpp",
        "build/_deps/clp-src/Clp/src/ClpSimplex.hpp",
        "build/_deps/clp-src/Clp/src/OsiClp/OsiClpSolverInterface.hpp",
        "build/_deps/osi-src/Osi/src/Osi/OsiSolverInterface.hpp",
        "build/_deps/coinutils-src/CoinUtils/src/CoinModel.hpp",
        "build/lib/libCbcSolver.so", "build/lib/libCbc.so", "build/lib/libClp.so",
        "build/lib/libOsiClp.so", "build/lib/libOsi.so", "build/lib/libCoinUtils.so",
        "build/_deps/scip-src/src/scip/scip.h", "build/_deps/scip-build/scip/config.h",
        "build/lib/libscip.so",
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
        "-DBUILD_FLATZINC=OFF", "-DUSE_XPRESS=OFF", "-DUSE_CPLEX=OFF",
    ]


def ensure_native(jobs, env, root=ROOT, *, log_path=None, verbose=False):
    import native_fixes
    try:
        return _ensure_native(jobs, env, root, log_path=log_path, verbose=verbose)
    except native_fixes.NativeFixError as error:
        raise InstallError(str(error)) from error


def _ensure_native(jobs, env, root, *, log_path=None, verbose=False):
    import native_fixes
    source = root / "third_party/or-tools"
    # A complete, archived build can be used offline. New or interrupted
    # source builds always resolve and verify the current stable release.
    if native_ready(source) and not (source / ".git").exists():
        native_fixes.ensure_highs_fix(source, jobs, env, run, log_path=log_path, verbose=verbose)
        version = read_cache(source / "build/CMakeCache.txt")["CMAKE_PROJECT_VERSION"]
        print(f"Reusing OR-Tools {version}; all five adapters will be tested.", flush=True)
        return
    if not shutil.which("cmake", path=env["PATH"]):
        raise InstallError("A fresh native build needs cmake. Install the system prerequisites and rerun.")
    tag, expected = latest_native_release()
    print(f"Selected OR-Tools {tag} at {expected}", flush=True)
    if not source.exists():
        source.parent.mkdir(parents=True, exist_ok=True)
        # Full history preserves OR-Tools' own patch-number calculation from v9.0.
        run(["git", "clone", "--branch", tag, "--single-branch",
             ORTOOLS_URL, source], cwd=root, env=env, log_path=log_path,
            verbose=verbose, label="Downloading OR-Tools")
    if not (source / ".git").is_dir() or not (source / "CMakeLists.txt").is_file():
        raise InstallError(f"{source} is an incomplete or incompatible existing dependency tree. "
                           "It was not replaced. Restore its matching native build, or move it "
                           "aside yourself before rerunning to build the current release.")
    revision = run(["git", "rev-parse", "HEAD"], cwd=source, env=env, capture=True).strip()
    if revision != expected:
        raise InstallError(f"Existing OR-Tools source differs from {tag} at {expected}; "
                           "leaving it unchanged. See docs/install.md.")
    changes = run(["git", "status", "--porcelain", "--untracked-files=no"],
                  cwd=source, env=env, capture=True)
    if changes.strip():
        raise InstallError("OR-Tools has tracked edits; leaving them unchanged.")
    if native_ready(source, tag[1:]):
        native_fixes.ensure_highs_fix(source, jobs, env, run, log_path=log_path, verbose=verbose)
        print(f"Reusing verified OR-Tools {tag}.", flush=True)
        return
    cache = read_cache(source / "build/CMakeCache.txt")
    old_source = cache.get("CMAKE_HOME_DIRECTORY")
    if old_source and Path(old_source).resolve() != source.resolve():
        raise InstallError("The existing OR-Tools CMake cache belongs to another location. "
                           "Remove only third_party/or-tools/build before rebuilding here.")
    print("Building OR-Tools and its solver dependencies. The first build can take a while.", flush=True)
    run(configure_command(source), cwd=root, env=env, log_path=log_path,
        verbose=verbose, label="Configuring native dependencies")
    native_fixes.prepare_highs_fix(source)
    run(["cmake", "--build", source / "build", "--config", "Release",
         "--target", "ortools", "--parallel", jobs], cwd=root, env=env,
        log_path=log_path, verbose=verbose, label="Compiling native dependencies")
    if not native_ready(source, tag[1:]):
        raise InstallError("Native build finished without the required headers, libraries, or solver settings.")
    native_fixes.record_fixed_build(source)


def build_and_check(jobs, python, env, root=ROOT, *, log_path=None):
    with stage("4/5 Build ORCAS and run the tests"):
        run(["make", f"-j{jobs}", "test", f"PYTHON={python}"], cwd=root, env=env,
            log_path=log_path, verbose=True, label="ORCAS build and tests")
    with stage("5/5 Compile and solve the Echo demonstration"):
        demo = solve_demo(env, root)
    print("Saved demonstration: " + str(demo))
    print("View it on a desktop:")
    print("  " + shlex.join([str(python), str(root / "sonar.py"), str(demo)]))
    print("Run the WAVE example:")
    print("  " + shlex.join([str(python), str(root / "wave.py"),
                             str(root / "problems/camera_mission/problem_statement.echo"),
                             str(root / "problems/camera_mission/battery_study.json"), "--threads", "1",
                             "-o", str(root / "build/demo/wave.json")]))


def solve_demo(env, root=ROOT):
    demo = root / "build/demo/washer.json"
    demo.parent.mkdir(parents=True, exist_ok=True)
    run([root / "bin/echo", root / "problems/washer_problem/problem_statement.echo",
         "-o", demo], cwd=root, env=env)
    # A different working directory also checks the executable-relative library path.
    run([root / "bin/orcas", demo, "--backend", "cp_sat", "--threads", "1",
         "--time-limit", "15"], cwd=demo.parent, env=env)
    result = json.loads(demo.read_text()).get("solution", {})
    if result.get("status") != "optimal" or result.get("objective") != 200:
        raise InstallError("The washer demonstration did not prove its expected optimum of 200.")
    return demo


def install_remote_launcher(root):
    python = root / ".venv/bin/python"
    launcher = python.with_name("orcas-remote")
    if not (root / ".venv/pyvenv.cfg").is_file() or not python.is_file():
        raise InstallError("The project Python environment is missing. Run python3 install.py first.")
    header = "#!/bin/sh\n# Generated by ORCAS install.py\n"
    script = header + "exec " + shlex.join([str(python), str(root / "remote.py")]) + ' "$@"\n'
    if os.path.lexists(launcher):
        if launcher.is_symlink() or not launcher.is_file():
            raise InstallError(f"Another command already exists at {launcher}.")
        existing = launcher.read_bytes()
        if existing == script.encode() and os.access(launcher, os.X_OK):
            return launcher
        if not existing.startswith(header.encode()):
            raise InstallError(f"Another command already exists at {launcher}.")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=launcher.parent,
                                         prefix=".orcas-launcher-", delete=False) as output:
            temporary = Path(output.name)
            output.write(script)
            os.fchmod(output.fileno(), 0o755)
        os.replace(temporary, launcher)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return launcher


def install_command_links(root, launcher=None):
    directory = Path.home() / ".local/bin"
    targets = [root / "bin/orcas"]
    if launcher is not None:
        targets.append(launcher)
    missing = []
    for target in targets:
        if not target.is_file() or not os.access(target, os.X_OK):
            raise InstallError(f"Missing executable {target}. Run python3 install.py first.")
        link = directory / target.name
        if link.is_symlink() and link.resolve() == target.resolve():
            continue
        if os.path.lexists(link):
            raise InstallError(f"Another command already exists at {link}. "
                               "Use the project executable or choose which installation should own this command.")
        missing.append((link, target))
    directory.mkdir(parents=True, exist_ok=True)
    for link, target in missing:
        try:
            link.symlink_to(target)
        except FileExistsError:
            if not link.is_symlink() or link.resolve() != target.resolve():
                raise InstallError(f"Another command already exists at {link}.") from None
    print("User commands: " + ", ".join(str(directory / target.name) for target in targets))
    if directory not in [Path(item).expanduser() for item in os.get_exec_path()]:
        print(f"To enable these commands in this shell: export PATH={shlex.quote(str(directory))}:\"$PATH\"")
    install_completion(root, remote=launcher is not None)


def install_completion(root, *, remote=False):
    """Install managed autoloaders without editing the user's shell profile."""
    script = root / "completions/orcas.bash"
    if not script.is_file() or not (root / "completion.py").is_file():
        raise InstallError("Completion support is missing; restore the complete ORCAS source tree.")
    data = Path(os.environ.get("XDG_DATA_HOME", ""))
    if not data.is_absolute():
        data = Path.home() / ".local/share"
    directory = data / "bash-completion/completions"
    names = ("orcas", "orcas-remote") if remote else ("orcas",)
    header = "# Generated by ORCAS install.py: Bash completion\n"
    text = header + "source " + shlex.quote(str(script.resolve())) + "\n"
    paths = [directory / name for name in names]
    # Check every destination before writing any of them.
    for path in paths:
        if os.path.lexists(path):
            if (path.is_symlink() or not path.is_file()
                    or not path.read_bytes().startswith(header.encode())):
                raise InstallError(f"Another completion already exists at {path}; leaving it unchanged. "
                                   f"Enable ORCAS in this shell with: source {shlex.quote(str(script))}")
    directory.mkdir(parents=True, exist_ok=True)
    for path in paths:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                             prefix=".orcas-completion-", delete=False) as output:
                temporary = Path(output.name)
                output.write(text)
                os.fchmod(output.fileno(), 0o644)
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    print("Bash completion installed for " + ", ".join(names) + ".")
    print("Enable it in this shell: source " + shlex.quote(str(script)))
    return paths


def systemd_path(value):
    """Path directives take literal paths, not shell-quoted strings."""
    value = str(value)
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise InstallError("Worker service paths and arguments cannot contain control characters.")
    if value and value[-1].isspace():
        raise InstallError("Worker service paths and arguments cannot end with whitespace.")
    return value.replace("%", "%%")


def systemd_quote(value, *, command=False):
    """Quote an ExecStart word; only arguments expand dollar variables."""
    value = systemd_path(value).replace("\\", "\\\\").replace('"', '\\"')
    if command:
        value = value.replace("$", "$$")
    return '"' + value + '"'


def worker_service_user():
    uid = os.getuid()
    if uid == 0 or os.geteuid() != uid:
        raise InstallError("Install a worker service as your normal user, without sudo.")
    return uid


def install_worker_service(root, name, server=None, *, environment_file=None,
                           no_system_packages=False):
    """Opt-in user service; never restart or reconfigure a running worker."""
    from remote_config import DEFAULT_SERVER, checked_server, checked_worker, config_path, read_config, save_remote

    uid = worker_service_user()
    name = checked_worker(name)
    if len(name) > 200:
        raise InstallError("Worker service names must be at most 200 characters.")
    # Boot services use the same saved broker as clients, not a second copy in
    # ExecStart or an environment value left in the user's systemd manager.
    settings = read_config()
    saved_server = checked_server(settings.get("server", DEFAULT_SERVER), saving=True)
    server = checked_server(server if server is not None else saved_server, saving=True)
    configuration = config_path()
    root = root.resolve()
    if any(char in str(root) for char in "\\\"'"):
        raise InstallError("Use a project path without quotes or backslashes for a worker service.")
    header = f"# Generated by ORCAS install.py\n# Installation: {root}\n"
    command = [root / ".venv/bin/python", root / "remote.py", "worker", "--name", name,
               "--executable", root / "bin/orcas"]
    text = (header + f"[Unit]\nDescription=ORCAS worker {name}\nStartLimitIntervalSec=0\n\n"
            "[Service]\nType=exec\n"
            f"WorkingDirectory={systemd_path(root)}\n"
            "ExecStart=" + " ".join(systemd_quote(arg, command=index > 0)
                                     for index, arg in enumerate(command)) + "\n"
            "Environment=" + systemd_quote("XDG_CONFIG_HOME=" + str(configuration.parent.parent)) + "\n"
            "UnsetEnvironment=ORCAS_NATS_SERVER ORCAS_WORKER\n"
            # A login shell's credentials are not a durable boot configuration.
            "Environment=NATS_TOKEN= NATS_CREDS=\n")
    if environment_file is not None:
        environment_file = Path(environment_file).expanduser().absolute()
        info = environment_file.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077
                or not info.st_mode & stat.S_IRUSR):
            raise InstallError("The worker environment file must be a regular file owned by you "
                               "with no group/other permissions (chmod 600); symlinks are not accepted.")
        environment_file = environment_file.resolve()
        if any(char in str(environment_file) for char in "*?[\\"):
            raise InstallError("The worker environment file path cannot contain wildcards or backslashes.")
        text += f"EnvironmentFile={systemd_path(environment_file)}\n"
    elif any(os.environ.get(key) for key in ("NATS_TOKEN", "NATS_CREDS")):
        raise InstallError("NATS authentication is set only in this shell. Supply a protected "
                           "--worker-service-env-file for boot; credentials are never copied automatically.")
    text += ("Restart=on-failure\nRestartSec=5\nKillMode=control-group\nTimeoutStopSec=30\n"
             "UMask=0077\n\n[Install]\nWantedBy=default.target\n")
    unit = f"orcas-worker-{name}.service"
    path = configuration.parent.parent / "systemd/user" / unit
    existing = None
    if os.path.lexists(path):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid:
            raise InstallError(f"Another service already exists at {path}; leaving it unchanged.")
        try:
            existing = path.read_text(encoding="utf-8")
        except UnicodeError:
            raise InstallError(f"Another service already exists at {path}; leaving it unchanged.") from None
        if not existing.startswith(header):
            raise InstallError(f"Another service already exists at {path}; leaving it unchanged.")
    for executable in ("systemctl", "loginctl"):
        if not shutil.which(executable):
            raise InstallError(f"Worker services require {executable} and a running systemd user session.")
    status = subprocess.run(
        ["systemctl", "--user", "show", unit, "--property=LoadState,ActiveState,FragmentPath,DropInPaths"],
        capture_output=True, text=True)
    properties = dict(line.split("=", 1) for line in status.stdout.splitlines() if "=" in line)
    if (not properties.get("LoadState") or
            status.returncode and properties.get("LoadState") != "not-found"):
        raise InstallError("Cannot contact the systemd user manager. Log in normally and rerun; "
                           "the service has not been installed.")
    fragment = properties.get("FragmentPath", "")
    if (fragment and Path(fragment) != path or properties.get("DropInPaths")
            or properties["LoadState"] not in ("loaded", "not-found")
            or properties["LoadState"] == "loaded" and not fragment):
        raise InstallError(f"An unrelated, overridden, or masked {unit} already exists; leaving it unchanged.")
    running = (properties["LoadState"] != "not-found"
               and properties.get("ActiveState") not in ("inactive", "failed"))
    if running and (existing != text or server != saved_server):
        raise InstallError(f"{unit} is running with different settings. Retrieve wanted results, then "
                           f"run systemctl --user stop {unit} and rerun this installer. "
                           "Stopping loses its in-memory queue.")
    linger = ["loginctl", "show-user", str(uid), "--property=Linger", "--value"]
    if run(linger, capture=True).strip() != "yes":
        if no_system_packages or not shutil.which("sudo"):
            raise InstallError("Boot startup requires user lingering. Ask an administrator to run "
                               f"loginctl enable-linger {uid}, then rerun. No sudo was invoked.")
        run(["sudo", "loginctl", "enable-linger", str(uid)])
        if run(linger, capture=True).strip() != "yes":
            raise InstallError("User lingering is still disabled; worker service was not installed.")
    if "server" not in settings or server != saved_server:
        save_remote(server=server)
    if existing != text:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             prefix=".orcas-service-", delete=False) as output:
                temporary = Path(output.name)
                output.write(text)
                os.fchmod(output.fileno(), 0o644)
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        run(["systemctl", "--user", "daemon-reload"])
    run(["systemctl", "--user", "enable", str(path)])
    if not running:
        run(["systemctl", "--user", "start", unit])
    print(f"Worker service enabled for boot: {unit}. "
          + ("Existing worker left running." if running else "Start requested."))
    print(f"Worker broker comes from {configuration} at startup. "
          "Saved changes do not move a running worker or its queue.")
    print(f"Check broker readiness: journalctl --user -u {unit} -n 30 --no-pager")
    return path


def setup_remote(root, args, first_install=False):
    # Delay this import until after the source preflight so an incomplete download
    # still gets the installer's full recovery instructions.
    from remote_config import DEFAULT_SERVER, DEFAULT_WORKER, checked_worker, config_path, save_remote, RemoteConfigError

    server, worker = args.remote_server, args.remote_worker
    link_commands = args.install_command
    worker_service = getattr(args, "worker_service", None)
    interactive_setup = (first_install and not args.remote_only and sys.stdin.isatty()
                         and sys.stdout.isatty() and not os.environ.get("CI"))
    ask = (first_install and not args.remote_only and not link_commands and server is None
           and worker is None and worker_service is None and interactive_setup)
    if ask:
        try:
            if not config_path().exists() and input("Save default remote broker and worker? [y/N] ").strip().lower() in ("y", "yes"):
                server = input(f"NATS broker [{DEFAULT_SERVER}]: ").strip() or DEFAULT_SERVER
                worker = input(f"Default worker [{DEFAULT_WORKER}]: ").strip() or DEFAULT_WORKER
            link_commands = input("Install orcas and orcas-remote in ~/.local/bin? [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            pass
    if interactive_setup and worker_service is None:
        try:
            if input("Start a worker now and automatically at boot, including after logout? [y/N] ").strip().lower() in ("y", "yes"):
                worker_service = input("Worker registration name (required): ").strip()
        except EOFError:
            pass
    try:
        if worker is not None:
            worker = checked_worker(worker)
        launcher = install_remote_launcher(root)
        if worker_service is None and (server is not None or worker is not None):
            path = save_remote(server, worker)
            print(f"Remote settings: {path}")
        if link_commands:
            install_command_links(root, launcher)
        else:
            print(f"Remote command: {launcher}")
        if worker_service is not None:
            install_worker_service(root, worker_service, server,
                                   environment_file=getattr(args, "worker_service_env_file", None),
                                   no_system_packages=getattr(args, "no_system_packages", False))
            if worker is not None:
                save_remote(worker=worker)
    except RemoteConfigError as error:
        raise InstallError(str(error)) from error


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, metavar="N",
                        help="parallel compile jobs (default: selected from available CPU and memory)")
    parser.add_argument("--verbose", action="store_true",
                        help="show complete native build output as well as saving build/install.log")
    parser.add_argument("--no-system-packages", action="store_true",
                        help="do not invoke apt/sudo; prerequisites must already be installed")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--remote", action="store_true",
                       help="include remote dependencies and commands in the full installation")
    modes.add_argument("--remote-only", action="store_true",
                       help="add remote support to an installed project without a native rebuild")
    parser.add_argument("--remote-server", metavar="URL", help="save the default remote NATS broker")
    parser.add_argument("--remote-worker", metavar="NAME", help="save the default remote client target")
    parser.add_argument("--install-command", action="store_true",
                        help="link orcas in ~/.local/bin; remote installation also links orcas-remote")
    parser.add_argument("--worker-service", metavar="NAME",
                        help="enable and start this user's named worker at boot (requires remote support)")
    parser.add_argument("--worker-service-env-file", metavar="PATH",
                        help="protected existing systemd EnvironmentFile for worker authentication")
    args = parser.parse_args(argv)
    if args.jobs is not None and args.jobs < 1:
        parser.error("--jobs must be at least 1")
    if (args.remote_server is not None or args.remote_worker is not None) and not (args.remote or args.remote_only):
        parser.error("--remote-server and --remote-worker require --remote or --remote-only")
    if args.worker_service is not None and not (args.remote or args.remote_only):
        parser.error("--worker-service requires --remote or --remote-only")
    if args.worker_service_env_file is not None and args.worker_service is None:
        parser.error("--worker-service-env-file requires --worker-service")
    started = time.monotonic()
    try:
        check_platform()
        if args.remote_only:
            install_remote_dependencies(ROOT)
            setup_remote(ROOT, args)
            print("Remote support is ready.", flush=True)
            return 0
        first_install = not (ROOT / ".venv/pyvenv.cfg").exists()
        resources = build_resources()
        jobs = default_jobs(resources) if args.jobs is None else args.jobs
        cpus, memory = resources
        print(f"Installing in {ROOT}, with {jobs} compile job(s).", flush=True)
        ram = f"{memory / GIB:.1f} GiB available RAM" if memory is not None else "available RAM unknown"
        choice = "automatic" if args.jobs is None else "--jobs override"
        print(f"Build resources: {cpus} usable CPU(s), {ram}; {choice}.", flush=True)
        log_path = ROOT / "build/install.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(f"ORCAS installation: {jobs} compile job(s)\n", encoding="utf-8")
        print(f"Build log: {log_path} (replaced on each installer run)", flush=True)
        with stage("1/5 System prerequisites"):
            ensure_prerequisites(args.no_system_packages)
        with stage("2/5 Python environment and plotting" + (" and remote messaging" if args.remote else "")):
            python, env = ensure_python(remote=args.remote)
        with stage("3/5 Download and build OR-Tools with all five solvers"):
            ensure_native(jobs, env, log_path=log_path, verbose=args.verbose)
        build_and_check(jobs, python, env, log_path=log_path)
        if args.remote:
            setup_remote(ROOT, args, first_install)
        elif args.install_command:
            install_command_links(ROOT)
        print("\nORCAS is ready. All checks passed; washer optimal utility: 200.", flush=True)
        print(f"Total installation time: {time.monotonic() - started:.1f} seconds", flush=True)
    except (InstallError, OSError, subprocess.SubprocessError) as error:
        print(f"Installation stopped: {error}", file=sys.stderr)
        print("Fix the reported problem and rerun the same command; existing files are retained.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInstallation interrupted. Rerun the same command to continue.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
