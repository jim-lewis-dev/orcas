"""Design and preflight for the two-host CP-SAT benchmark."""

import argparse
import json
import random

from trial_modes import SCREEN_MODES


# Each contrast keeps all other enabled mechanisms fixed. Every candidate is
# also compared against the two-host portfolio and both single hosts.
CONTRASTS = {
    "solutions": {"cutoff": "benefit of the accepted assignment beyond its score"},
    "split_trail": {"split": "value of a trail when transferring divided work"},
    "split_all": {"all_info": "work division and trails with information exchange",
                  "split_trail": "information exchange with divided work"},
    "all": {"split_all": "objective probing added to the combined search",
            "probe": "all other coordination added to objective probing"}
}


def configure(args, flags):
    if args.candidate and args.stage != "confirm":
        raise ValueError("--candidate requires --stage confirm")
    if not args.stage:
        return
    if args.suite or args.model or args.targets or args.optimum is not None or args.use_hint:
        raise ValueError("--stage uses frozen trial models and runs without supplied hints")
    if not args.workers or len(args.workers) != 2 or len(set(args.workers)) != 2:
        raise ValueError("A trial needs exactly two distinct worker names")
    if args.supervisor and args.supervisor not in args.workers:
        raise ValueError("Choose one of the two trial hosts as supervisor")
    confirm = args.stage == "confirm"
    if confirm:
        if not args.candidate or args.candidate == "portfolio":
            raise ValueError("Select the mechanism to confirm with --candidate MODE")
        if "--modes" in flags:
            raise ValueError("--stage confirm compares --candidate to portfolio and both single hosts")
        args.modes = ["portfolio", args.candidate]
    elif args.stage == "qualify":
        if "--modes" in flags:
            raise ValueError("--stage qualify runs the two single-host baselines")
        args.modes = []
    elif "--modes" not in flags:
        args.modes = list(SCREEN_MODES)
    elif not set(args.modes) <= set(SCREEN_MODES) or "portfolio" not in args.modes:
        raise ValueError("--stage screen needs portfolio and modes from the trial matrix")
    if "--time-limit" not in flags:
        args.time_limit = 900 if confirm else 300
    if "--seeds" not in flags:
        args.seeds = [1, 2] if confirm else [1]
    args.repeats = 2 if confirm else 1


def specifications(root, args):
    stage = "confirm" if args.stage == "confirm" else "screen"
    manifest = json.loads((root / "benchmarks" / "trials.json").read_text(encoding="utf-8"))
    screen = manifest["screen"]
    confirm = manifest["confirm"]
    if {s["name"] for s in screen} & {s["name"] for s in confirm}:
        raise ValueError("Screen and confirmation instance names must be disjoint")
    specs = list(manifest[stage])
    if stage == "screen" and args.cases and "satellite" in args.cases and not any(s["name"] == "satellite" for s in specs):
        existing = json.loads((root / "benchmarks" / "suite.json").read_text(encoding="utf-8"))
        specs.append(next(s for s in existing["cases"] if s["name"] == "satellite"))
    names = [s["name"] for s in specs]
    if not specs or len(set(names)) != len(names):
        raise ValueError("Each stage needs a nonempty, uniquely named set of instances")
    if args.cases and set(args.cases) - set(names):
        raise ValueError("Available " + stage + " cases: " + ", ".join(names))
    return [{**s, **({"path": str(root / s["path"])} if "path" in s else {})}
            for s in specs if not args.cases or s["name"] in args.cases]


def peer_seed(base, index):
    return (base + 104729 * index) % (1 << 31)


def plan(args, specs):
    """Freeze worker seeds separately from randomized scheduling order."""
    generator = random.Random(args.order_seed)
    workers = args.workers
    supervisor = args.supervisor or workers[0]
    waves = []
    number = 0

    def add(spec, modes, base, repeat, limit, **fields):
        nonlocal number
        wave = []
        for mode, worker in modes:
            number += 1
            actual = peer_seed(base, workers.index(worker)) if mode == "single" else base
            wave.append(dict(number=number, model=spec["name"], mode=mode,
                             worker=worker, seed=base, requested_seed=actual,
                             repeat=repeat, time_limit=limit, warmup=False, **fields))
        waves.append(wave)

    singles = [("single", w) for w in workers]
    if args.warmup_seconds:
        for repeat in range(1, args.warmup_repeats + 1):
            add(specs[0], singles, args.seeds[0], 1, args.warmup_seconds,
                warmup_repeat=repeat)
            for case in waves[-1]:
                case["warmup"] = True
        if args.modes:
            add(specs[0], [("portfolio", supervisor)], args.seeds[0], 1, args.warmup_seconds)
            waves[-1][0]["warmup"] = True

    blocks = [(s, seed, repeat) for repeat in range(1, args.repeats + 1)
              for s in specs for seed in args.seeds]
    generator.shuffle(blocks)
    # Screen on solo behavior only. Keep the resulting baselines in each block.
    if args.stage in {"screen", "qualify"}:
        for block, (spec, seed, repeat) in enumerate(blocks, 1):
            add(spec, singles, seed, repeat, args.time_limit, block=block,
                wave_position=1, qualification=True)
    for block, (spec, seed, repeat) in enumerate(blocks, 1):
        arms = [[(mode, supervisor)] for mode in args.modes]
        if args.stage == "confirm":
            arms.append(singles)
        generator.shuffle(arms)
        for position, jobs in enumerate(arms, 1 if args.stage == "confirm" else 2):
            add(spec, jobs, seed, repeat, args.time_limit, block=block, wave_position=position)
    return waves


def qualification_issue(singles):
    if all(s.get("too_fast_for_performance") for s in singles):
        return "both solos proved the answer in under five seconds"
    if all(s.get("objective") is None for s in singles):
        return "neither solo found a feasible schedule in the qualification budget"
    return None


def qualification_results(records):
    groups = {}
    for record in records:
        if record.get("qualification"):
            groups.setdefault((record["model"], record["seed"]), []).append(record)
    return [f"{model} seed {seed}: {issue}" for (model, seed), singles in groups.items()
            if len(singles) == 2 and (issue := qualification_issue(singles))]


def check_workers(args, modes, revision=None, require_idle=False):
    """Direct ping checks the named endpoints before any trial starts."""
    from remote import RemoteError, connection, request
    from remote_config import resolve_remote

    opts = argparse.Namespace(command="probe", request_timeout=15,
                              worker=args.workers[0], server=resolve_remote(args.server, args.workers[0])[0])
    evidence = {}
    revisions = {revision} if revision else set()
    try:
        with connection(opts) as (messenger, _transport):
            for worker in args.workers:
                opts.worker = worker
                hello = request(messenger, opts, {"op": "ping", "trials": True})
                counts = hello.get("job_counts") or {}
                if require_idle and any(counts.get(state, 0) for state in ("running", "queued", "paused")):
                    raise ValueError(f"{worker} already has runnable work. Start the saved plan once that queue finishes.")
                capabilities = set(hello.get("cooperative_modes", []))
                missing = sorted(set(modes) - capabilities)
                if missing:
                    raise ValueError(worker + " lacks trial modes: " + ", ".join(missing)
                                     + ". Check the worker installation before running this plan.")
                worker_revision = hello.get("trial_revision")
                if worker_revision:
                    revisions.add(worker_revision)
                    if len(revisions) > 1:
                        raise ValueError(f"{worker} reports revision {worker_revision}. Trial hosts and client must use the same build.")
                evidence[worker] = {key: hello[key] for key in (
                    "instance", "hardware", "cooperative_modes", "trial_revision", "observed_backend_versions", "job_counts"
                ) if key in hello}
    except RemoteError as error:
        raise ValueError(f"Trial preflight could not reach {opts.worker}: {error}") from error
    return evidence
