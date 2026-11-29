#!/usr/bin/env python3
"""Discover useful changes to ORCAS requirements through explicit experiments."""

import argparse
import copy
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

from wave_model import load_json, normalize_model, prepare_study, generate_cases, public_study
from wave_analysis import analyze


ROOT = Path(__file__).resolve().parent
ORCAS = ROOT / "bin/orcas"
ECHO = ROOT / "bin/echo"
BACKENDS = ("cp_sat", "cbc", "highs", "glpk", "scip")
FAILURE_STATUSES = {"infeasible", "unbounded", "unknown", "invalid_model", "error"}
NOT_STARTED = object()


def positive_integer(value):
    if not re.fullmatch(r"[0-9]+", value):
        raise argparse.ArgumentTypeError("expected a positive integer")
    number = int(value)
    if not 0 < number <= 2147483647:
        raise argparse.ArgumentTypeError("expected an integer from 1 to 2147483647")
    return number


def nonnegative_integer(value):
    if value == "0":
        return 0
    return positive_integer(value)


def positive_seconds(value):
    try:
        number = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected positive finite seconds") from error
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("expected positive finite seconds")
    return number


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("model", type=Path, help="ORCAS JSON or Echo model (read only)")
    result.add_argument("study", type=Path, help="JSON experiment alternatives and optional combine pairs")
    result.add_argument("-o", "--output", type=Path, help="write the analysis as JSON")
    result.add_argument("--backend", choices=BACKENDS, default="cp_sat")
    result.add_argument("--time-limit", type=positive_integer, default=5,
                        help="solver seconds per case (default: 5)")
    result.add_argument("--budget", type=positive_seconds, default=60,
                        help="wall seconds for all cases after input preflight (default: 60)")
    result.add_argument("--threads", type=nonnegative_integer, default=0)
    result.add_argument("--seed", type=nonnegative_integer,
                        help="CP-SAT seed; its default is 1")
    result.add_argument("--max-cases", type=positive_integer, default=200,
                        help="reject a study expanding beyond this many cases (default: 200)")
    result.add_argument("--save-scenarios", type=Path,
                        help="export scenario JSON and validated solutions into a new or empty directory")
    result.add_argument("--preview", action="store_true",
                        help="list planned cases without solving or writing results")
    return result


def dumps(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"


def same_file(left, right):
    return left.resolve() == right.resolve() or (
        left.exists() and right.exists() and os.path.samefile(left, right))


def check_output_paths(args, case_ids):
    """Validate destinations before any results are written."""
    if args.output:
        for source in (args.model, args.study):
            if same_file(args.output, source):
                raise ValueError("report output must differ from the model and study files")
        if args.output.is_symlink():
            raise ValueError("report output must not be a symlink")
        if args.output.exists() and not args.output.is_file():
            raise ValueError("report output must be a regular file")
    if args.save_scenarios:
        folder = args.save_scenarios
        if folder.is_symlink():
            raise ValueError("scenario directory must not be a symlink")
        if folder.exists() and (not folder.is_dir() or any(folder.iterdir())):
            raise ValueError("scenario directory must be new or empty")
        for identifier in case_ids:
            destination = folder / (identifier + ".json")
            if any(same_file(destination, source) for source in (args.model, args.study)):
                raise ValueError("scenario output must differ from the model and study files")
            if args.output and same_file(destination, args.output):
                raise ValueError("report output must differ from every scenario file")


def save_report(path, report, original):
    """Write the entire report and preserve detected edits to an existing report."""
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("report output must be a regular file, not a symlink")
    current = path.read_bytes() if path.exists() else None
    if current != original:
        raise ValueError("report output changed during the study; report was not replaced")
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".wave-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(dumps(report).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            temporary.chmod(mode)
        if path.is_symlink() or (path.read_bytes() if path.exists() else None) != original:
            raise ValueError("report output changed during the study; report was not replaced")
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run_process(command, deadline, input_bytes=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return NOT_STARTED
    try:
        return subprocess.run(command, input=input_bytes, cwd=ROOT,
                              capture_output=True, timeout=remaining)
    except subprocess.TimeoutExpired:
        # subprocess.run kills and waits for the child before raising.
        return None


def diagnostic(process, fallback):
    if process is None or process is NOT_STARTED:
        return fallback
    text = (process.stderr or process.stdout).decode("utf-8", errors="replace").strip()
    return text[-4000:] or fallback


def load_inputs(args, workspace):
    for executable in ((ECHO,) if args.preview else (ECHO, ORCAS)):
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError("build bin/echo first: make -j2" if args.preview else
                             "build bin/echo and bin/orcas first: make -j2")
    # Take one copy of each input. Native validation and Python interpretation
    # then refer to those same bytes, even if the source is edited during a run.
    model_bytes = args.model.read_bytes()
    study_path = workspace / "study.json"
    study_path.write_bytes(args.study.read_bytes())
    study = load_json(study_path)
    command = [str(ECHO)]
    echo_input = args.model.suffix.lower() == ".echo"
    if not echo_input:
        command += ["--from-json", "--check"]
    command.append("-")
    checked = run_process(command, time.monotonic() + 60, model_bytes)
    if checked is None or checked is NOT_STARTED:
        raise ValueError("input validation did not finish within 60 seconds")
    if checked.returncode != 0:
        raise ValueError("invalid input model: " + diagnostic(checked, "Echo validation failed"))
    snapshot = workspace / "input.json"
    snapshot.write_bytes(checked.stdout if echo_input else model_bytes)
    model = normalize_model(load_json(snapshot))
    prepared = prepare_study(model, study)
    return model, prepared, generate_cases(model, prepared, max_cases=args.max_cases)


def fitting_solution(solution, model):
    """Carry baseline starts as a candidate, without inheriting its result metadata."""
    if not solution:
        return None
    durations = {event["id"]: event["duration"]
                 for event in model["event_dictionary"]["events"]}
    horizon = model["simulation_duration"]
    starts = [[] for _ in range(horizon + 1)]
    for tick, identifiers in enumerate(solution["event_timeline"]["starts"]):
        if tick > horizon:
            break
        starts[tick] = [identifier for identifier in identifiers
                        if identifier in durations and tick + durations[identifier] <= horizon]
    return {"event_timeline": {"simulation_duration": horizon, "starts": starts}}


def read_solution(path):
    # These bytes are written by ORCAS after its exact-assignment and independent
    # schedule checks. An embedded candidate has no status or objective, so it
    # cannot be mistaken for a result when a solve fails or never starts.
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("ORCAS output is not a model object")
    solution = value.get("solution")
    if not isinstance(solution, dict) or solution.get("status") not in ("optimal", "feasible"):
        return None
    objective = solution.get("objective")
    if (type(objective) not in (int, float) or not math.isfinite(objective)
            or int(objective) != objective or abs(objective) > 9007199254740991):
        raise ValueError("ORCAS saved an invalid objective")
    timeline = solution.get("event_timeline")
    if not isinstance(timeline, dict) or not isinstance(timeline.get("starts"), list):
        raise ValueError("ORCAS saved no event timeline")
    bound = solution.get("best_bound")
    if bound is not None and (type(bound) not in (int, float) or not math.isfinite(bound)
                              or bound < objective):
        raise ValueError("ORCAS saved an invalid objective bound")
    return solution


def execute_case(case, args, workspace, deadline, baseline_solution):
    started = time.monotonic()
    record = {"id": case["id"], "changes": copy.deepcopy(case["changes"]),
              "status": "not_run", "objective": None, "best_bound": None,
              "elapsed_seconds": 0.0}
    if started >= deadline:
        record["diagnostic"] = "total analysis budget exhausted before this case"
        return record, None
    path = workspace / (case["id"] + ".json")
    model = copy.deepcopy(case["model"])
    model.pop("solution", None)
    scenario = copy.deepcopy(model)
    candidate = fitting_solution(baseline_solution, model)
    if candidate is not None:
        scenario["solution"] = candidate
    path.write_text(dumps(scenario), encoding="utf-8")
    checked = run_process([str(ECHO), "--from-json", "--check", str(path)], deadline)
    solution = None
    if checked is None or checked is NOT_STARTED:
        record["diagnostic"] = "total analysis budget exhausted during model validation"
    elif checked.returncode != 0:
        record["status"] = "invalid_model"
        record["diagnostic"] = diagnostic(checked, "scenario failed model validation")
    elif case.get("unsupported_reason"):
        record["status"] = "unsupported"
        record["diagnostic"] = case["unsupported_reason"]
    elif deadline - time.monotonic() <= 0:
        record["diagnostic"] = "total analysis budget exhausted before solving this case"
    else:
        # Never round a small positive remainder down to native 0 (unlimited).
        solve_limit = min(args.time_limit, max(1, math.ceil(deadline - time.monotonic())))
        command = [str(ORCAS), str(path), "--backend", args.backend,
                   "--time-limit", str(solve_limit)]
        if args.threads:
            command += ["--threads", str(args.threads)]
        if args.seed is not None:
            command += ["--seed", str(args.seed)]
        process = run_process(command, deadline)
        try:
            solution = read_solution(path)
        except (ValueError, OSError) as error:
            record["status"] = "error"
            record["diagnostic"] = str(error)
        if solution is not None and (process is None or
                                    (process is not NOT_STARTED and process.returncode == 0)):
            record.update(status=solution["status"], objective=int(solution["objective"]),
                          best_bound=solution.get("best_bound"))
        elif record["status"] != "error":
            solution = None
            if process is NOT_STARTED:
                record["status"] = "not_run"
                record["diagnostic"] = "total analysis budget exhausted before launching the solve"
            elif process is None:
                record["status"] = "unknown"
                record["diagnostic"] = "total analysis budget exhausted during the solve"
            else:
                statuses = re.findall(r"^Status:\s*([a-z_]+)\s*$",
                                      process.stderr.decode("utf-8", errors="replace"), re.MULTILINE)
                record["status"] = (statuses[0] if process.returncode != 0 and len(statuses) == 1
                                    and statuses[0] in FAILURE_STATUSES else "error")
                record["diagnostic"] = diagnostic(process, "ORCAS returned no validated result")
    record["elapsed_seconds"] = round(time.monotonic() - started, 6)
    if args.save_scenarios and record["status"] not in ("not_run", "unsupported"):
        destination = args.save_scenarios / (case["id"] + ".json")
        # Exclusive creation avoids replacing a file that appeared mid-study.
        with destination.open("xb") as output:
            # Failed scenarios contain requirements only, not an unchecked
            # baseline candidate or malformed output from a failed solve.
            output.write(path.read_bytes() if solution is not None else dumps(model).encode("utf-8"))
        record["scenario_file"] = str(destination)
    return record, solution


def format_interval(interval):
    if interval is None:
        return "-"
    lower, upper = interval.get("lower"), interval.get("upper")
    if lower is not None and lower == upper:
        return str(lower)
    return "[{}, {}]".format("?" if lower is None else lower, "?" if upper is None else upper)


def format_changes(changes, limit=None):
    text = ", ".join(json.dumps(name, ensure_ascii=False) + "=" +
                     json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                     for name, value in changes.items()) or "baseline"
    return text if limit is None or len(text) <= limit else text[:limit - 3] + "..."


def print_plan(cases, details=False):
    individual = sum(len(case["changes"]) == 1 for case in cases)
    combined = sum(len(case["changes"]) == 2 for case in cases)
    print("Plan: 1 baseline + {} individual alternative{} + {} combination{} = {} case{}".format(
        individual, "" if individual == 1 else "s", combined, "" if combined == 1 else "s",
        len(cases), "" if len(cases) == 1 else "s"), flush=True)
    if details:
        for case in cases:
            print(case["id"] + ": " + format_changes(case["changes"]), flush=True)
            if case.get("unsupported_reason"):
                print("  Unsupported: " + case["unsupported_reason"], flush=True)
        print("Preview only. Candidate models have not been validated or solved.", flush=True)


def print_report(report):
    target = report.get("target", {})
    if target.get("value") is not None:
        print("Target utility: " + str(target["value"]))
    if target.get("preservation_floor") is not None:
        print("Preservation floor: {} ({})".format(
            target["preservation_floor"], target["preservation_basis"].replace("_", " ")))
    rows = [["Case", "Changes", "Status", "Utility bounds", "Change bounds", "Target", "Preserves floor"]]
    for case in report["cases"]:
        changes = format_changes(case["changes"], 70)
        rows.append([case["id"], changes, case["status"],
                     format_interval(case.get("utility_interval")),
                     format_interval(case.get("delta_interval")),
                     case.get("target_status") or "-", case.get("preservation_status") or "-"])
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    for row in rows:
        print("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip())
    print("\nBounds describe optimal utility; ? means unproved or unavailable.")
    print("All findings apply to the supplied alternatives and selected combinations.")
    for name, threshold in report.get("thresholds", {}).items():
        for direction in ("decrease", "increase"):
            found = threshold[direction].get("nearest_proven_improvement")
            if found:
                print("Nearest tested improving {} for {}: {} ({})".format(
                    direction, json.dumps(name, ensure_ascii=False), found["value"], found["case_id"]))
                if threshold[direction].get("unresolved_nearer_points"):
                    print("  Some nearer tested values remain unresolved.")
    interactions = [item for item in report.get("interactions", [])
                    if item["status"] in ("positive", "negative")]
    if interactions:
        print("Interactions beyond the sum of individual changes:")
        cases = {case["id"]: case for case in report["cases"]}
        for item in interactions:
            print("  {}: interaction {}; total utility change {}".format(item["pair_case_id"],
                  format_interval(item["interaction_interval"]),
                  format_interval(cases[item["pair_case_id"]]["delta_interval"])))
    reductions = report.get("reductions", {})
    selected = reductions.get("nondominated_case_ids", [])
    if selected:
        print("Tested reductions retaining the utility floor: " + ", ".join(selected))
    if reductions.get("unresolved_case_ids"):
        print("Some reduction cases remain unresolved; the tested frontier is provisional.")
    for case in report["cases"]:
        if case.get("diagnostic") and case["status"] in ("invalid_model", "error", "unsupported"):
            print(case["id"] + ": " + case["diagnostic"], file=sys.stderr)
    print("Analysis seconds: {:.6f}".format(report["elapsed_seconds"]))


def run_study(args):
    if args.preview and (args.output or args.save_scenarios):
        raise ValueError("--preview cannot be combined with --output or --save-scenarios")
    if args.threads and args.backend in ("cbc", "glpk"):
        raise ValueError("the CBC and GLPK adapters do not support --threads")
    if args.seed is not None and args.backend != "cp_sat":
        raise ValueError("--seed is supported only by CP-SAT")
    args.model = args.model.expanduser().absolute()
    args.study = args.study.expanduser().absolute()
    if args.output:
        args.output = args.output.expanduser().absolute()
    if args.save_scenarios:
        args.save_scenarios = args.save_scenarios.expanduser().absolute()
    with tempfile.TemporaryDirectory(prefix="orcas-wave-") as directory:
        workspace = Path(directory)
        _, prepared, cases = load_inputs(args, workspace)
        check_output_paths(args, [case["id"] for case in cases])
        print_plan(cases, details=args.preview)
        if args.preview:
            return 0
        original_report = args.output.read_bytes() if args.output and args.output.exists() else None
        if args.save_scenarios:
            args.save_scenarios.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        deadline = started + args.budget
        records = []
        baseline_solution = None
        for number, case in enumerate(cases, 1):
            print("[{}/{}] {}: {}".format(number, len(cases), case["id"],
                                          format_changes(case["changes"], 90)), flush=True)
            record, solution = execute_case(case, args, workspace, deadline, baseline_solution)
            records.append(record)
            objective = ("; utility " + str(record["objective"])) if record["objective"] is not None else ""
            print("  {}{}; {:.6f} s".format(record["status"], objective,
                                          record["elapsed_seconds"]), flush=True)
            if case["id"] == "baseline":
                baseline_solution = solution
        report = analyze(records, prepared["dimensions"], prepared["interactions"],
                         target=prepared.get("target"), utility_floor=prepared.get("utility_floor"))
        report.update(model=str(args.model), backend=args.backend, study=public_study(prepared),
                      elapsed_seconds=round(time.monotonic() - started, 6))
        if args.output:
            save_report(args.output, report, original_report)
        print_report(report)
        if args.output:
            print("Report: " + str(args.output))
        return 1 if any(record["status"] in ("error", "unbounded", "unsupported") for record in records) else 0


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        return run_study(args)
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError) as error:
        print("wave: " + str(error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("wave: interrupted; input files retained", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
