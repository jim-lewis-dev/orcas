#!/usr/bin/env python3
"""Compare single computers, an independent portfolio and live sharing fairly."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
import datetime
import hashlib
import json
import fcntl
import pathlib
import random
import re
import shlex
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from benchmarks import trials
from trial_modes import MODE_DESCRIPTIONS, SCREEN_MODES

ANSI = re.compile(r"\x1b\[[0-9;]*m")
NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
IMPORT_KEYS = ("imported_solutions", "imported_bounds", "imported_cutoffs")
SHARING_MODES = (set(SCREEN_MODES) - {"portfolio"}) | {"shared"}
TRIAL_IMPORT_KEYS = IMPORT_KEYS + ("imported_variable_bounds", "imported_clauses")
CHANNELS = {
    "portfolio": set(), "cutoff": {"imported_cutoffs"},
    "solutions": {"imported_solutions", "imported_cutoffs"}, "bounds": {"imported_bounds"},
    "domains": {"imported_variable_bounds"}, "clauses": {"imported_clauses"}
}
HEALTH_COUNTERS = ("rpc_failures", "protocol_failures", "connection_interruptions",
                   "worker_instance_changes", "search_restarts", "lease_losses")


def positive(value):
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("enter a positive integer") from error
    if not 0 < number <= 2147483647:
        raise argparse.ArgumentTypeError("enter a positive integer up to 2147483647")
    return number


def nonnegative(value):
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("enter a nonnegative integer") from error
    if not 0 <= number <= 2147483647:
        raise argparse.ArgumentTypeError("enter a nonnegative integer up to 2147483647")
    return number


def worker_name(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise argparse.ArgumentTypeError("use a worker name containing letters, numbers, underscores or hyphens")
    return value


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("model", nargs="?", type=pathlib.Path, help="problem JSON or Echo input; otherwise use --suite")
    result.add_argument("--stage", choices=("qualify", "screen", "confirm"),
                        help="qualify the inputs, screen coordination mechanisms, or confirm one on held-out inputs")
    result.add_argument("--candidate", choices=[mode for mode in SCREEN_MODES if mode != "portfolio"],
                        help="mechanism selected from screening for held-out confirmation")
    result.add_argument("--suite", action="store_true", help="use benchmarks/suite.json")
    result.add_argument("--cases", nargs="+", metavar="NAME", help="select named suite cases")
    result.add_argument("--workers", nargs="+", type=worker_name, metavar="NAME", help="at least two participating worker names, separated by spaces")
    result.add_argument("--supervisor", type=worker_name, help="shared-job supervisor (default: first selected worker)")
    result.add_argument("--server", help="broker URL (otherwise normal ORCAS defaults)")
    result.add_argument("--seeds", nargs="+", type=nonnegative, default=[1, 2, 3], help="space-separated seeds (default: 1 2 3)")
    result.add_argument("--time-limit", type=positive, default=900, help="active seconds per run (default: 900)")
    result.add_argument("--threads", type=positive, default=8, help="threads per computer, identical across cases (default: 8)")
    result.add_argument("--modes", nargs="+", choices=tuple(MODE_DESCRIPTIONS),
                        default=["portfolio", "solutions", "bounds", "shared"],
                        help="cooperative comparisons; singles always run (default: portfolio solutions bounds shared)")
    result.add_argument("--targets", nargs="+", type=int, help="utility targets for a single input model")
    result.add_argument("--optimum", type=int, help="known optimum for a single input; never passed to the solver")
    result.add_argument("--use-hint", action="store_true", help="retain the input's embedded schedule identically in every run")
    result.add_argument("--keep-results", action="store_true", help="keep full solved schedules as well as logs and measurements")
    result.add_argument("--plan", action="store_true", help="prepare inputs and print the run plan without submitting jobs")
    result.add_argument("--reanalyze", type=pathlib.Path, metavar="RESULTS", help="rebuild a previous report from its saved logs and measurements; submit no jobs")
    result.add_argument("--resume", type=pathlib.Path, metavar="RESULTS", help="continue a saved plan, reattaching unfinished jobs without resubmitting them")
    result.add_argument("--warmup-seconds", type=nonnegative, default=30, help="active seconds per initial/repeat warmup (default: 30; 0 disables)")
    result.add_argument("--warmup-repeats", type=positive, default=3, help="consecutive identical single-worker warmups before one shared warmup (default: 3)")
    result.add_argument("--order-seed", type=nonnegative, default=1729, help="randomize and freeze model/solver-seed blocks and waves reproducibly (default: 1729)")
    return result


def atomic_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def process_token(pid):
    try:
        return pathlib.Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def result_command(args, receipt, worker, mode, output):
    if not isinstance(receipt.get("instance"), str) or not receipt["instance"]:
        raise ValueError("The original worker session is unknown; inspect the worker before resuming this case")
    name = receipt.get("job", {}).get("name")
    if not isinstance(name, str) or not name:
        raise ValueError("The original job is unknown; inspect the worker before resuming this case")
    argv = [sys.executable, str(ROOT / "remote.py"), "result", name,
            "--worker" if mode == "single" else "--supervisor", worker,
            "--expected-instance", receipt["instance"], "-o", str(output),
            "--report-file", str(report_path(output))]
    if args.server:
        argv.extend(["--server", args.server])
    return argv


def report_path(output):
    output = pathlib.Path(output)
    stem = output.name.removesuffix(".result.json") if output.name.endswith(".result.json") else output.stem
    return output.with_name(stem + ".report.json")


def command(args, model, mode, worker, seed, output):
    result = [sys.executable, str(ROOT / "remote.py"), "run", str(model),
              "--backend", "cp_sat", "--worker" if mode == "single" else "--supervisor", worker,
              "--seed", str(seed), "--time-limit", str(args.time_limit), "-o", str(output),
              "--report-file", str(report_path(output))]
    if mode == "single" and getattr(args, "presolve_seed", None) is not None:
        result.extend(["--presolve-seed", str(args.presolve_seed)])
    if mode != "single":
        result.extend(["--workers", *args.workers, "--cooperative-strategy", mode])
    if args.threads is not None:
        result.extend(["--threads", str(args.threads)])
    if args.server:
        result.extend(["--server", args.server])
    return result


class RunControl:
    """Detach all clients in a wave without cancelling their remote jobs."""

    def __init__(self):
        self.interrupted = threading.Event()
        self.lock = threading.Lock()
        self.output_lock = threading.Lock()
        self.processes = set()

    def emit(self, text, end="\n"):
        with self.output_lock:
            print(text, end=end, flush=True)

    def register(self, process):
        with self.lock:
            self.processes.add(process)
            if self.interrupted.is_set() and process.poll() is None:
                process.send_signal(signal.SIGINT)

    def unregister(self, process):
        with self.lock:
            self.processes.discard(process)

    def detach(self):
        self.interrupted.set()
        with self.lock:
            processes = list(self.processes)
        for process in processes:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
        deadline = time.monotonic() + 5
        for process in processes:
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.terminate()
        deadline = time.monotonic() + 2
        for process in processes:
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()


def check_schedule(record, solution):
    if not record.get("stage"):
        return
    if record["model"].startswith("psplib_") or record["model"] in {"ta01_compact", "ta02_compact"}:
        from benchmarks.published_schedule import verify_result
        try:
            record["replayed_makespan"] = verify_result(
                record["model"], solution["event_timeline"], solution["objective"])
        except (KeyError, TypeError, ValueError) as error:
            record["validation_error"] = f"Independent schedule replay failed: {error}"


def run_case(args, spec, mode, worker, seed, folder, number, control=None, prefix=False, warmup=False, previous=None, plan_case=None):
    control = control or RunControl()
    stem = f"case_{number:03d}"
    output, log_path = folder / f"{stem}.result.json", folder / f"{stem}.log"
    requested_seed = (plan_case or {}).get("requested_seed", seed)
    if getattr(args, "stage", None):
        args = copy.copy(args)
        args.presolve_seed = seed
    argv = command(args, spec["prepared_model"], mode, worker, requested_seed, output)
    record = {
        "model": spec["name"],
        "model_sha256": spec["sha256"],
        "mode": mode,
        "worker": worker,
        "workers": [worker] if mode == "single" else args.workers,
        "worker_count": 1 if mode == "single" else len(args.workers),
        "seed": seed,
        "worker_seeds": ({worker: requested_seed} if mode == "single" else {
            name: trials.peer_seed(seed, index) for index, name in enumerate(args.workers)
        }),
        "time_limit": args.time_limit,
        "threads": args.threads,
        "command": argv,
        "log": log_path.name,
        "result": None,
        "reported_active_seconds": None,
        "reported_elapsed_seconds": None,
        "status": None,
        "objective": None,
        "upper_bound": None,
        "job_id": None,
        "targets": spec.get("targets", []),
        "known_optimum": spec.get("optimum"),
        "first_feasible_observed_seconds": None,
        "first_running_observed_seconds": None,
        "proof_observed_seconds": None,
        "target_observed_seconds": {},
        "time_limit_reached": False,
        "connection_losses": 0,
        "monitoring_recoveries": 0,
        "report": f"{stem}.report.json",
        "progress": []
    }
    if previous is not None:
        record = copy.deepcopy(previous)
        if record.get("client_pid") and record.get("client_token") == process_token(record["client_pid"]):
            raise ValueError(f"Case {number} still has a running client; do not attach twice")
        receipt_path = folder / record["report"]
        if not receipt_path.exists():
            raise ValueError(f"Case {number}: submission may have succeeded, but no worker receipt is available. "
                             f"Run orcas-remote list --all and reconcile this case before continuing; no job was resubmitted")
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        argv = result_command(args, receipt, worker, mode, output)
        record["resumed"] = True
        record.setdefault("resume_commands", []).append(argv)
        record["interrupted"] = False
    record.update(case_number=number, warmup=warmup, completed=False)
    if plan_case is not None:
        record.update({key: plan_case[key] for key in (
            "warmup_repeat", "block", "wave_position", "repeat", "requested_seed", "qualification"
        ) if key in plan_case})
    if getattr(args, "stage", None):
        record["stage"] = args.stage
        record["presolve_seed"] = seed
    state_path = folder / f"{stem}.state.json"
    atomic_json(state_path, record)
    control.emit(f"\nRun {number}: {spec['name']}, {mode}, seed {seed}, worker {worker}")
    if record.get("stage"):
        control.emit(f"Presolve seed {seed}. CP-SAT search seeds: "
                     + ", ".join(f"{w}={v}" for w, v in record["worker_seeds"].items()))
    start = time.monotonic()
    previous_elapsed = record.get("wall_elapsed_seconds", 0.0) if previous is not None else 0.0
    with log_path.open("a" if previous is not None else "w", encoding="utf-8") as log:
        if previous is not None:
            log.write("Benchmark reattached to the existing job; observed times are not a continuous measurement.\n")
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, bufsize=1, start_new_session=True)
        control.register(process)
        record.update(client_pid=process.pid, client_token=process_token(process.pid))
        atomic_json(state_path, record)
        try:
            for line in process.stdout:
                control.emit((f"[{number:03d} {worker}] " if prefix else "") + line, end="")
                log.write(line)
                log.flush()
                observe(record, line, previous_elapsed + time.monotonic() - start)
                atomic_json(state_path, record)
        except KeyboardInterrupt:
            control.detach()
        finally:
            record["returncode"] = process.wait()
            process.stdout.close()
            control.unregister(process)
    record["wall_elapsed_seconds"] = previous_elapsed + time.monotonic() - start
    record["interrupted"] = control.interrupted.is_set()
    record["completed"] = not record["interrupted"]
    if output.exists():
        try:
            saved = json.loads(output.read_text(encoding="utf-8"))
            solution = saved.get("solution", {})
            record.update({"status": solution.get("status"), "objective": solution.get("objective"),
                           "upper_bound": solution.get("best_bound"),
                           "metadata": {key: solution.get(key) for key in ("backend", "solver_version", "settings", "timing_seconds", "cooperative")}})
            if solution.get("status") not in {"feasible", "optimal"}:
                raise ValueError("Missing feasible or optimal result metadata")
            check_schedule(record, solution)
        except (OSError, ValueError, TypeError, AttributeError) as error:
            record["result_read_error"] = str(error)
    read_terminal_report(record, folder)
    if record.get("terminal_state") not in {"succeeded", "failed", "cancelled"} and record["returncode"] != 0:
        record["completed"] = False
    finish_record(record)
    if output.exists():
        if args.keep_results or record.get("validation_error") or record.get("result_read_error"):
            record["result"] = output.name
        else:
            output.unlink()
    atomic_json(state_path, record)
    return record


def monitoring_event(record, line):
    plain = ANSI.sub("", line).strip()
    plain = re.sub(r"^\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\]\s*", "", plain)
    if plain.startswith(("Monitoring interrupted:", "Connection lost:")):
        record["connection_losses"] = record.get("connection_losses", 0) + 1
    if plain.startswith(("Monitoring resumed:", "Connection restored:")):
        record["monitoring_recoveries"] = record.get("monitoring_recoveries", 0) + 1


def read_terminal_report(record, folder):
    name = record.get("report") or pathlib.Path(record["log"]).with_suffix(".report.json").name
    path = folder / name
    if not path.exists():
        return
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("job"), dict):
            raise ValueError("Invalid terminal report")
        job = value["job"]
        record["terminal_state"] = job.get("state")
        record["report"] = name
        record["worker_instance"] = value.get("instance")
        for source, target in (("active_seconds", "reported_active_seconds"),
                               ("elapsed_seconds", "reported_elapsed_seconds"),
                               ("best_score", "objective"), ("best_bound", "upper_bound")):
            if job.get(source) is not None:
                record[target] = job[source]
        if job.get("outcome") is not None:
            record["status"] = job["outcome"]
        if job.get("stop_reason") == "time_limit":
            record["time_limit_reached"] = True
        metadata = record.get("metadata") or {}
        record["metadata"] = metadata
        if "backend" in job:
            metadata.setdefault("backend", job["backend"])
        if "settings" in job:
            record["requested_settings"] = job["settings"]
        if isinstance(job.get("cooperative"), dict):
            cooperative = metadata.get("cooperative") or {}
            metadata["cooperative"] = cooperative
            cooperative.update(job["cooperative"])
            if isinstance(job.get("participants"), dict):
                cooperative["participants"] = job["participants"]
        monitoring = value.get("monitoring", {})
        for source, target in (("interruptions", "connection_losses"), ("recoveries", "monitoring_recoveries")):
            if type(monitoring.get(source)) is int and monitoring[source] >= 0:
                record[target] = max(record.get(target, 0), monitoring[source])
    except (OSError, ValueError, TypeError, AttributeError) as error:
        record["report_read_error"] = str(error)


def observe(record, line, elapsed):
    """Client-observed times include network and polling delay."""
    plain = ANSI.sub("", line).strip()
    monitoring_event(record, plain)
    match = re.search(r"^Job:\s+(\S+)", plain)
    if match:
        record["job_id"] = match.group(1)
    match = re.search(r"Active:\s*([0-9.]+)\s*s;\s*Elapsed:\s*([0-9.]+)\s*s", plain)
    if match:
        record["reported_active_seconds"], record["reported_elapsed_seconds"] = map(float, match.groups())
    if plain.startswith("Status:"):
        record["status"] = plain.partition(":")[2].strip()
    if plain == "State: running" and record.get("first_running_observed_seconds") is None:
        record["first_running_observed_seconds"] = elapsed
    if "Time limit reached" in plain:
        record["time_limit_reached"] = True
    terminal = re.match(r"^(optimal|feasible):\s+utility\s+(" + NUMBER + r")", plain)
    score = re.search(r"Best score:\s*(" + NUMBER + r")", plain)
    bound = re.search(r"Upper bound:\s*(" + NUMBER + r")", plain)
    if terminal:
        record["status"] = terminal.group(1)
        if terminal.group(1) == "optimal" and record["proof_observed_seconds"] is None:
            record["proof_observed_seconds"] = elapsed
    if score or terminal:
        value = float(score.group(1) if score else terminal.group(2))
        record["objective"] = value
        if record["first_feasible_observed_seconds"] is None:
            record["first_feasible_observed_seconds"] = elapsed
        for target in record["targets"]:
            if value >= target and str(target) not in record["target_observed_seconds"]:
                record["target_observed_seconds"][str(target)] = elapsed
    if bound:
        record["upper_bound"] = float(bound.group(1))
    if score or bound or terminal:
        record["progress"].append({"observed_seconds": elapsed, "objective": record["objective"],
                                   "upper_bound": record["upper_bound"]})


def finish_record(record):
    record["proof_censored"] = record["status"] not in {"optimal", "infeasible"}
    record["target_outcomes"] = {
        str(target): "reached" if str(target) in record["target_observed_seconds"] else (
            "proved_unreachable" if record["status"] == "infeasible" or (
                record["status"] == "optimal" and record["objective"] is not None and record["objective"] < target)
            else "censored") for target in record["targets"]
    }
    record["target_censored"] = {target: outcome == "censored" for target, outcome in record["target_outcomes"].items()}
    expected, objective = record.get("known_optimum"), record["objective"]
    if expected is not None and (record["status"] == "infeasible" or objective is not None and (
            objective > expected or record["status"] == "optimal" and objective != expected)):
        record["validation_error"] = "Result contradicts the supplied known optimum"
    bound = record.get("upper_bound")
    if bound is not None and objective is not None and bound < objective:
        record["validation_error"] = "Reported upper bound is below the feasible objective"
    if bound is not None and expected is not None and bound < expected:
        record["validation_error"] = "Reported upper bound contradicts the supplied known optimum"
    cooperative = (record.get("metadata") or {}).get("cooperative") or {}
    sharing = cooperative.get("sharing") or {}
    keys = TRIAL_IMPORT_KEYS if record.get("stage") else IMPORT_KEYS
    def count(values, key):
        value = values.get(key)
        return value if type(value) is int and value >= 0 else None
    def telemetry(values):
        values = values if isinstance(values, dict) else {}
        result = {key: count(values, key) for key in keys}
        rejected = [count(values, key) for key in ("rejected", "rejected_envelopes")]
        result["rejected"] = sum(rejected) if all(value is not None for value in rejected) else None
        return result
    aggregate = telemetry(sharing)
    record["native_imports"] = {key: aggregate[key] for key in keys}
    record["sharing_rejections"] = aggregate["rejected"]
    record["participant_imports"] = {
        name: telemetry(peer.get("sharing")) for name, peer in (cooperative.get("participants") or {}).items()
        if isinstance(peer, dict)
    }
    record["participant_health"] = {
        name: peer["health"] for name, peer in (cooperative.get("participants") or {}).items()
        if isinstance(peer, dict) and isinstance(peer.get("health"), dict)
    }
    expected_workers = record.get("workers", [])
    record["participant_health_available"] = bool(expected_workers) and all(
        name in record["participant_health"]
        and record["participant_health"][name].get("version") == 1
        and all(count(record["participant_health"][name], key) is not None
                for key in HEALTH_COUNTERS + ("attempts_total",))
        and type(record["participant_health"][name].get("unavailable")) is bool
        for name in expected_workers)
    record["sharing_telemetry_available"] = (
        bool(expected_workers) and all(value is not None for value in aggregate.values())
        and all(name in record["participant_imports"]
                and all(value is not None for value in record["participant_imports"][name].values())
                for name in expected_workers)
    )
    forbidden = {"portfolio": IMPORT_KEYS, "solutions": ("imported_bounds",),
                 "bounds": ("imported_solutions", "imported_cutoffs")}.get(record["mode"], ())
    if record.get("stage") and record["mode"] in CHANNELS:
        forbidden = set(keys) - CHANNELS[record["mode"]]
    if any((record["native_imports"].get(key) or 0) > 0 for key in forbidden):
        record["validation_error"] = "Native imports contradict the selected sharing mode"
    if record.get("stage") and record.get("terminal_state") in {"succeeded", "failed"}:
        expected_settings = {"threads": record["threads"], "seed": record["requested_seed"],
                             "time_limit": record["time_limit"], "backend": "cp_sat"}
        if record["mode"] == "single" and "presolve_seed" in record:
            expected_settings["presolve_seed"] = record["presolve_seed"]
        requested = record.get("requested_settings") or {}
        applied = (record.get("metadata") or {}).get("settings") or {}
        if record["mode"] == "single" and any(applied.get(k) is not None and applied[k] != v for k, v in
                (("threads", record["threads"]), ("random_seed", record["requested_seed"]),
                 ("presolve_seed", record.get("presolve_seed")))):
            record["validation_error"] = "Native solver settings disagree with the staged single-host trial"
        if any(requested.get(k) != v for k, v in expected_settings.items()):
            record["validation_error"] = "Worker receipt disagrees with requested trial settings"
        if record["mode"] != "single" and "presolve_seed" in record:
            for name, expected_seed in record["worker_seeds"].items():
                health = record["participant_health"].get(name, {})
                attempts = health.get("attempts", [])
                if any(a.get("seed") != expected_seed or a.get("presolve_seed") != record["presolve_seed"]
                       for a in attempts):
                    record["validation_error"] = f"Worker {name} reported different search or presolve seeds"
                if health.get("attempts_total", 0) and not attempts:
                    record["validation_error"] = f"Worker {name} has no recorded settings for its attempts"
        observed_strategy = cooperative.get("strategy")
        if record["mode"] != "single" and observed_strategy != record["mode"]:
            record["validation_error"] = f"Worker reported strategy {observed_strategy!r} for trial {record['mode']}"
    if record.get("stage") and record["mode"] != "single":
        record["assignment_receipts"] = {
            name: peer["sharing"]["candidate_receipts"] for name, peer in (cooperative.get("participants") or {}).items()
            if isinstance(peer, dict) and isinstance(peer.get("sharing"), dict)
            and isinstance(peer["sharing"].get("candidate_receipts"), list)
        }
        record["mechanism_counts"] = {
            key: sharing.get(key, cooperative.get(key)) for key in (
                "fact_candidates", "fact_certified", "fact_suggestions", "imported_conditional_bounds",
                "conditional_probes", "conditional_proofs", "suggestions_already_known",
                "mismatched_facts", "pool_selections",
                "work_steals", "region_leases", "released_leases", "external_region_cutoffs", "region_cutoff_restarts",
                "native_trail_bounds_applied", "native_trail_bounds_cross_worker",
                "linear_trail_bounds_applied", "linear_trail_bounds_cross_worker",
                "scouts_started", "probes_started", "probes_refuted", "probes_solved",
                "probes_feasible", "probes_inconclusive")
        }
    record["worker_active_seconds"] = (record["reported_active_seconds"] if record["mode"] == "single"
                                       else cooperative.get("worker_active_seconds"))
    record["too_fast_for_performance"] = (not record["proof_censored"]
                                           and record["reported_active_seconds"] is not None
                                           and record["reported_active_seconds"] < 5)


def prepare_model(spec, folder, use_hint):
    """Freeze identical inputs for every comparison; never alter their sources."""
    source = pathlib.Path(spec["path"]).expanduser().resolve() if "path" in spec else None
    if spec.get("generator") == "production":
        from benchmarks.models import production
        document, _witness = production()
    elif spec.get("generator") == "published_schedule":
        from benchmarks.published_schedule import benchmark_model
        document = benchmark_model(spec["name"])
    elif spec.get("generator"):
        raise ValueError("Unknown benchmark generator")
    elif source is None or not source.is_file():
        raise ValueError(f"Missing model: {source}")
    elif spec.get("format") == "wayfinder" or source.suffix == ".echo":
        executable = ROOT / "bin" / ("wayfinder" if spec.get("format") == "wayfinder" else "echo")
        completed = subprocess.run([str(executable), str(source)], capture_output=True, text=True, check=True)
        document = json.loads(completed.stdout)
    else:
        document = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or "event_dictionary" not in document:
        raise ValueError("Benchmark input must be an ORCAS scheduling model")
    had_hint = isinstance(document.get("solution"), dict) and "event_timeline" in document["solution"]
    if not use_hint:
        document.pop("solution", None)
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    path = folder / (spec["name"] + ".input.json")
    path.write_text(encoded, encoding="utf-8")
    return {**spec, "prepared_model": str(path), "sha256": hashlib.sha256(encoded.encode()).hexdigest(),
            "input_hint_present": had_hint, "submitted_hint": had_hint and use_hint}


def selected_specs(args):
    if getattr(args, "stage", None):
        return trials.specifications(ROOT, args)
    if args.suite:
        specs = json.loads((ROOT / "benchmarks/suite.json").read_text(encoding="utf-8"))["cases"]
        if args.cases:
            missing = set(args.cases) - {spec["name"] for spec in specs}
            if missing:
                raise ValueError("Unknown suite cases: " + ", ".join(sorted(missing)))
            specs = [spec for spec in specs if spec["name"] in args.cases]
        return [{**spec, **({"path": str(ROOT / spec["path"])} if "path" in spec else {})} for spec in specs]
    return [{"name": "custom", "path": str(args.model), "targets": args.targets or [], "optimum": args.optimum}]


def run_waves(workers, modes, supervisor, generator):
    waves = [[("single", worker) for worker in workers]] + [[(mode, supervisor)] for mode in modes]
    generator.shuffle(waves)
    return waves


def performance_issue(item):
    if any(item.get(key) for key in ("validation_error", "result_read_error", "report_read_error", "log_read_error", "interrupted", "resumed")):
        return "run or validation error"
    normal_timeout = item.get("time_limit_reached") and item.get("status") == "unknown"
    if item.get("returncode", 0) != 0 and not normal_timeout:
        return "client failed"
    if item.get("connection_losses", 0):
        return "monitoring interrupted; observed timing includes an outage"
    if item["mode"] != "single":
        if not item.get("sharing_telemetry_available"):
            return "sharing telemetry unavailable"
        if item.get("sharing_rejections"):
            return "sharing rejected data"
        if not item.get("participant_health_available"):
            return "participant health telemetry unavailable"
        for health in item.get("participant_health", {}).values():
            if health.get("unavailable") or any(health.get(key, 0) for key in HEALTH_COUNTERS):
                return "participant communication or search was interrupted"
            if not health.get("attempts_total"):
                return "a selected participant did not start"
    return None


def hit_pair(baseline, shared):
    return "both" if baseline and shared else "baseline_only" if baseline else "shared_only" if shared else "neither"


def target_outcome(item, target):
    if target in item.get("target_observed_seconds", {}):
        return "reached"
    if item.get("status") == "infeasible" or (item.get("status") == "optimal"
            and item.get("objective") is not None and item["objective"] < float(target)):
        return "proved_unreachable"
    return "censored"


def budget_complete(item):
    """A proof can be carried forward; an early feasible stop cannot."""
    if item.get("status") in {"optimal", "infeasible"} or item.get("time_limit_reached"):
        return True
    limit, active = item.get("time_limit"), item.get("reported_active_seconds")
    return limit is not None and active is not None and active >= limit


def ratio_resolution_issue(baseline, shared, before, after):
    # Five seconds is a conservative reporting guard, not an exclusion of outcomes.
    if (baseline.get("too_fast_for_performance") or shared.get("too_fast_for_performance")
            or before is not None and before < 5 or after is not None and after < 5):
        return "short timing is sensitive to startup and polling; outcomes retained"
    return None


def wall_checkpoints(item):
    """Saved client observations at fixed wall times, never extrapolate an unproved stop."""
    limit = item.get("time_limit")
    if limit is None:
        return {}
    points = sorted({point for point in (60, 300, 600, limit) if point <= limit})
    result = {}
    for point in points:
        proof = item.get("proof_observed_seconds")
        proved = item.get("status") == "optimal" and proof is not None and proof <= point
        observed = proved or item.get("wall_elapsed_seconds", 0) >= point
        eligible = [entry for entry in item.get("progress", []) if entry["observed_seconds"] <= point]
        latest = eligible[-1] if eligible else {}
        result[str(point)] = {
            "observed": observed, "proved": proved,
            "objective": (item.get("objective") if proved else latest.get("objective")) if observed else None,
            "upper_bound": (item.get("objective") if proved else latest.get("upper_bound")) if observed else None}
    return result


def capped_proof_seconds(item):
    """Restricted active time. A censored full-budget run contributes its limit."""
    limit = item.get("time_limit")
    if not limit or not budget_complete(item):
        return None
    if item.get("status") in {"optimal", "infeasible"}:
        active = item.get("reported_active_seconds")
        return min(limit, active) if active is not None else None
    return limit


def comparisons(records):
    """Never turn a timeout or an objective ratio into a proof-time speedup."""
    groups = {}
    for item in records:
        key = (item["model"], item["seed"], item.get("model_sha256"), item.get("threads"),
               item.get("time_limit"), item.get("repeat", 1))
        groups.setdefault(key, []).append(item)
    pairs = []
    for (model, seed, model_hash, threads, limit, repeat), items in groups.items():
        for shared in (item for item in items if item["mode"] in SHARING_MODES
                       or item.get("stage") and item["mode"] == "portfolio"):
            controls = {"single", "portfolio"} - {shared["mode"]}
            if shared.get("stage"):
                controls.update(trials.CONTRASTS.get(shared["mode"], {}))
            for baseline in sorted((item for item in items if item["mode"] in controls),
                                   key=lambda item: item["mode"] != "portfolio"):
                times = (baseline.get("proof_observed_seconds"), shared.get("proof_observed_seconds"))
                issue = performance_issue(baseline) or performance_issue(shared)
                if shared.get("stage"):
                    peer_seeds = shared.get("worker_seeds", {})
                    baseline_seeds = baseline.get("worker_seeds", {})
                    if (baseline.get("presolve_seed") != shared.get("presolve_seed") or not baseline_seeds
                            or any(peer_seeds.get(w) != v for w, v in baseline_seeds.items())):
                        issue = "participant seeds differ between paired arms"
                baseline_proved = baseline.get("status") in {"optimal", "infeasible"}
                shared_proved = shared.get("status") in {"optimal", "infeasible"}
                matching_proofs = (baseline_proved and shared_proved
                                   and baseline.get("status") == shared.get("status")
                                   and baseline.get("objective") == shared.get("objective"))
                resolution = ratio_resolution_issue(baseline, shared, *times)
                ratio_valid = (issue is None and matching_proofs and resolution is None
                               and all(value is not None and value > 0 for value in times))
                targets = {}
                target_results = {}
                all_targets = ({str(value) for item in (baseline, shared) for value in item.get("targets", [])}
                               | set(baseline.get("target_observed_seconds", {})) | set(shared.get("target_observed_seconds", {})))
                for target in sorted(all_targets, key=float):
                    before, after = (item.get("target_observed_seconds", {}).get(target) for item in (baseline, shared))
                    target_resolution = ratio_resolution_issue(baseline, shared, before, after)
                    targets[target] = (before / after if issue is None and target_resolution is None
                                       and before is not None and after is not None and after > 0 else None)
                    target_results[target] = {
                        "outcome": hit_pair(before is not None, after is not None),
                        "baseline": target_outcome(baseline, target), "shared": target_outcome(shared, target),
                        "baseline_observed_seconds": before, "shared_observed_seconds": after,
                        "timing_note": target_resolution}
                before, after = baseline.get("objective"), shared.get("objective")
                before_bound, after_bound = baseline.get("upper_bound"), shared.get("upper_bound")
                fixed_budget_valid = issue is None and budget_complete(baseline) and budget_complete(shared)
                budget = {"available": fixed_budget_valid,
                          "baseline_status": baseline.get("status"), "shared_status": shared.get("status"),
                          "baseline_objective": before, "shared_objective": after,
                          "baseline_upper_bound": before_bound, "shared_upper_bound": after_bound,
                          "incumbents": hit_pair(before is not None, after is not None),
                          "objective_difference": after - before if fixed_budget_valid and before is not None and after is not None else None,
                          "upper_bound_difference": after_bound - before_bound if fixed_budget_valid and before_bound is not None and after_bound is not None else None}
                capped = (capped_proof_seconds(baseline), capped_proof_seconds(shared))
                budget["capped_proof_active_seconds_saved"] = (
                    capped[0] - capped[1] if fixed_budget_valid and None not in capped else None)
                checkpoint_pairs = {}
                baseline_points, shared_points = wall_checkpoints(baseline), wall_checkpoints(shared)
                for point in baseline_points.keys() & shared_points.keys():
                    first, second = baseline_points[point], shared_points[point]
                    usable = issue is None and first["observed"] and second["observed"]
                    checkpoint_pairs[point] = {"available": usable, "baseline": first, "shared": second,
                        **{field + "_difference": second[field] - first[field] if usable and first[field] is not None and second[field] is not None else None
                           for field in ("objective", "upper_bound")}}
                pairs.append({"model": model, "seed": seed, "repeat": repeat, "mode": shared["mode"],
                              "model_sha256": model_hash, "threads": threads, "time_limit": limit,
                              "baseline": baseline["mode"],
                              "interpretation": trials.CONTRASTS.get(shared["mode"], {}).get(baseline["mode"],
                                  "effect of coordination at equal worker resources" if baseline["mode"] == "portfolio"
                                  else "additional-computer comparison"),
                              "worker": baseline["worker"], "valid_pair": issue is None,
                              "paired_proofs_complete": issue is None and matching_proofs,
                              "proof_outcome": hit_pair(baseline_proved, shared_proved),
                              "baseline_proof_observed_seconds": times[0], "shared_proof_observed_seconds": times[1],
                              "exclusion": issue, "proof_timing_note": resolution,
                              "observed_proof_speedup": times[0] / times[1] if ratio_valid else None,
                              "observed_target_speedups": targets, "target_outcomes": target_results,
                              "fixed_budget": budget,
                              "wall_checkpoints": checkpoint_pairs,
                              "native_imports_observed": (sum(shared.get("native_imports", {}).values()) > 0
                                                          if shared.get("sharing_telemetry_available") else None)})
    return pairs


def repeated_comparisons(pairs):
    groups = {}
    for pair in pairs:
        key = tuple(pair.get(field) for field in ("model", "model_sha256", "threads", "time_limit", "mode", "baseline", "worker"))
        groups.setdefault(key, []).append(pair)
    result = []
    for key, samples in groups.items():
        valid_samples = [sample for sample in samples if sample["valid_pair"]]
        outcomes = ("both", "baseline_only", "shared_only", "neither")
        ratios = [sample["observed_proof_speedup"] for sample in samples if sample["observed_proof_speedup"] is not None]
        targets = sorted({target for sample in samples for target in sample["observed_target_speedups"]}, key=float)
        budget_samples = [sample["fixed_budget"] for sample in valid_samples if sample["fixed_budget"]["available"]]
        capped = [s["capped_proof_active_seconds_saved"] for s in budget_samples
                  if s.get("capped_proof_active_seconds_saved") is not None]
        result.append({**dict(zip(("model", "model_sha256", "threads", "time_limit", "mode", "baseline", "worker"), key)),
                       "capped_proof_pairs": len(capped),
                       "mean_capped_proof_active_seconds_saved": statistics.mean(capped) if capped else None,
                       "seeds": [sample["seed"] for sample in samples], "pairs": len(samples),
                       "valid_pairs": len(valid_samples), "excluded_pairs": len(samples) - len(valid_samples),
                       "proof_outcomes": {outcome: sum(sample["proof_outcome"] == outcome for sample in valid_samples) for outcome in outcomes},
                       "completed_proof_pairs": sum(sample["paired_proofs_complete"] for sample in valid_samples),
                       "proof_ratio_pairs": len(ratios),
                       "median_completed_proof_ratio": statistics.median(ratios) if len(ratios) >= 2 else None,
                       "zero_import_pairs": sum(sample["native_imports_observed"] is False for sample in valid_samples),
                       "fixed_budget": {"pairs": len(budget_samples),
                           "incumbent_outcomes": {outcome: sum(sample["incumbents"] == outcome for sample in budget_samples) for outcome in outcomes},
                           "upper_bound_comparison": {label: sum(sample["upper_bound_difference"] is not None and predicate(sample["upper_bound_difference"])
                                                                 for sample in budget_samples)
                                                      for label, predicate in (("shared_tighter", lambda value: value < 0),
                                                                               ("equal", lambda value: value == 0),
                                                                               ("baseline_tighter", lambda value: value > 0))},
                           "objective_comparison": {label: sum(sample["objective_difference"] is not None and predicate(sample["objective_difference"])
                                                               for sample in budget_samples)
                                                    for label, predicate in (("shared_better", lambda value: value > 0),
                                                                             ("equal", lambda value: value == 0),
                                                                             ("baseline_better", lambda value: value < 0))}},
                       "target_pairs": {target: {
                           "outcomes": {outcome: sum(sample["target_outcomes"].get(target, {}).get("outcome") == outcome
                                                     for sample in valid_samples) for outcome in outcomes},
                           "valid_pairs": sum(target in sample["target_outcomes"] for sample in valid_samples),
                           "completed": sum(sample["observed_target_speedups"].get(target) is not None for sample in samples),
                           "median_completed_ratio": statistics.median(values) if len(values := [
                               sample["observed_target_speedups"][target] for sample in samples
                               if sample["observed_target_speedups"].get(target) is not None]) >= 2 else None
                       } for target in targets}})
    return result


def fastest_solo_proofs(pairs, worker_count):
    """A conservative, same-block comparison when both solo proof times exist."""
    blocks = {}
    for p in pairs:
        if p["baseline"] == "single":
            key = (p["model"], p["seed"], p["repeat"], p["mode"])
            blocks.setdefault(key, []).append(p)
    result = []
    for (model, seed, repeat, mode), samples in blocks.items():
        if len({p["worker"] for p in samples}) != worker_count:
            continue
        complete = all(p["observed_proof_speedup"] is not None for p in samples)
        fastest = min(samples, key=lambda p: p["baseline_proof_observed_seconds"]) if complete else None
        result.append({"model": model, "seed": seed, "repeat": repeat, "mode": mode,
                       "fastest_solo": fastest["worker"] if fastest else None,
                       "observed_proof_ratio": fastest["observed_proof_speedup"] if fastest else None})
    return result


def warmup_comparisons(records):
    """Describe matched initial/repeat sensitivity without assigning a cause."""
    groups = {}
    for item in records:
        if item["mode"] != "single" or not item.get("warmup_repeat"):
            continue
        key = tuple(item.get(field) for field in ("model", "model_sha256", "worker", "threads", "seed", "time_limit"))
        groups.setdefault(key, []).append(item)
    comparisons = []
    for key, items in groups.items():
        ordered = sorted(items, key=lambda item: item["warmup_repeat"])
        initial = next((item for item in ordered if item["warmup_repeat"] == 1), None)
        runs = []
        for item in ordered:
            wall, active = item.get("wall_elapsed_seconds"), item.get("reported_active_seconds")
            deltas = {}
            if initial is not None and item["warmup_repeat"] > 1:
                for field in ("wall_elapsed_seconds", "reported_active_seconds", "first_running_observed_seconds",
                              "first_feasible_observed_seconds", "objective", "upper_bound"):
                    before, after = initial.get(field), item.get(field)
                    deltas[field] = after - before if before is not None and after is not None else None
            runs.append({"case_number": item["case_number"], "repeat": item["warmup_repeat"],
                         "status": item.get("status"), "objective": item.get("objective"), "upper_bound": item.get("upper_bound"),
                         "active_seconds": active, "wall_seconds": wall,
                         "non_active_wall_seconds": wall - active if wall is not None and active is not None else None,
                         "first_running_observed_seconds": item.get("first_running_observed_seconds"),
                         "first_feasible_observed_seconds": item.get("first_feasible_observed_seconds"),
                         "target_observed_seconds": item.get("target_observed_seconds", {}),
                         "target_outcomes": item.get("target_outcomes", {}),
                         "difference_from_initial": deltas, "measurement_issue": performance_issue(item)})
        comparisons.append({**dict(zip(("model", "model_sha256", "worker", "threads", "seed", "time_limit"), key)),
                            "initial_available": initial is not None, "runs": runs})
    return comparisons


def write_summary(report, folder):
    for item in report["cases"]:
        item["wall_checkpoints"] = wall_checkpoints(item)
    report["comparisons"] = comparisons(report["cases"])
    report["repeated_comparisons"] = repeated_comparisons(report["comparisons"])
    report["warmup_comparisons"] = warmup_comparisons(report.get("warmups", []))
    if report.get("configuration", {}).get("stage"):
        report["fastest_solo_proofs"] = fastest_solo_proofs(report["comparisons"], 2)
    atomic_json(folder / "results.json", report)
    lines = ["ORCAS cooperative benchmark", "",
             "Observed times include polling and communication. Timeouts are censored, not completed proofs.",
             "Modes: portfolio = none; solutions = schedules/cutoffs; bounds = proof bounds; shared = both.",
             "Primary evidence is sharing versus portfolio with identical computers and per-worker seeds.",
             "Single-worker comparisons include extra computing resources. A few instances do not establish general speedup.",
             "Comparisons exclude invalid runs, outages and missing sharing/participant-health telemetry.",
             "Zero-import runs and censored outcomes remain in valid-pair counts; short runs retain outcomes but no precise timing ratio.", ""]
    if report.get("configuration", {}).get("stage"):
        lines[3:4] = ["Modes used in this stage:"] + [
            f"  {mode}: {MODE_DESCRIPTIONS[mode]}" for mode in report.get("modes", [])]
    if report.get("configuration", {}).get("stage"):
        selected = [row for row in report["repeated_comparisons"] if row["baseline"] == "portfolio"]
        if selected:
            lines += ["", "Two-host policy versus independent two-host portfolio.",
                      "Score W/T/L is the number of better/equal/worse final scores when both found a schedule.",
                      "Proof seconds saved is the mean active-time difference capped at the common budget.",
                      "Proof counts include timeouts. A single screening block is exploratory.", ""]
            compact = [["MODEL", "POLICY", "VALID", "PROOFS policy/control", "SCORE W/T/L", "PROOF SEC SAVED"]]
            for row in selected:
                outcomes = row["proof_outcomes"]
                quality = row["fixed_budget"]["objective_comparison"]
                delta = row["mean_capped_proof_active_seconds_saved"]
                compact.append([row["model"], row["mode"], f"{row['valid_pairs']}/{row['pairs']}",
                                f"{outcomes['both'] + outcomes['shared_only']}/{outcomes['both'] + outcomes['baseline_only']}",
                                f"{quality['shared_better']}/{quality['equal']}/{quality['baseline_better']}",
                                "-" if delta is None else f"{delta:+.1f}"])
            widths = [max(len(r[i]) for r in compact) for i in range(len(compact[0]))]
            lines.extend("  ".join(v.ljust(width) for v, width in zip(r, widths)).rstrip() for r in compact)
            lines += ["", "All runs", ""]
        for measured in report.get("fastest_solo_proofs", []):
            if measured["observed_proof_ratio"] is not None:
                lines.append(f"{measured['model']} seed {measured['seed']} repeat {measured['repeat']}: "
                             f"{measured['mode']} {measured['observed_proof_ratio']:.2f}x vs faster solo "
                             f"({measured['fastest_solo']}) on completed proofs in this block.")
    rows = [["MODEL", "MODE", "WORKER", "SEED", "STATUS", "BEST", "UPPER", "FIRST", "PROOF", "ACTIVE", "INTERRUPTS"]]
    for item in report["cases"]:
        best = "-" if item["objective"] is None else f"{item['objective']:g}"
        bound = "-" if item["upper_bound"] is None else f"{item['upper_bound']:g}"
        proof = "censored" if item.get("proof_censored", True) else (
            f"{item['proof_observed_seconds']:.2f}s" if item.get("proof_observed_seconds") is not None else "unavailable")
        active = "-" if item["reported_active_seconds"] is None else f"{item['reported_active_seconds']:.2f}s"
        first = "-" if item["first_feasible_observed_seconds"] is None else f"{item['first_feasible_observed_seconds']:.2f}s"
        rows.append([item["model"], item["mode"], item["worker"], str(item["seed"]), str(item["status"] or "unknown"), best, bound, first,
                     proof, active, str(item.get("connection_losses", 0))])
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines.extend("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip() for row in rows)
    lines += ["", "Per-worker native imports: solutions / cutoffs / bounds / rejected. '-' means unavailable."]
    for item in report["cases"]:
        if item["mode"] == "single":
            continue
        workers = item.get("participant_imports", {})
        for name in item.get("workers", [item["worker"]]):
            counters = workers.get(name, {})
            values = [str(counters[key]) if counters.get(key) is not None else "-"
                      for key in ("imported_solutions", "imported_cutoffs", "imported_bounds", "rejected")]
            lines.append(f"{item['model']} {item['mode']} seed {item['seed']} {name}: " + " / ".join(values))
    if report.get("configuration", {}).get("stage"):
        lines += ["", "Mechanism counters. A missing count is unavailable."]
        for item in report["cases"]:
            seeds = ", ".join(f"{w}={v}" for w, v in item["worker_seeds"].items())
            counters = {**item.get("native_imports", {}), **item.get("mechanism_counts", {})}
            data = " ".join(f"{k}={v}" for k, v in counters.items() if v is not None)
            lines.append(f"Case {item['case_number']:03d} {item['mode']} repeat {item['repeat']}, seeds {seeds}. {data}")
            if item["mode"] in {"cutoff", "solutions", "bounds", "domains", "clauses"}:
                channel = {"cutoff": "imported_cutoffs", "solutions": "imported_solutions",
                           "bounds": "imported_bounds", "domains": "imported_variable_bounds",
                           "clauses": "imported_clauses"}[item["mode"]]
                if counters.get(channel) == 0:
                    lines.append(f"  {channel}=0 on {item['model']}. This run measures the enabled policy. "
                                 "It provides no timing evidence for using an imported item.")
            for name, receipts in item.get("assignment_receipts", {}).items():
                if receipts:
                    lines.append(f"  {name} recent assignment receipts: " + ", ".join(
                        f"{score} {action}" for score, action in receipts))
    lines += ["", "Target times are client-observed wall seconds; a dash is not a completed target."]
    for item in report["cases"]:
        targets = [f"{target}: " + (f"{item['target_observed_seconds'][str(target)]:.2f}s"
                   if str(target) in item["target_observed_seconds"] else item["target_outcomes"][str(target)])
                   for target in item.get("targets", [])]
        if targets:
            lines.append(f"{item['model']} {item['mode']} {item['worker']} seed {item['seed']}: " + "; ".join(targets))
    lines += ["", "Wall checkpoints include client startup, queuing, polling and communication; these are not active-time checkpoints.",
              "Early proved optima carry forward; an early unproved termination is unavailable beyond its observation window."]
    for item in report["cases"]:
        points = [f"{point}s: best {values['objective']}, upper {values['upper_bound']}" if values["observed"] else f"{point}s: unavailable"
                  for point, values in item["wall_checkpoints"].items()]
        if points:
            lines.append(f"{item['model']} {item['mode']} {item['worker']} seed {item['seed']}: " + "; ".join(points))
    for pair in report["comparisons"]:
        if pair["baseline"] != "portfolio":
            continue
        points = [f"{point}s: objective delta {values['objective_difference']}, upper-bound delta {values['upper_bound_difference']}"
                  if values["available"] else f"{point}s: comparison unavailable"
                  for point, values in sorted(pair["wall_checkpoints"].items(), key=lambda value: float(value[0]))]
        if points:
            lines.append(f"{pair['model']} {pair['mode']} minus portfolio seed {pair['seed']}: " + "; ".join(points))
    measured = [item for item in report["comparisons"] if item["observed_proof_speedup"] is not None]
    completed = sum(item["paired_proofs_complete"] for item in report["comparisons"])
    lines += ["", f"Completed matching proof pairs: {completed}/{len(report['comparisons'])}; timing ratios available: {len(measured)}",
              "No proof-time speedup is assigned to a pair with a timeout."]
    for item in measured:
        lines.append(f"{item['model']} seed {item['seed']}: {item['mode']} vs {item['baseline']} {item['worker']}: "
                     f"{item['observed_proof_speedup']:.2f}x observed proof-time ratio")
    lines += ["", "Repeated pairs: compare completion/target counts and end-budget outcomes before conditional timing medians.",
              "Completed-only medians can favor a mode that fails on harder seeds; they are not an overall speedup estimate.",
              "Pairs share baselines and problem instances; pair counts are not independent experiment counts."]
    for item in report["repeated_comparisons"]:
        ratio = item["median_completed_proof_ratio"]
        outcomes = item["proof_outcomes"]
        lines.append(f"{item['model']} {item['mode']} vs {item['baseline']} {item['worker']}: "
                     f"{item['valid_pairs']}/{item['pairs']} valid pairs; proofs both/shared-only/baseline-only/neither "
                     f"{outcomes['both']}/{outcomes['shared_only']}/{outcomes['baseline_only']}/{outcomes['neither']}" +
                     (f"; median {ratio:.2f}x" if ratio is not None else "; insufficient completed repeats"))
        budget = item["fixed_budget"]
        quality = budget["objective_comparison"]
        incumbents = budget["incumbent_outcomes"]
        lines.append(f"  End budget ({budget['pairs']} pairs): objective shared-better/equal/baseline-better "
                     f"{quality['shared_better']}/{quality['equal']}/{quality['baseline_better']}; "
                     f"incumbent only shared/baseline/neither {incumbents['shared_only']}/{incumbents['baseline_only']}/{incumbents['neither']}")
        bounds = budget["upper_bound_comparison"]
        lines.append(f"  End-budget bounds shared-tighter/equal/baseline-tighter: "
                     f"{bounds['shared_tighter']}/{bounds['equal']}/{bounds['baseline_tighter']}")
        if report.get("configuration", {}).get("stage") and item["mean_capped_proof_active_seconds_saved"] is not None:
            lines.append(f"  Mean capped proof seconds saved: {item['mean_capped_proof_active_seconds_saved']:+.1f} "
                         f"over {item['capped_proof_pairs']} pairs. Full-budget timeouts contribute the budget.")
        for target, results in item["target_pairs"].items():
            hits = results["outcomes"]
            lines.append(f"  Target {target} ({results['valid_pairs']} pairs): both/shared-only/baseline-only/neither "
                         f"{hits['both']}/{hits['shared_only']}/{hits['baseline_only']}/{hits['neither']}")
    if any(item.get("too_fast_for_performance") for item in report["cases"]):
        lines += ["", "Short runs remain in all outcome counts. Ratios under the 5-second reporting guard are withheld because startup/polling can dominate."]
    if any(item.get("sharing_rejections", 0) for item in report["cases"]):
        lines += ["", "Sharing rejected data in at least one run. Investigate its log and metadata before drawing performance conclusions."]
    if any(item["mode"] in SHARING_MODES and item.get("sharing_telemetry_available")
           and not sum(item.get("native_imports", {}).values()) for item in report["cases"]):
        lines += ["", "Zero-import runs remain in effectiveness comparisons: they measure enabling a sharing policy when no imports occur.",
                  "Import counts alone do not establish that sharing caused a speedup."]
    if any(item["mode"] != "single" and not item.get("sharing_telemetry_available") for item in report["cases"]):
        lines += ["", "Some runs lack complete sharing telemetry. Missing counters are not zero imports."]
    if any(item["mode"] != "single" and not item.get("participant_health_available") for item in report["cases"]):
        lines += ["", "Some runs lack durable participant-health telemetry; their peer outages/restarts cannot be excluded."]
    if report.get("warmups"):
        lines += ["", "Single-worker initial/repeat warmups use identical per-host budget/input/seed/threads; shared warmup is measured separately. No cache flushing:"]
        for item in report["warmups"]:
            lines.append(f"Case {item['case_number']:03d} {item['model']} {item['mode']} {item['worker']}: "
                         f"status {item['status']}; best {item['objective']}; upper {item['upper_bound']}; "
                         f"active {item.get('reported_active_seconds')}s; wall {item.get('wall_elapsed_seconds')}s; "
                         f"imports {item.get('native_imports')}; interruptions {item.get('connection_losses', 0)}")
        lines.append("Warmup progress, targets and per-worker counters are retained in results.json; warmups are excluded from paired ratios.")
        for comparison in report["warmup_comparisons"]:
            lines.append(f"{comparison['model']} {comparison['worker']} initial/repeat measurements:")
            for item in comparison["runs"]:
                lines.append(f"  Repeat {item['repeat']}: wall {item['wall_seconds']}s; active {item['active_seconds']}s; "
                             f"wall minus active {item['non_active_wall_seconds']}s; first running {item['first_running_observed_seconds']}s; "
                             f"first answer {item['first_feasible_observed_seconds']}s; best {item['objective']}; upper {item['upper_bound']}")
                targets = [f"{target}: {item['target_observed_seconds'].get(target, outcome)}"
                           for target, outcome in item["target_outcomes"].items()]
                if targets:
                    lines.append("    Targets (observed seconds or outcome): " + "; ".join(targets))
                if item["difference_from_initial"]:
                    lines.append("    Repeat minus initial: " + "; ".join(
                        f"{field}={value}" for field, value in item["difference_from_initial"].items()))
                if item["measurement_issue"]:
                    lines.append("    Measurement issue: " + item["measurement_issue"])
        lines.append("First-running time includes client startup, queuing and polling. Wall minus active includes startup/queue/monitoring/teardown; it is not pure startup time.")
        lines.append("Initial/repeat differences do not isolate cache effects or establish thermal stability; missing targets remain censored.")
    exclusions = [(item, performance_issue(item)) for item in report["cases"]]
    if any(reason for _item, reason in exclusions):
        lines += ["", "Runs retained in the raw results but excluded from performance comparisons:"]
        for item, reason in exclusions:
            if reason:
                lines.append(f"{item['model']} {item['mode']} {item['worker']} seed {item['seed']}: {reason}")
    if report.get("skipped_cases"):
        lines += ["", "Screen arms skipped after the solo qualification:"]
        for number, skipped in report["skipped_cases"].items():
            lines.append(f"  {number} {skipped['model']} {skipped['mode']} — {skipped['reason']}")
    temporary = folder / "summary.txt.tmp"
    temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
    temporary.replace(folder / "summary.txt")


def result_folder(value):
    path = value.expanduser().resolve()
    return path.parent if path.is_file() else path


def reanalyze(folder):
    report = json.loads((folder / "results.json").read_text(encoding="utf-8"))
    for record in report.get("cases", []) + report.get("warmups", []):
        path = folder / record["log"]
        if path.is_file():
            record["connection_losses"] = 0
            record["monitoring_recoveries"] = 0
            for line in path.read_text(encoding="utf-8").splitlines():
                monitoring_event(record, line)
        else:
            record["log_read_error"] = "Original log is unavailable; interruption count cannot be verified"
        read_terminal_report(record, folder)
        finish_record(record)
    report["reanalyzed"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    write_summary(report, folder)
    print(f"Reanalyzed {len(report['cases'])} runs without submitting work. Results: {folder / 'summary.txt'}")
    return 0


def make_plan(args, specifications):
    if getattr(args, "stage", None):
        return trials.plan(args, specifications)
    plan = []
    number = 0
    def add_wave(spec, jobs, seed, limit, warmup=False, **metadata):
        nonlocal number
        wave = []
        for mode, worker in jobs:
            number += 1
            wave.append({"number": number, "model": spec["name"], "mode": mode, "worker": worker,
                         "seed": seed, "time_limit": limit, "warmup": warmup, **metadata})
        plan.append(wave)
    supervisor = args.supervisor or args.workers[0]
    if args.warmup_seconds:
        first = specifications[0]
        for repeat in range(1, args.warmup_repeats + 1):
            add_wave(first, [("single", worker) for worker in args.workers], args.seeds[0], args.warmup_seconds,
                     True, warmup_repeat=repeat)
        add_wave(first, [("shared", supervisor)], args.seeds[0], args.warmup_seconds, True)
    generator = random.Random(args.order_seed)
    blocks = [(spec, seed) for spec in specifications for seed in args.seeds]
    generator.shuffle(blocks)
    for block, (spec, seed) in enumerate(blocks, 1):
        for position, jobs in enumerate(run_waves(args.workers, args.modes, supervisor, generator), 1):
            add_wave(spec, jobs, seed, args.time_limit, block=block, wave_position=position)
    return plan


def put_record(report, record):
    key = "warmups" if record.get("warmup") else "cases"
    records = report.setdefault(key, [])
    records[:] = [item for item in records if item.get("case_number") != record["case_number"]]
    records.append(record)
    records.sort(key=lambda item: item["case_number"])


def restore_records(report, folder):
    for wave in report["plan"]:
        for case in wave:
            path = folder / f"case_{case['number']:03d}.state.json"
            if not path.exists():
                continue
            record = json.loads(path.read_text(encoding="utf-8"))
            if not record.get("completed"):
                if record.get("client_pid") and record.get("client_token") == process_token(record["client_pid"]):
                    raise ValueError(f"Case {case['number']} still has a running client; stop that benchmark client before resuming")
                report_path = folder / record["report"]
                if not report_path.is_file():
                    raise ValueError(f"Case {case['number']} has no worker receipt. Its submission may have succeeded. "
                                     "Inspect orcas-remote list --all and reconcile that case; no work was resubmitted")
                receipt = json.loads(report_path.read_text(encoding="utf-8"))
                result_command(argparse.Namespace(server=report["configuration"].get("server")), receipt,
                               case["worker"], case["mode"], folder / f"case_{case['number']:03d}.result.json")
                output = folder / f"case_{case['number']:03d}.result.json"
                job = receipt.get("job", {})
                terminal = job.get("state") in {"succeeded", "failed", "cancelled"}
                if terminal and (output.exists() or job.get("outcome") not in {"feasible", "optimal"}):
                    read_terminal_report(record, folder)
                    record.update(completed=True, interrupted=False, resumed=True,
                                  returncode=0 if job.get("state") == "succeeded" else 1)
                    if output.exists():
                        solution = json.loads(output.read_text(encoding="utf-8"))["solution"]
                        check_schedule(record, solution)
                        record.update(status=solution["status"], objective=solution["objective"],
                                      upper_bound=solution.get("best_bound"), result=output.name)
                    finish_record(record)
                    atomic_json(path, record)
            finish_record(record)
            put_record(report, record)


def verify_resume_revision(report):
    checked = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    current = checked.stdout.strip() if checked.returncode == 0 else None
    original = report.get("revision")
    if not original or not current or current != original:
        raise ValueError("Cannot resume across different or unverifiable Git revisions. "
                         "Use --reanalyze for existing measurements, or prepare a new benchmark plan")


def execute_wave(args, wave, specifications, folder, report):
    control = RunControl()
    records = {item["case_number"]: item for item in report["cases"] + report.get("warmups", [])}
    pending = [case for case in wave if not records.get(case["number"], {}).get("completed")]
    if not pending:
        return [], False
    completed = []
    errors = []
    with ThreadPoolExecutor(max_workers=len(pending)) as pool:
        futures = {}
        for case in pending:
            options = copy.copy(args)
            options.time_limit = case["time_limit"]
            future = pool.submit(run_case, options, specifications[case["model"]], case["mode"], case["worker"],
                                 case["seed"], folder, case["number"], control, len(pending) > 1,
                                 case["warmup"], records.get(case["number"]), case)
            futures[future] = case
        observed = set()
        def consume(future):
            observed.add(future)
            try:
                record = future.result()
            except (OSError, ValueError, TypeError) as error:
                errors.append(f"Case {futures[future]['number']}: {error}")
                return
            completed.append(record)
            put_record(report, record)
            write_summary(report, folder)
        try:
            for future in as_completed(futures):
                consume(future)
        except KeyboardInterrupt:
            control.detach()
            for future in futures:
                if future not in observed:
                    consume(future)
    if errors:
        raise ValueError("; ".join(errors))
    return completed, control.interrupted.is_set()


def case_error(record):
    if any(record.get(key) for key in ("validation_error", "result_read_error", "report_read_error", "sharing_rejections")):
        return "validation or telemetry error"
    normal_timeout = record.get("time_limit_reached") and record.get("status") == "unknown"
    if record.get("returncode", 0) != 0 and not normal_timeout:
        return "client or solve failed"
    if record["mode"] != "single" and not record.get("sharing_telemetry_available"):
        return "sharing telemetry unavailable"
    if record["mode"] != "single" and not record.get("participant_health_available"):
        return "participant health telemetry unavailable; update all workers before continuing"
    return None


def run_plan(args, report, folder):
    specifications = {spec["name"]: spec for spec in report["models"]}
    for spec in specifications.values():
        prepared = folder / pathlib.Path(spec["prepared_model"]).name
        if hashlib.sha256(prepared.read_bytes()).hexdigest() != spec["sha256"]:
            raise ValueError(f"Frozen input changed: {prepared.name}")
        spec["prepared_model"] = str(prepared)
    plan = report["plan"]
    total = sum(len(wave) for wave in plan)
    budget = sum(max(case["time_limit"] for case in wave) for wave in plan)
    warmups = sum(case["warmup"] for wave in plan for case in wave)
    print(f"Results: {folder}\n{total - warmups} comparison runs and {warmups} measured warmup runs in {len(plan)} waves.")
    print(f"Maximum active wall budget: {budget / 3600:.2f} hours plus queuing, startup and communication.")
    if getattr(args, "stage", None):
        print(f"Stage {args.stage}. Each host requests {args.threads} CP-SAT threads. "
              f"Maximum total host time {budget * 2 / 3600:.2f} host-hours across both computers.")
        print("A wave is one simultaneous batch. The next batch waits until both computers finish.")
    print("Single-worker baselines run together on separate computers. Each cooperative run has its own wave.")
    print("Primary comparison: each sharing mode versus the matched two-computer portfolio. Singles provide context.")
    print("Model/solver-seed blocks and waves use a frozen randomized order; randomness does not guarantee position balance.")
    print("Keep these workers free of unrelated solves. Warmups measure initial/repeat sensitivity; caches are not flushed.")
    for wave_number, wave in enumerate(plan, 1):
        cases = "; ".join(f"{case['number']:03d} {case['model']} {case['mode']} {case['worker']} "
                          f"seed {case.get('requested_seed', case['seed'])}" for case in wave)
        stage = (f" warmup repeat {wave[0]['warmup_repeat']}" if wave[0].get("warmup_repeat") else
                 " shared warmup" if wave[0]["warmup"] else f" block {wave[0].get('block', '?')}")
        print(f"Wave {wave_number:02d} ({wave[0]['time_limit']}s{stage}): {cases}")
    if args.plan:
        return 0
    if getattr(args, "stage", None):
        finished = {item["case_number"] for item in report["cases"] + report["warmups"] if item.get("completed")}
        if any(case["number"] not in finished for wave in plan for case in wave):
            require_idle = not any(not item.get("completed") for item in report["cases"] + report["warmups"])
            report["worker_preflight"] = trials.check_workers(args, args.modes or ["portfolio"],
                                                               report.get("revision"), require_idle=require_idle)
            atomic_json(folder / "results.json", report)
    for record in report["cases"] + report.get("warmups", []):
        if record.get("completed") and case_error(record):
            raise ValueError(f"Case {record['case_number']} remains blocked: {case_error(record)}. "
                             "Resuming must not bypass a failed validation")
    for wave in plan:
        if getattr(args, "stage", None) == "screen" and not wave[0]["warmup"] and not wave[0].get("qualification"):
            pilot = [r for r in report["cases"] if r.get("qualification") and r["block"] == wave[0]["block"]]
            issue = trials.qualification_issue(pilot) if len(pilot) == 2 else None
            if len(pilot) != 2:
                raise ValueError("Incomplete qualification wave; refusing to compare an unqualified case")
            if issue:
                skipped = report.setdefault("skipped_cases", {})
                for case in wave:
                    skipped[str(case["number"])] = {"model": case["model"], "mode": case["mode"], "reason": issue}
                print(f"Skipping {wave[0]['model']} {wave[0]['mode']}. Qualification found {issue}.")
                write_summary(report, folder)
                continue
        records, interrupted = execute_wave(args, wave, specifications, folder, report)
        if interrupted:
            print("Benchmark detached from all clients in this wave; remote jobs were not cancelled.")
            for record in records:
                if not record.get("interrupted"):
                    continue
                follow = ["orcas-remote", "stop", record["job_id"]] if record.get("job_id") else ["orcas-remote", "list"]
                follow.extend(["--worker" if record["mode"] == "single" else "--supervisor", record["worker"]])
                if args.server:
                    follow.extend(["--server", args.server])
                print("Inspect or stop: " + shlex.join(follow))
            print(f"Resume the saved plan with: {sys.executable} tools/benchmark_cooperative.py --resume {shlex.quote(str(folder))}")
            return 130
        for record in records:
            if case_error(record):
                detail = (record.get("validation_error") or record.get("result_read_error")
                          or record.get("report_read_error") or case_error(record))
                print(f"Case {record['case_number']} needs inspection: {detail}. Results and logs are retained.")
                print(f"Results: {folder / 'results.json'}")
                return 1
    if getattr(args, "stage", None) == "screen" and report.get("skipped_cases"):
        print(f"Qualification skipped {len(report['skipped_cases'])} planned cases. Reasons are in summary.txt.")
        if not any(item["mode"] != "single" for item in report["cases"]):
            print("No policies could be compared on the qualifying cases. Review the inputs and time limit.")
            return 1
    if getattr(args, "stage", None) == "qualify":
        for issue in trials.qualification_results(report["cases"]):
            print("Qualification: " + issue)
    print(f"Completed {len(report['cases'])} comparison runs. Summary: {folder / 'summary.txt'}")
    return 0


def main(argv=None):
    arguments = parser()
    raw = list(argv) if argv is not None else sys.argv[1:]
    args = arguments.parse_args(raw)
    if args.reanalyze and args.resume:
        arguments.error("choose --reanalyze or --resume")
    if args.reanalyze or args.resume:
        allowed = {"--reanalyze" if args.reanalyze else "--resume", "--plan"}
        if any(value.startswith("--") and value.split("=", 1)[0] not in allowed for value in raw):
            arguments.error("saved reports retain their original settings; use only --resume/--reanalyze and optionally --plan")
        folder = result_folder(args.reanalyze or args.resume)
        if not folder.is_dir():
            arguments.error("the saved results directory does not exist")
    else:
        try:
            trials.configure(args, {token.partition("=")[0] for token in raw if token.startswith("--")})
        except ValueError as error:
            arguments.error(str(error))
        if sum(map(bool, [args.model, args.suite, args.stage])) != 1:
            arguments.error("choose a model, --suite or --stage")
        if (args.cases and not (args.suite or args.stage)) or (args.suite and (args.targets or args.optimum is not None)):
            arguments.error("--cases requires --suite; --targets and --optimum apply to a single model")
        if not args.workers or len(args.workers) < 2 or len(set(args.workers)) != len(args.workers):
            arguments.error("--workers requires at least two distinct names")
        if len(set(args.seeds)) != len(args.seeds) or len(set(args.modes)) != len(args.modes):
            arguments.error("seeds and modes must be distinct")
        build = ROOT / "build"
        build.mkdir(exist_ok=True)
        timestamp = datetime.datetime.now().astimezone().strftime("%Y%m%d_%H%M%S")
        folder = pathlib.Path(tempfile.mkdtemp(prefix=f"cooperative_benchmark_{timestamp}_", dir=build))
    try:
        with (folder / ".benchmark.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError("This benchmark is still running; do not resume or rewrite its report concurrently") from error
            if args.reanalyze:
                return reanalyze(folder)
            if args.resume:
                report = json.loads((folder / "results.json").read_text(encoding="utf-8"))
                if report.get("format_version") != 2 or not report.get("plan"):
                    raise ValueError("This older report has no resumable plan. Use --reanalyze to preserve and review its measurements")
                verify_resume_revision(report)
                for name, value in report["configuration"].items():
                    setattr(args, name, value)
                restore_records(report, folder)
            else:
                specifications = [prepare_model(spec, folder, args.use_hint) for spec in selected_specs(args)]
                revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
                report = {
                    "format_version": 2,
                    "models": specifications,
                    "revision": revision.stdout.strip() if revision.returncode == 0 else None,
                    "started": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                    "backend": "cp_sat", "seeds": args.seeds, "time_limit": args.time_limit,
                    "threads": args.threads, "modes": args.modes,
                    "configuration": {name: getattr(args, name) for name in
                                      ("workers", "supervisor", "server", "seeds", "time_limit", "threads", "modes", "use_hint", "keep_results", "warmup_seconds", "warmup_repeats", "order_seed")},
                    "note": "Client-observed wall times include queuing and communication; active time is separate. Single-worker baselines run concurrently. Model/solver-seed blocks and their waves use a frozen randomized order; this does not guarantee exact position balance.",
                    "hint_policy": "retain identical embedded schedule" if args.use_hint else "remove embedded solutions from all inputs",
                    "plan": make_plan(args, specifications), "cases": [], "warmups": []
                }
                if args.stage:
                    report["configuration"].update(stage=args.stage, candidate=args.candidate, repeats=args.repeats)
            write_summary(report, folder)
            return run_plan(args, report, folder)
    except (OSError, ValueError, TypeError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Benchmark stopped: {error}\nSaved evidence: {folder}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
