"""Bound-aware summaries of explicit WAVE experiments, without solver effects.

The objective is integral. Valid solver upper bounds are rounded down before
arithmetic, so gain and interaction bounds remain exact Python integers.
Unknown cases can supply an upper bound, but never a validated incumbent.
"""

import copy
import math


STATUSES = {"optimal", "feasible", "infeasible", "unknown", "invalid_model",
            "error", "unbounded", "not_run", "unsupported"}
INCUMBENT_STATUSES = {"optimal", "feasible"}
REDUCTION_KINDS = {"resource_initial", "resource_max", "horizon"}


def _number(value):
    return type(value) in (int, float) and (type(value) is int or math.isfinite(value))


def _interval(lower=None, upper=None):
    return {"lower": lower, "upper": upper}


def _utility(record):
    status = record["status"]
    if status not in INCUMBENT_STATUSES | {"unknown"}:
        return None
    objective = record.get("objective") if status in INCUMBENT_STATUSES else None
    if status == "optimal":
        return _interval(objective, objective)
    bound = record.get("best_bound")
    upper = math.floor(bound) if _number(bound) and (objective is None or bound >= objective) else None
    return _interval(objective, upper)


def _combination(terms):
    """Enclose a signed sum; an absent endpoint stays absent, never zero."""
    if any(interval is None for _, interval in terms):
        return None
    result = {}
    for end in ("lower", "upper"):
        values = [(coefficient, interval[end if coefficient > 0 else
                                        ("upper" if end == "lower" else "lower")])
                  for coefficient, interval in terms]
        result[end] = (sum(coefficient * value for coefficient, value in values)
                       if all(value is not None for _, value in values) else None)
    return result


def _sign(interval):
    if interval is None:
        return "not_comparable"
    lower, upper = interval["lower"], interval["upper"]
    if lower is not None and lower > 0:
        return "positive"
    if upper is not None and upper < 0:
        return "negative"
    if lower == upper == 0:
        return "zero"
    return "undetermined"


def _attainment(record, interval, value):
    if value is None:
        return None
    status = record["status"]
    if status == "infeasible":
        return "excluded"
    if status in {"invalid_model", "error", "not_run", "unbounded", "unsupported"}:
        return status
    if interval["lower"] is not None and interval["lower"] >= value:
        return "attained"
    if interval["upper"] is not None and interval["upper"] < value:
        return "excluded"
    return "undetermined"


def _effective(record, dimensions):
    return {name: value for name, value in record["changes"].items()
            if value != dimensions[name]["baseline_value"]}


def _representative(records):
    """Choose one actual observation; do not splice bounds from separate runs."""
    if not records:
        return None
    priority = {"optimal": 0, "feasible": 1, "unknown": 2, "infeasible": 3}
    return min(records, key=lambda record: (
        priority.get(record["status"], 4),
        -(record.get("objective") or 0) if record["status"] in INCUMBENT_STATUSES else 0,
        record["id"]))


def _thresholds(cases, dimensions, effective):
    result = {}
    for name, dimension in dimensions.items():
        baseline = dimension["baseline_value"]
        if not _number(baseline):
            continue
        values = []
        for value in dimension["values"]:
            if _number(value) and value != baseline and value not in values:
                values.append(value)
        points = []
        for value in values:
            observations = [record for record in cases if effective[record["id"]] == {name: value}]
            points.append((value, observations, _representative(observations)))
        summary = {"baseline_value": baseline,
                   "scope": "explicit_single_dimension_samples",
                   "sampled_values": sorted(value for value, observations, _ in points if observations)}
        for direction in ("decrease", "increase"):
            directed = sorted((point for point in points
                               if (point[0] < baseline if direction == "decrease" else point[0] > baseline)),
                              key=lambda point: abs(point[0] - baseline))
            found = next((point for point in directed
                          if point[2] is not None and point[2]["delta_status"] == "positive"), None)
            unresolved = []
            for value, observations, record in directed:
                if found is not None and abs(value - baseline) >= abs(found[0] - baseline):
                    break
                delta = record["delta_interval"] if record else None
                cannot_improve = (record is not None and
                                  (record["status"] == "infeasible" or
                                   (delta is not None and delta["upper"] is not None and delta["upper"] <= 0)))
                if not cannot_improve:
                    unresolved.append({"value": value,
                                       "case_ids": [item["id"] for item in observations],
                                       "status": record["status"] if record else "not_run"})
            summary[direction] = {
                "nearest_proven_improvement": (
                    {"case_id": found[2]["id"], "value": found[0],
                     "delta_interval": copy.deepcopy(found[2]["delta_interval"])} if found else None),
                "unresolved_nearer_points": unresolved}
        result[name] = summary
    return result


def _interactions(cases, dimensions, pairs, effective, baseline):
    result = []
    for names in pairs:
        left, right = names
        for case in cases:
            changes = effective[case["id"]]
            if set(changes) != {left, right}:
                continue
            singles = {name: _representative([record for record in cases
                       if effective[record["id"]] == {name: changes[name]}]) for name in names}
            components = [case, singles[left], singles[right], baseline]
            comparable = all(record is not None and record["status"] in INCUMBENT_STATUSES
                             for record in components)
            interval = (_combination([(1, case["utility_interval"]),
                                      (-1, singles[left]["utility_interval"]),
                                      (-1, singles[right]["utility_interval"]),
                                      (1, baseline["utility_interval"])]) if comparable else None)
            item = {"dimensions": list(names), "changes": copy.deepcopy(changes),
                    "pair_case_id": case["id"],
                    "single_case_ids": {name: singles[name]["id"] if singles[name] else None for name in names},
                    "interaction_interval": interval, "status": _sign(interval)}
            if not comparable:
                item["reason"] = "baseline, pair, and both singles need validated feasible schedules"
            result.append(item)
    return result


def _reductions(cases, dimensions, effective, metadata):
    result = {"scope": "tested_pure_reductions", **metadata,
              "candidates": [], "nondominated_case_ids": [], "dominated_case_ids": [],
              "unresolved_case_ids": [], "excluded_case_ids": [], "joint_case_ids": []}
    # Names label experiments, not physical axes: several experiments can test
    # the same model field. Keep the supplied labels in the report, but compare
    # amounts by the actual property/resource (or the one simulation horizon).
    targets = {name: ((dimension["kind"],) if dimension["kind"] == "horizon" else
                      (dimension["kind"], dimension["resource_id"]))
               for name, dimension in dimensions.items() if dimension["kind"] in REDUCTION_KINDS}
    amounts_by_case = {}
    for case in cases:
        changes = effective[case["id"]]
        if not changes or not all(dimensions[name]["kind"] in REDUCTION_KINDS
                                  and _number(value) and _number(dimensions[name]["baseline_value"])
                                  and value < dimensions[name]["baseline_value"]
                                  for name, value in changes.items()):
            continue
        status = case["preservation_status"]
        if status == "attained":
            amounts = {name: dimensions[name]["baseline_value"] - value for name, value in changes.items()}
            amounts_by_case[case["id"]] = {targets[name]: amount for name, amount in amounts.items()}
            result["candidates"].append({"case_id": case["id"], "values": copy.deepcopy(changes),
                "amounts": amounts,
                "utility_interval": copy.deepcopy(case["utility_interval"])})
            if len(changes) >= 2:
                result["joint_case_ids"].append(case["id"])
        elif status == "excluded":
            result["excluded_case_ids"].append(case["id"])
        else:
            # An unavailable floor is also an unresolved comparison, not proof.
            result["unresolved_case_ids"].append(case["id"])
    candidates = result["candidates"]
    for candidate in candidates:
        dominated = False
        for other in candidates:
            if other is candidate:
                continue
            own_amounts = amounts_by_case[candidate["case_id"]]
            other_amounts = amounts_by_case[other["case_id"]]
            axes = own_amounts.keys() | other_amounts.keys()
            amounts = [(other_amounts.get(axis, 0), own_amounts.get(axis, 0)) for axis in axes]
            lower, upper = other["utility_interval"]["lower"], candidate["utility_interval"]["upper"]
            if (upper is not None and lower >= upper and all(a >= b for a, b in amounts)
                    and (lower > upper or any(a > b for a, b in amounts))):
                dominated = True
                break
        result["dominated_case_ids" if dominated else "nondominated_case_ids"].append(candidate["case_id"])
    return result


def analyze(records, dimensions, pairs, target=None, utility_floor=None):
    """Return evidence limited to supplied values and pairs; leave inputs intact.

    ``utility_floor`` governs preservation and reductions independently of the
    target. Without it, a validated baseline incumbent supplies that floor.
    Nondominated reductions are conservative comparisons among tested cases,
    not a claim that unexplored changes or unresolved cases cannot improve them.
    """
    for name, value in (("target", target), ("utility_floor", utility_floor)):
        if value is not None and type(value) is not int:
            raise ValueError(name + " must be an integer or null")
    dimension_map = {}
    for dimension in dimensions:
        name = dimension["name"]
        if name in dimension_map:
            raise ValueError("duplicate dimension name: " + name)
        dimension_map[name] = dimension
    requested_pairs = []
    for pair in pairs:
        if len(pair) != 2 or pair[0] == pair[1] or any(name not in dimension_map for name in pair):
            raise ValueError("interaction must name two distinct prepared dimensions")
        if frozenset(pair) not in {frozenset(item) for item in requested_pairs}:
            requested_pairs.append(list(pair))
    cases = copy.deepcopy(records)
    identifiers = set()
    effective = {}
    baseline = None
    for case in cases:
        identifier = case["id"]
        if identifier in identifiers:
            raise ValueError("duplicate case id: " + identifier)
        identifiers.add(identifier)
        if case["status"] not in STATUSES:
            raise ValueError("unknown case status: " + str(case["status"]))
        if any(name not in dimension_map for name in case["changes"]):
            raise ValueError("case changes refer to an unprepared dimension")
        if case["status"] in INCUMBENT_STATUSES and type(case.get("objective")) is not int:
            raise ValueError("validated case needs an integer objective: " + identifier)
        case["utility_interval"] = _utility(case)
        effective[identifier] = _effective(case, dimension_map)
        if identifier == "baseline":
            if effective[identifier]:
                raise ValueError("baseline case must not change the prepared model")
            baseline = case
    if baseline is None:
        raise ValueError("analysis requires a baseline case")
    floor = baseline["objective"] if baseline["status"] in INCUMBENT_STATUSES else None
    basis = ("proven_optimum" if baseline["status"] == "optimal" else
             "incumbent_floor" if baseline["status"] == "feasible" else "unavailable")
    metadata = {"baseline_floor": floor, "baseline_basis": basis,
                "preservation_floor": utility_floor if utility_floor is not None else floor,
                "preservation_basis": "explicit_floor" if utility_floor is not None else basis}
    for case in cases:
        # A case minus itself is exactly zero even if its optimum is not proved.
        case["delta_interval"] = (_interval(0, 0) if case is baseline and floor is not None else
                                  _combination([(1, case["utility_interval"]),
                                                (-1, baseline["utility_interval"])]))
        case["delta_status"] = _sign(case["delta_interval"])
        case["target_status"] = _attainment(case, case["utility_interval"], target)
        case["preservation_status"] = _attainment(case, case["utility_interval"], metadata["preservation_floor"])
    return {"cases": cases,
            "thresholds": _thresholds(cases, dimension_map, effective),
            "interactions": _interactions(cases, dimension_map, requested_pairs, effective, baseline),
            "target": {"value": target, **metadata},
            "reductions": _reductions(cases, dimension_map, effective, metadata)}
