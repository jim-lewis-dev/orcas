#!/usr/bin/env python3
"""Compare single workers with cooperative searches, one run at a time."""

import argparse
import datetime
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
    result.add_argument("model", type=pathlib.Path, help="unchanged problem JSON or Echo input")
    result.add_argument("--workers", required=True, nargs="+", type=worker_name, metavar="NAME", help="at least two participating worker names, separated by spaces")
    result.add_argument("--supervisor", type=worker_name, help="shared-job supervisor (default: first selected worker)")
    result.add_argument("--server", help="broker URL (otherwise normal ORCAS defaults)")
    result.add_argument("--seeds", nargs="+", type=nonnegative, default=[1, 2, 3], help="space-separated seeds (default: 1 2 3)")
    result.add_argument("--time-limit", type=positive, default=120, help="positive active-seconds budget per run (default: 120)")
    result.add_argument("--threads", type=nonnegative, help="threads per worker (omit or 0 for automatic)")
    return result


def command(args, mode, worker, seed, output):
    result = [sys.executable, str(ROOT / "remote.py"), "run", str(args.model),
              "--backend", "cp_sat", "--worker" if mode == "single" else "--supervisor", worker,
              "--seed", str(seed), "--time-limit", str(args.time_limit), "-o", str(output)]
    if mode != "single":
        result.extend(["--workers", *args.workers, "--cooperative-strategy", mode])
    if args.threads is not None:
        result.extend(["--threads", str(args.threads)])
    if args.server:
        result.extend(["--server", args.server])
    return result


def run_case(args, mode, worker, seed, folder, number):
    stem = f"case_{number:03d}"
    output, log_path = folder / f"{stem}.result.json", folder / f"{stem}.log"
    argv = command(args, mode, worker, seed, output)
    record = {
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
        "status": None,
        "objective": None,
        "upper_bound": None,
        "job_id": None,
        "progress": []
    }
    print(f"\nRun {number}: {mode}, seed {seed}, worker {worker}", flush=True)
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
                plain = ANSI.sub("", line)
                match = re.search(r"^Job:\s+(\S+)", plain)
                if match:
                    record["job_id"] = match.group(1)
                match = re.search(r"Active:\s*([0-9.]+)\s*s", plain)
                if match:
                    record["reported_active_seconds"] = float(match.group(1))
                if plain.startswith("Status:"):
                    record["status"] = plain.partition(":")[2].strip()
                if "Best score:" in plain or "Upper bound:" in plain:
                    record["progress"].append({"wall_elapsed_seconds": time.monotonic() - start,
                                               "line": plain.rstrip()})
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
        record["result"] = output.name
        try:
            saved = json.loads(output.read_text(encoding="utf-8"))
            solution = saved.get("solution", {})
            record.update({"status": solution.get("status"), "objective": solution.get("objective"),
                           "upper_bound": solution.get("best_bound"),
                           "metadata": {key: solution.get(key) for key in ("backend", "solver_version", "settings", "timing_seconds", "cooperative")}})
        except (OSError, ValueError, TypeError, AttributeError) as error:
            record["result_read_error"] = str(error)
    return record


def main(argv=None):
    arguments = parser()
    args = arguments.parse_args(argv)
    if len(args.workers) < 2 or len(set(args.workers)) != len(args.workers):
        arguments.error("--workers requires at least two distinct names")
    if len(set(args.seeds)) != len(args.seeds):
        arguments.error("--seeds must be distinct")
    args.model = args.model.expanduser().resolve()
    if not args.model.is_file():
        arguments.error("model must be an existing file")
    supervisor = args.supervisor or args.workers[0]
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    folder = pathlib.Path(tempfile.mkdtemp(prefix=f"cooperative_benchmark_{timestamp}_", dir=build))
    report = {
        "model": str(args.model),
        "started": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "backend": "cp_sat",
        "seeds": args.seeds,
        "time_limit": args.time_limit,
        "threads": args.threads,
        "note": "Runs are sequential. Wall time includes queuing and communication; active time is reported separately. Embedded input solutions are retained for every case.",
        "cases": []
    }
    summary = folder / "results.json"
    def save():
        summary.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    save()
    print(f"Results: {folder}\nKeep unrelated work off these workers for a fair comparison.", flush=True)
    for seed in args.seeds:
        cases = [("single", worker) for worker in args.workers] + [(mode, supervisor) for mode in ("partition", "neighborhood")]
        for mode, worker in cases:
            try:
                record = run_case(args, mode, worker, seed, folder, len(report["cases"]) + 1)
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
                print(f"Partial results: {summary}")
                return 130
            if record["returncode"] != 0:
                print("A run returned a nonzero status. Results and its log are retained; stopping the comparison.")
                print(f"Results: {summary}")
                return 1
    print(f"\nCompleted {len(report['cases'])} runs. Results: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
