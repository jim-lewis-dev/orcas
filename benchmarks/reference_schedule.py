"""Audit external source data or prove reference objectives with interval scheduling."""

import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

from benchmarks.published_schedule import DATA, horizon_and_windows, instance, replay


def digest(contents):
    return hashlib.sha256(contents).hexdigest()


def verify_sources(psplib_zip, taillard):
    """Read original publisher files and compare each numeric row with our fixture."""
    fixtures = json.loads(DATA.read_text(encoding="utf-8"))

    def numeric_rows(section):
        return [list(map(int, row.split())) for row in section.splitlines()
                if row.strip() and row.strip()[0].isdigit()]

    with ZipFile(psplib_zip) as archive:
        for name in ("psplib_j3013_1", "psplib_j3013_5"):
            fixture = fixtures[name]
            raw = archive.read(fixture["source_file"])
            if digest(raw) != fixture["sha256"]:
                raise ValueError(f"Unexpected published input digest for {name}")
            sections = raw.decode("ascii").split("*" * 72)
            links = numeric_rows(next(s for s in sections if "PRECEDENCE RELATIONS:" in s))
            demands = numeric_rows(next(s for s in sections if "REQUESTS/DURATIONS:" in s))
            caps = numeric_rows(next(s for s in sections if "RESOURCEAVAILABILITIES:" in s))[0]
            if len(links) != len(demands) or demands[0][2] or demands[-1][2]:
                raise ValueError("Expected PSPLIB single project with dummy source and sink")
            converted = []
            for demand, link in zip(demands[1:-1], links[1:-1]):
                if link[0] != demand[0] or link[1] != 1 or demand[1] != 1:
                    raise ValueError("Expected one mode per activity")
                successors = [n - 1 for n in link[3:] if n < len(links)]
                converted.append([demand[2], demand[3:], successors])
            if converted != fixture["activities"] or caps != fixture["capacity"]:
                raise ValueError(f"Fixture differs from source for {name}")

    contents = Path(taillard).read_bytes()
    sections = contents.decode("ascii").split("Nb of jobs")
    for name in ("ta01", "ta02"):
        fixture = fixtures[name]
        if digest(contents) != fixture["sha256"]:
            raise ValueError(f"Unexpected published input digest for {name}")
        lines = sections[fixture["instance"]].splitlines()
        machines = numeric_rows("\n".join(lines[lines.index("Machines") + 1:]))
        times = numeric_rows("\n".join(lines[lines.index("Times") + 1:lines.index("Machines")]))
        entries = [[list(pair) for pair in zip(row_m, row_t)] for row_m, row_t in zip(machines, times)]
        if entries != fixture["jobs"]:
            raise ValueError(f"Fixture differs from source for {name}")


def reference_optimum(name, seconds):
    """Independent CP-SAT model uses intervals, precedences and cumulative capacity."""
    from ortools.sat.python import cp_model  # Optional audit dependency, never used in a trial.
    capacities, activities = instance(name)
    horizon, _, _, _ = horizon_and_windows(capacities, activities)
    model = cp_model.CpModel()
    starts = {}
    ends = {}
    intervals = []
    for i, task in enumerate(activities, 1):
        starts[i] = model.new_int_var(0, horizon, f"start_{i}")
        ends[i] = model.new_int_var(0, horizon, f"end_{i}")
        intervals.append(model.new_interval_var(starts[i], task.duration, ends[i], f"operation_{i}"))
        for p in task.predecessors:
            model.add(ends[p] <= starts[i])
    for r, capacity in enumerate(capacities):
        model.add_cumulative(intervals, [op.demands[r] for op in activities], capacity)
    makespan = model.new_int_var(0, horizon, "makespan")
    model.add_max_equality(makespan, list(ends.values()))
    model.minimize(makespan)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = seconds
    solver.parameters.num_workers = 2
    status = solver.solve(model)
    if status != cp_model.OPTIMAL:
        raise ValueError(f"{name}: no optimum proved within {seconds}s ({solver.status_name(status)})")
    obtained = replay(capacities, activities, {i: solver.value(v) for i, v in starts.items()})
    if obtained != solver.objective_value or obtained != solver.best_objective_bound:
        raise ValueError(f"{name}: interval proof disagrees with original schedule replay")
    return obtained


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    sources = modes.add_parser("sources")
    sources.add_argument("j30_zip", type=Path)
    sources.add_argument("tai15_15_txt", type=Path)
    proof = modes.add_parser("prove")
    proof.add_argument("cases", nargs="+", choices=("psplib_j3013_1", "psplib_j3013_5", "ta01_compact", "ta02_compact"))
    proof.add_argument("--seconds", type=int, default=120)
    args = parser.parse_args()
    if args.mode == "sources":
        verify_sources(args.j30_zip, args.tai15_15_txt)
        print("Four fixture records match the original publisher files.")
        return
    manifest = json.loads((DATA.parent.parent / "trials.json").read_text(encoding="utf-8"))
    expected = {spec["name"]: -spec["optimum"] for stage in manifest.values()
                for spec in stage if "optimum" in spec}
    for name in args.cases:
        actual = reference_optimum(name, args.seconds)
        if actual != expected[name]:
            raise ValueError(f"{name}: proof {actual} disagrees with expected {expected[name]}")
        print(f"{name}: proved makespan {actual}")


if __name__ == "__main__":
    main()
