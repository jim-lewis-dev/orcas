"""Convert public scheduling instance data to ORCAS and replay answers independently."""

from dataclasses import dataclass
import json
from pathlib import Path

from benchmarks.models import production


DATA = Path(__file__).with_name("fixtures") / "published_instances.json"


@dataclass(frozen=True)
class Activity:
    duration: int
    demands: tuple
    predecessors: tuple


def instance(name):
    """Return capacities and topologically numbered operations (IDs start at 1)."""
    fixtures = json.loads(DATA.read_text(encoding="utf-8"))
    if name.startswith("psplib_"):
        record = fixtures[name]
        activities = record["activities"]
        predecessors = [[] for _ in activities]
        for event, (_, _, successors) in enumerate(activities, 1):
            for successor in successors:
                predecessors[successor - 1].append(event)
        return tuple(record["capacity"]), [
            Activity(duration, tuple(demands), tuple(before))
            for (duration, demands, _), before in zip(activities, predecessors)
        ]

    compact = name.endswith("_compact")
    original = name.removesuffix("_compact")
    if original not in ("ta01", "ta02"):
        raise ValueError(f"Unknown published instance {name!r}")
    jobs = fixtures[original]["jobs"]
    machine_count = 6 if compact else 15
    activities = []
    for job in jobs[:10] if compact else jobs:
        previous = ()
        for machine, original_duration in job:
            if machine > machine_count:
                continue
            duration = (original_duration + 9) // 10 if compact else original_duration
            demands = tuple(int(i == machine) for i in range(1, machine_count + 1))
            activities.append(Activity(duration, demands, previous))
            previous = (len(activities),)
    return (1,) * machine_count, activities


def replay(capacities, operations, starts):
    """Return the true makespan after checking the original scheduling constraints."""
    if set(starts) != set(range(1, len(operations) + 1)):
        raise ValueError("Schedule must contain every original operation exactly once")
    if any(type(t) is not int or t < 0 for t in starts.values()):
        raise ValueError("Start times must be nonnegative integers")
    ends = {i: starts[i] + op.duration for i, op in enumerate(operations, 1)}
    end = max(ends.values())
    changes = {}
    for i, op in enumerate(operations, 1):
        if any(ends[p] > starts[i] for p in op.predecessors):
            raise ValueError(f"Predecessor unfinished at operation {i}")
        for tick, sign in ((starts[i], 1), (ends[i], -1)):
            delta = changes.setdefault(tick, [0] * len(capacities))
            for machine, demand in enumerate(op.demands):
                delta[machine] += sign * demand
    levels = [0] * len(capacities)
    for tick, delta in sorted(changes.items()):
        levels = [load + change for load, change in zip(levels, delta)]
        if any(load > capacity for load, capacity in zip(levels, capacities)):
            raise ValueError(f"Resource capacity exceeded at tick {tick}")
    return end


def horizon_and_windows(capacities, operations):
    """A feasible greedy horizon and precedence-only earliest/latest windows."""
    count = len(operations)
    successors = [[] for _ in range(count + 1)]
    earliest = [0] * (count + 1)
    successors_duration = [0] * (count + 1)
    for i, op in enumerate(operations, 1):
        for p in op.predecessors:
            successors[p].append(i)
            earliest[i] = max(earliest[i], earliest[p] + operations[p - 1].duration)
    for i in range(count, 0, -1):
        successors_duration[i] = max(
            (operations[j - 1].duration + successors_duration[j] for j in successors[i]),
            default=0)
    remaining = set(range(1, count + 1))
    starts = {}
    # Serial schedule generation scheme. Process longest remaining chains first.
    # This witness supplies a safe finite horizon only; no starts enter the model.
    usage = []
    while remaining:
        ready = (i for i in remaining if all(p in starts for p in operations[i - 1].predecessors))
        i = max(ready, key=lambda j: (operations[j - 1].duration + successors_duration[j], -j))
        op = operations[i - 1]
        t = max((starts[p] + operations[p - 1].duration for p in op.predecessors), default=0)
        loads = [(r, amount) for r, amount in enumerate(op.demands) if amount]
        while t < len(usage):
            conflict = next((tick for tick in range(t, min(t + op.duration, len(usage)))
                             if any(usage[tick][r] + amount > capacities[r] for r, amount in loads)), None)
            if conflict is None:
                break
            t = conflict + 1
        starts[i] = t
        remaining.remove(i)
        while len(usage) < t + op.duration:
            usage.append([0] * len(capacities))
        for row in usage[t:t + op.duration]:
            for r, amount in loads:
                row[r] += amount
    horizon = replay(capacities, operations, starts)
    lower = max(earliest[i] + op.duration for i, op in enumerate(operations, 1))
    for r, capacity in enumerate(capacities):
        energy = sum(op.duration * op.demands[r] for op in operations)
        lower = max(lower, (energy + capacity - 1) // capacity)
    return horizon, lower, earliest, successors_duration


def encode(capacities, operations):
    """Every feasible ORCAS solution scores exactly minus its original makespan."""
    horizon, lower, earliest, tail = horizon_and_windows(capacities, operations)
    terminal = set(range(1, len(operations) + 1))
    for op in operations:
        terminal.difference_update(op.predecessors)
    done = len(capacities) + 1
    last_tick = done + 1
    events = []
    mandatory = {}
    restrictions = {}
    precedences = {}
    resources = [
        {"id": i, "name": f"Resource {i}", "min": 0, "max": cap}
        for i, cap in enumerate(capacities, 1)
    ]
    levels = {str(i): cap for i, cap in enumerate(capacities, 1)}
    for i, title in [(done, "Terminals completed"), (last_tick, "Terminals in their final tick")]:
        resources.append({"id": i, "name": title, "min": 0, "max": len(terminal)})
        levels[str(i)] = 0

    def restrict(event, lo, hi):
        intervals = []
        if lo > 0:
            intervals.append([0, lo])
        if hi < horizon:
            intervals.append([hi, horizon])
        if intervals:
            restrictions[str(event)] = {"forbidden_run_intervals": intervals}

    for i, op in enumerate(operations, 1):
        use = {str(r): [-q] + [0] * (op.duration - 1) + [q]
               for r, q in enumerate(op.demands, 1) if q}
        if i in terminal:
            use[str(done)] = [0] * op.duration + [1]
            use[str(last_tick)] = [0] * (op.duration - 1) + [1, -1]
        events.append({"id": i, "name": f"Operation {i}", "duration": op.duration,
                       "utility": 0, "resource_use": use})
        mandatory[str(i)] = 1
        if op.predecessors:
            precedences[str(i)] = {"precedences": [{"antecedent": p} for p in op.predecessors]}
        restrict(i, earliest[i], horizon - tail[i])
    markers = []
    for end in range(lower, horizon + 1):
        marker = len(events) + 1
        markers.append(str(marker))
        events.append({"id": marker, "name": f"Complete at {end}", "duration": 1,
                       "utility": -end, "resource_use": {str(done): [0, -len(terminal)],
                                                          str(last_tick): [-1, 1]}})
        restrict(marker, end - 1, end)
    mandatory["{" + ",".join(markers) + "}"] = 1
    return {"simulation_duration": horizon, "resource_dictionary": {"resources": resources},
            "initial_resource_levels": levels, "event_dictionary": {"events": events},
            "event_minimum_occurrences": dict(mandatory), "event_maximum_occurrences": dict(mandatory),
            "event_time_restrictions": restrictions, "event_order_precedences": precedences}


def benchmark_model(name):
    if name == "production_shift":
        model, _ = production()
        # A second shop configuration, fixed before screening. Staffing and
        # operation durations change the bottleneck and the profitable order mix.
        model["resource_dictionary"]["resources"][0]["max"] = 3
        model["initial_resource_levels"]["1"] = 3
        for event in model["event_dictionary"]["events"]:
            order, stage = divmod(event["id"] - 1, 3)
            old_duration = event["duration"]
            duration = max(2, old_duration + (order + 2 * stage) % 5 - 2)
            event["duration"] = duration
            for resource, profile in event["resource_use"].items():
                event["resource_use"][resource] = [profile[0]] + [0] * (duration - 1) + [profile[-1]]
            if stage == 2:
                event["utility"] = 75 + (order * 53) % 107
        return model
    return encode(*instance(name))


def verify_result(name, timeline, utility):
    """Check returned starts and score without relying on the ORCAS objective."""
    capacities, operations = instance(name)
    starts = {}
    horizon, lower, _, _ = horizon_and_windows(capacities, operations)
    rows = timeline["starts"]
    if timeline.get("simulation_duration") != horizon or len(rows) != horizon + 1:
        raise ValueError("Returned timeline has the wrong horizon")
    markers = []
    for tick, row in enumerate(rows):
        for event in row:
            if type(event) is not int or event < 1:
                raise ValueError("Invalid event ID in result")
            if event <= len(operations):
                if event in starts:
                    raise ValueError(f"Repeated operation {event}")
                starts[event] = tick
            else:
                markers.append((event, tick))
    makespan = replay(capacities, operations, starts)
    expected_marker = len(operations) + 1 + makespan - lower
    if makespan > horizon or markers != [(expected_marker, makespan - 1)] or utility != -makespan:
        raise ValueError(f"Claimed utility {utility} disagrees with replayed makespan {makespan}")
    return makespan
