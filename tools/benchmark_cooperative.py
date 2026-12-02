#!/usr/bin/env python3
"""Compare single computers, an independent portfolio and live sharing fairly."""

import argparse
import datetime
import hashlib
import json
import pathlib
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time


ROOT = pathlib.Path(__file__).resolve().parents[1]
ANSI = re.compile(r"\x1b\[[0-9;]*m")
NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"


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
    result.add_argument("--suite", action="store_true", help="use benchmarks/suite.json")
    result.add_argument("--cases", nargs="+", metavar="NAME", help="select named suite cases")
    result.add_argument("--workers", required=True, nargs="+", type=worker_name, metavar="NAME", help="at least two participating worker names, separated by spaces")
    result.add_argument("--supervisor", type=worker_name, help="shared-job supervisor (default: first selected worker)")
    result.add_argument("--server", help="broker URL (otherwise normal ORCAS defaults)")
    result.add_argument("--seeds", nargs="+", type=nonnegative, default=[1, 2, 3], help="space-separated seeds (default: 1 2 3)")
    result.add_argument("--time-limit", type=positive, default=900, help="active seconds per run (default: 900)")
    result.add_argument("--threads", type=positive, default=8, help="threads per computer, identical across cases (default: 8)")
    result.add_argument("--modes", nargs="+", choices=("portfolio", "shared", "partition", "neighborhood"),
                        default=["portfolio", "shared"], help="cooperative comparisons; singles always run (default: portfolio shared)")
    result.add_argument("--targets", nargs="+", type=int, help="utility targets for a single input model")
    result.add_argument("--optimum", type=int, help="known optimum for a single input; never passed to the solver")
    result.add_argument("--use-hint", action="store_true", help="retain the input's embedded schedule identically in every run")
    result.add_argument("--keep-results", action="store_true", help="keep full solved schedules as well as logs and measurements")
    result.add_argument("--plan", action="store_true", help="prepare inputs and print the run plan without submitting jobs")
    return result


def command(args, model, mode, worker, seed, output):
    result = [sys.executable, str(ROOT / "remote.py"), "run", str(model),
              "--backend", "cp_sat", "--worker" if mode == "single" else "--supervisor", worker,
              "--seed", str(seed), "--time-limit", str(args.time_limit), "-o", str(output)]
    if mode != "single":
        result.extend(["--workers", *args.workers, "--cooperative-strategy", mode])
    if args.threads is not None:
        result.extend(["--threads", str(args.threads)])
    if args.server:
        result.extend(["--server", args.server])
    return result


def run_case(args, spec, mode, worker, seed, folder, number):
    stem = f"case_{number:03d}"
    output, log_path = folder / f"{stem}.result.json", folder / f"{stem}.log"
    argv = command(args, spec["prepared_model"], mode, worker, seed, output)
    record = {
        "model": spec["name"],
        "model_sha256": spec["sha256"],
        "mode": mode,
        "worker": worker,
        "workers": [worker] if mode == "single" else args.workers,
        "worker_count": 1 if mode == "single" else len(args.workers),
        "seed": seed,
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
        "proof_observed_seconds": None,
        "target_observed_seconds": {},
        "time_limit_reached": False,
        "connection_losses": 0,
        "progress": []
    }
    print(f"\nRun {number}: {spec['name']}, {mode}, seed {seed}, worker {worker}", flush=True)
    start = time.monotonic()
    interrupted = False
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, bufsize=1, start_new_session=True)
        try:
            for line in process.stdout:
                print(line, end="", flush=True)
                log.write(line)
                log.flush()
                observe(record, line, time.monotonic() - start)
        except KeyboardInterrupt:
            interrupted = True
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
        finally:
            record["returncode"] = process.wait()
            process.stdout.close()
    record["wall_elapsed_seconds"] = time.monotonic() - start
    record["interrupted"] = interrupted
    if output.exists():
        try:
            saved = json.loads(output.read_text(encoding="utf-8"))
            solution = saved.get("solution", {})
            record.update({"status": solution.get("status"), "objective": solution.get("objective"),
                           "upper_bound": solution.get("best_bound"),
                           "metadata": {key: solution.get(key) for key in ("backend", "solver_version", "settings", "timing_seconds", "cooperative")}})
            if solution.get("status") not in {"feasible", "optimal"}:
                raise ValueError("Missing feasible or optimal result metadata")
        except (OSError, ValueError, TypeError, AttributeError) as error:
            record["result_read_error"] = str(error)
    finish_record(record)
    if output.exists():
        if args.keep_results or record.get("validation_error") or record.get("result_read_error"):
            record["result"] = output.name
        else:
            output.unlink()
    return record


def observe(record, line, elapsed):
    """Client-observed times include network and polling delay."""
    plain = ANSI.sub("", line).strip()
    match = re.search(r"^Job:\s+(\S+)", plain)
    if match:
        record["job_id"] = match.group(1)
    match = re.search(r"Active:\s*([0-9.]+)\s*s;\s*Elapsed:\s*([0-9.]+)\s*s", plain)
    if match:
        record["reported_active_seconds"], record["reported_elapsed_seconds"] = map(float, match.groups())
    if plain.startswith("Status:"):
        record["status"] = plain.partition(":")[2].strip()
    if "Time limit reached" in plain:
        record["time_limit_reached"] = True
    if plain.startswith("Connection lost:"):
        record["connection_losses"] += 1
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
    cooperative = record.get("metadata", {}).get("cooperative") or {}
    sharing = cooperative.get("sharing") or {}
    record["native_imports"] = {key: sharing.get(key, 0) for key in
                                ("imported_solutions", "imported_bounds", "imported_cutoffs")}
    record["sharing_rejections"] = sum(sharing.get(key, 0) for key in ("rejected", "rejected_envelopes"))
    record["worker_active_seconds"] = (record["reported_active_seconds"] if record["mode"] == "single"
                                       else cooperative.get("worker_active_seconds"))
    record["too_fast_for_performance"] = (not record["proof_censored"]
                                           and record["reported_active_seconds"] is not None
                                           and record["reported_active_seconds"] < 5)


def prepare_model(spec, folder, use_hint):
    """Freeze identical inputs for every comparison; never alter their sources."""
    source = pathlib.Path(spec["path"]).expanduser().resolve() if "path" in spec else None
    if spec.get("generator") == "production":
        sys.path.insert(0, str(ROOT))
        from benchmarks.models import production
        document, _witness = production()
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
    if args.suite:
        specs = json.loads((ROOT / "benchmarks/suite.json").read_text(encoding="utf-8"))["cases"]
        if args.cases:
            missing = set(args.cases) - {spec["name"] for spec in specs}
            if missing:
                raise ValueError("Unknown suite cases: " + ", ".join(sorted(missing)))
            specs = [spec for spec in specs if spec["name"] in args.cases]
        return [{**spec, **({"path": str(ROOT / spec["path"])} if "path" in spec else {})} for spec in specs]
    return [{"name": "custom", "path": str(args.model), "targets": args.targets or [], "optimum": args.optimum}]


def case_order(workers, modes, supervisor, rotation):
    cases = [("single", worker) for worker in workers] + [(mode, supervisor) for mode in modes]
    offset = rotation % len(cases)
    return cases[offset:] + cases[:offset]


def comparisons(records):
    """Never turn a timeout or an objective ratio into a proof-time speedup."""
    groups = {}
    for item in records:
        groups.setdefault((item["model"], item["seed"]), []).append(item)
    pairs = []
    for (model, seed), items in groups.items():
        for shared in (item for item in items if item["mode"] == "shared"):
            for baseline in (item for item in items if item["mode"] in {"single", "portfolio"}):
                times = (baseline.get("proof_observed_seconds"), shared.get("proof_observed_seconds"))
                valid = (all(value is not None and value > 0 for value in times)
                         and baseline.get("status") == shared.get("status") == "optimal"
                         and baseline.get("objective") == shared.get("objective")
                         and not any(item.get("validation_error") or item.get("result_read_error")
                                     or item.get("sharing_rejections", 0) for item in (baseline, shared)))
                pairs.append({"model": model, "seed": seed, "baseline": baseline["mode"],
                              "worker": baseline["worker"], "paired_proofs_complete": valid,
                              "observed_proof_speedup": times[0] / times[1] if valid else None})
    return pairs


def write_summary(report, folder):
    report["comparisons"] = comparisons(report["cases"])
    (folder / "results.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    lines = ["ORCAS cooperative benchmark", "",
             "Observed times include polling and communication. Timeouts are censored, not completed proofs.",
             "Portfolio and shared use the same workers and settings; shared imports remote discoveries.", ""]
    rows = [["MODEL", "MODE", "WORKER", "SEED", "BEST", "UPPER", "FIRST", "PROOF", "ACTIVE", "IMPORTS", "REJECTED"]]
    for item in report["cases"]:
        best = "-" if item["objective"] is None else f"{item['objective']:g}"
        bound = "-" if item["upper_bound"] is None else f"{item['upper_bound']:g}"
        proof = "censored" if item.get("proof_censored", True) else str(item["status"])
        active = "-" if item["reported_active_seconds"] is None else f"{item['reported_active_seconds']:.2f}s"
        first = "-" if item["first_feasible_observed_seconds"] is None else f"{item['first_feasible_observed_seconds']:.2f}s"
        imports = sum(item.get("native_imports", {}).values())
        rows.append([item["model"], item["mode"], item["worker"], str(item["seed"]), best, bound, first,
                     proof, active, str(imports), str(item.get("sharing_rejections", 0))])
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines.extend("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip() for row in rows)
    lines += ["", "IMPORTS counts native accepted schedules, global bounds and cutoffs; receipt alone does not count."]
    measured = [item for item in report["comparisons"] if item["paired_proofs_complete"]]
    lines += ["", f"Completed proof pairs: {len(measured)}/{len(report['comparisons'])}",
              "No proof-time speedup is assigned to a pair with a timeout."]
    for item in measured:
        lines.append(f"{item['model']} seed {item['seed']}: shared vs {item['baseline']} {item['worker']}: "
                     f"{item['observed_proof_speedup']:.2f}x observed proof-time ratio")
    if any(item.get("too_fast_for_performance") for item in report["cases"]):
        lines += ["", "Cases finishing in under 5 active seconds are correctness checks, not performance evidence."]
    if any(item.get("sharing_rejections", 0) for item in report["cases"]):
        lines += ["", "Sharing rejected data in at least one run. Investigate its log and metadata before drawing performance conclusions."]
    if any(item["mode"] == "shared" and not sum(item.get("native_imports", {}).values()) for item in report["cases"]):
        lines += ["", "Some shared runs accepted no remote discoveries. Their timings alone do not demonstrate a benefit from sharing."]
    (folder / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv=None):
    arguments = parser()
    args = arguments.parse_args(argv)
    if bool(args.model) == args.suite:
        arguments.error("choose a model or --suite")
    if args.cases and not args.suite or args.suite and (args.targets or args.optimum is not None):
        arguments.error("--cases requires --suite; --targets and --optimum apply to a single model")
    if len(args.workers) < 2 or len(set(args.workers)) != len(args.workers):
        arguments.error("--workers requires at least two distinct names")
    if len(set(args.seeds)) != len(args.seeds) or len(set(args.modes)) != len(args.modes):
        arguments.error("seeds and modes must be distinct")
    supervisor = args.supervisor or args.workers[0]
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    timestamp = datetime.datetime.now().astimezone().strftime("%Y%m%d_%H%M%S")
    folder = pathlib.Path(tempfile.mkdtemp(prefix=f"cooperative_benchmark_{timestamp}_", dir=build))
    try:
        specifications = [prepare_model(spec, folder, args.use_hint) for spec in selected_specs(args)]
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Cannot prepare benchmark: {error}", file=sys.stderr)
        return 1
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    report = {
        "models": specifications,
        "revision": revision.stdout.strip() if revision.returncode == 0 else None,
        "started": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "backend": "cp_sat",
        "seeds": args.seeds,
        "time_limit": args.time_limit,
        "threads": args.threads,
        "modes": args.modes,
        "note": "Client-observed wall times include queuing and communication; active time is separate. Runs are sequential and order rotates across seeds and models.",
        "hint_policy": "retain identical embedded schedule" if args.use_hint else "remove embedded solutions from all inputs",
        "cases": []
    }
    def save():
        write_summary(report, folder)
    save()
    schedule = [(spec, mode, worker, seed)
                for model_index, spec in enumerate(specifications)
                for seed_index, seed in enumerate(args.seeds)
                for mode, worker in case_order(args.workers, args.modes, supervisor, model_index + seed_index)]
    print(f"Results: {folder}\n{len(schedule)} sequential runs, up to {len(schedule) * args.time_limit / 3600:.2f} hours of active wall time plus overhead.")
    print("Keep these workers free of unrelated jobs. Equal threads per computer; shared runs use more total CPU than a single run.")
    print("Portfolio is the no-sharing control. Run order rotates across seeds and models.", flush=True)
    if args.plan:
        for number, (spec, mode, worker, seed) in enumerate(schedule, 1):
            print(f"{number:02d}  {spec['name']}  {mode}  {worker}  seed {seed}")
        return 0
    for spec, mode, worker, seed in schedule:
        try:
            record = run_case(args, spec, mode, worker, seed, folder, len(report["cases"]) + 1)
        except OSError as error:
            print(f"Cannot run benchmark client: {error}", file=sys.stderr)
            return 1
        report["cases"].append(record)
        save()
        if record["interrupted"]:
            print("\nBenchmark stopped. The remote job may still be running; Ctrl-C only detached the client.")
            follow = ["orcas-remote", "stop", record["job_id"]] if record["job_id"] else ["orcas-remote", "list"]
            follow.extend(["--worker" if mode == "single" else "--supervisor", worker])
            if args.server:
                follow.extend(["--server", args.server])
            print("Inspect or stop it with: " + shlex.join(follow))
            print(f"Partial results: {folder / 'results.json'}")
            return 130
        normal_timeout = record["time_limit_reached"] and record["status"] == "unknown"
        if record.get("validation_error") or record.get("result_read_error") or record["returncode"] != 0 and not normal_timeout:
            print("A run returned a nonzero status. Results and its log are retained; stopping the comparison.")
            print(f"Results: {folder / 'results.json'}")
            return 1
    print(f"\nCompleted {len(report['cases'])} runs. Read {folder / 'summary.txt'}; detailed evidence: {folder / 'results.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
