"""Deterministic scheduling fixtures; no solved schedule is submitted by default."""


def production():
    """Select profitable orders through fabrication, assembly and inspection.

    Eighteen orders share two fabrication stations, two assembly stations, one
    inspector and four people. Each order has a release time and deadline.
    Operations occur at most once; only completed inspections earn utility.
    The single-order witness establishes feasibility, not optimality.
    """
    horizon = 90
    resources = [(1, "People", 4), (2, "Fabrication stations", 2),
                 (3, "Assembly stations", 2), (4, "Inspectors", 1)]
    model = {
        "simulation_duration": horizon,
        "resource_dictionary": {"resources": [
            {"id": key, "name": name, "min": 0, "max": capacity}
            for key, name, capacity in resources
        ]},
        "initial_resource_levels": {str(key): capacity for key, _, capacity in resources},
        "event_dictionary": {"events": []},
        "event_maximum_occurrences": {},
        "event_order_precedences": {},
        "event_time_restrictions": {}
    }
    witness = {"simulation_duration": horizon, "starts": [[] for _ in range(horizon + 1)]}
    for order in range(18):
        durations = [7 + (order * 5) % 9, 6 + (order * 7) % 11, 2 + order % 4]
        release = (order * 7) % 19
        deadline = 50 + (order * 11) % 41
        utility = 80 + (order * 37) % 101
        previous = None
        time = release
        for stage, (name, duration, resource) in enumerate(zip(
                ("Fabricate", "Assemble", "Inspect"), durations, (2, 3, 4))):
            event = 3 * order + stage + 1
            people = 2 if stage == 1 else 1
            model["event_dictionary"]["events"].append({
                "id": event,
                "name": f"{name} order {order + 1:02d}",
                "duration": duration,
                "utility": utility if stage == 2 else 0,
                "resource_use": {
                    "1": [-people] + [0] * (duration - 1) + [people],
                    str(resource): [-1] + [0] * (duration - 1) + [1]
                }
            })
            model["event_maximum_occurrences"][str(event)] = 1
            if previous is not None:
                model["event_order_precedences"][str(event)] = {
                    "precedences": [{"antecedent": previous}]
                }
            intervals = []
            if release:
                intervals.append([0, release])
            if deadline < horizon:
                intervals.append([deadline, horizon])
            if intervals:
                model["event_time_restrictions"][str(event)] = {
                    "forbidden_run_intervals": intervals
                }
            if order == 0:
                witness["starts"][time].append(event)
                time += duration
            previous = event
    return model, witness
