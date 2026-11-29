"""Strict WAVE study configuration and isolated ORCAS scenario transformations.

This module validates study structure, selectors and numeric representation. ORCAS
remains responsible for model validity and feasibility after each transformation.
"""

from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import re

INT_MIN = -(2**31)
INT_MAX = 2**31 - 1
SAFE_INTEGER = 2**53 - 1

RESOURCE_KINDS = {"resource_initial", "resource_min", "resource_max", "final_min", "final_max", "final_exact"}
COUNT_KINDS = {"event_min_occurrences", "event_max_occurrences"}
# The public alternative field names identify what each experiment changes.
# Internal kinds are shared with the analysis code, not accepted as study input.
EXPERIMENT_FIELDS = {
    "initial_levels": "resource_initial",
    "minimum_levels": "resource_min",
    "maximum_levels": "resource_max",
    "final_minimum_levels": "final_min",
    "final_maximum_levels": "final_max",
    "final_levels": "final_exact",
    "simulation_durations": "horizon",
    "minimum_occurrences": "event_min_occurrences",
    "maximum_occurrences": "event_max_occurrences",
    "resource_use_profiles": "event_profile",
    "event_alternatives": "event_duration",
    "forbidden_intervals": "forbidden_intervals",
    "dependencies": "event_dependencies",
    "locked_starts": "event_start_locks",
    "resource_deltas": "event_delta",
}
ALTERNATIVE_FIELDS = {kind: field for field, kind in EXPERIMENT_FIELDS.items()}
SELECTORS = ("event_id", "event_ids", "resource_id", "offset")
LEVEL_FIELDS = {"resource_initial": "initial_resource_levels", "final_min": "final_resource_min_levels",
                "final_max": "final_resource_max_levels", "final_exact": "final_resource_levels"}
COUNT_FIELDS = {"event_min_occurrences": "event_minimum_occurrences", "event_max_occurrences": "event_maximum_occurrences"}


def _fail(path, message):
    raise ValueError(f"{path}: {message}")


def _object(value, path):
    if not isinstance(value, dict):
        _fail(path, "expected an object")
    return value


def _array(value, path):
    if not isinstance(value, list):
        _fail(path, "expected an array")
    return value


def _fields(value, allowed, required, path):
    _object(value, path)
    if any(not isinstance(key, str) for key in value):
        _fail(path, "object keys must be strings")
    unknown = set(value) - set(allowed)
    if unknown:
        _fail(path, f"unknown field {sorted(unknown)[0]!r}")
    missing = set(required) - set(value)
    if missing:
        _fail(path, f"missing field {sorted(missing)[0]!r}")


def _integer(value, path, minimum=INT_MIN, maximum=INT_MAX):
    if isinstance(value, Decimal):
        if not value.is_finite() or value != value.to_integral_value():
            _fail(path, "expected an exact integer")
        if not minimum <= value <= maximum:
            _fail(path, f"integer must be in [{minimum}, {maximum}]")
        return int(value)
    if type(value) is not int:
        _fail(path, "expected an exact integer (booleans are not integers)")
    if not minimum <= value <= maximum:
        _fail(path, f"integer must be in [{minimum}, {maximum}]")
    return value


def _unicode(value, path="$", integral_limit=None):
    """Validate Unicode recursively; optionally normalize every numeric value."""
    if isinstance(value, str):
        try:
            value.encode("utf-8", "strict")
        except UnicodeError:
            _fail(path, "unpaired Unicode surrogate")
        return value
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            _fail(path, "object keys must be strings")
        return {_unicode(key, path): _unicode(item, f"{path}[{key!r}]", integral_limit)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_unicode(item, f"{path}[{index}]", integral_limit) for index, item in enumerate(value)]
    if isinstance(value, Decimal):
        if not value.is_finite():
            _fail(path, "nonfinite number")
        if integral_limit is not None:
            return _integer(value, path, -integral_limit - 1, integral_limit)
        # Do not expand giant exponent spellings into huge Python integers.
        if value == value.to_integral_value() and -SAFE_INTEGER <= value <= SAFE_INTEGER:
            return int(value)
    elif type(value) is float:
        _fail(path, "use exact JSON decimal numbers rather than floating-point values")
    elif type(value) is int and integral_limit is not None:
        return _integer(value, path, -integral_limit - 1, integral_limit)
    return value


def load_json(path):
    """Decode strict UTF-8 JSON without losing fractional decimal information.

    Exact integers in the safe JSON range become Python ints. Other numbers stay
    Decimal until contextual validation, allowing saved solution metadata to be
    discarded before enforcing the model's integer-only schema.
    """
    def pairs(entries):
        result = {}
        for key, value in entries:
            if key in result:
                _fail("$", f"duplicate object key {key!r}")
            result[key] = value
        return result

    def constant(value):
        _fail("$", f"nonfinite number {value}")

    try:
        text = Path(path).read_text(encoding="utf-8", errors="strict")
        value = json.loads(text, object_pairs_hook=pairs, parse_float=Decimal,
                           parse_int=Decimal, parse_constant=constant)
        return _unicode(value)
    except (ValueError, UnicodeError, ArithmeticError, RecursionError) as error:
        raise ValueError(f"{path}: {error}") from error


def _id_key(key, path):
    if not isinstance(key, str) or not re.fullmatch(r"(?:0|-?[1-9][0-9]*)", key):
        _fail(path, "expected a canonical integer ID key")
    return _integer(Decimal(key), path)


def _set_key(key, path):
    if not isinstance(key, str) or len(key) < 3 or key[0] != "{" or key[-1] != "}":
        _fail(path, "expected an event ID set key")
    ids = [_id_key(part.strip(), path) for part in key[1:-1].split(",")]
    return "{" + ",".join(str(value) for value in sorted(set(ids))) + "}"


def normalize_model(base):
    """Copy a model, discard saved results, and preserve exact int32 inputs."""
    _object(base, "base")
    if "solution" in base:
        _object(base["solution"], "base.solution")
    model = {key: deepcopy(value) for key, value in base.items() if key != "solution"}
    model = _unicode(model, "base", INT_MAX)
    # Core permits ordering/spacing/repeated-ID aliases within event set keys.
    # Canonicalizing here makes selectors replace the intended existing bound.
    for field in COUNT_FIELDS.values():
        if field not in model:
            continue
        normalized = {}
        for key, value in _object(model[field], f"base.{field}").items():
            canonical = _set_key(key, f"base.{field}[{key!r}]") if key.startswith("{") else str(_id_key(key, field))
            if canonical in normalized:
                _fail(f"base.{field}", "duplicate event set after normalizing its IDs")
            normalized[canonical] = value
        model[field] = normalized
    return model


def _index(model, field, items_field):
    dictionary = _object(model.get(field), f"base.{field}")
    result = {}
    for index, item in enumerate(_array(dictionary.get(items_field), f"base.{field}.{items_field}")):
        path = f"base.{field}.{items_field}[{index}]"
        _object(item, path)
        identifier = _integer(item.get("id"), path + ".id")
        if identifier in result:
            _fail(path, f"duplicate ID {identifier}")
        result[identifier] = item
    return result


def _reference(value, index, path):
    identifier = _integer(value, path)
    if identifier not in index:
        _fail(path, f"unknown ID {identifier}")
    return identifier


def _count_key(dimension):
    return str(dimension["event_id"]) if "event_id" in dimension else "{" + ",".join(map(str, dimension["event_ids"])) + "}"


def _profile(value, path):
    return [_integer(delta, f"{path}[{index}]") for index, delta in enumerate(_array(value, path))]


def _dependencies(value, events, path):
    result = []
    for index, rule in enumerate(_array(value, path)):
        where = f"{path}[{index}]"
        _fields(rule, {"antecedent", "delay", "one_time_gate"}, {"antecedent"}, where)
        item = {"antecedent": _reference(rule["antecedent"], events, where + ".antecedent")}
        if "delay" in rule:
            item["delay"] = _integer(rule["delay"], where + ".delay", 0)
        if "one_time_gate" in rule and type(rule["one_time_gate"]) is not bool:
            _fail(where + ".one_time_gate", "expected a boolean")
        item["one_time_gate"] = rule.get("one_time_gate", False)
        result.append(item)
    return result


def _value(value, dimension, resources, events, path):
    kind = dimension["kind"]
    if kind in RESOURCE_KINDS:
        return None if value is None and kind.startswith("final_") else _integer(value, path)
    if kind in COUNT_KINDS:
        return None if value is None and kind == "event_max_occurrences" else _integer(value, path, 0)
    if kind == "horizon":
        return _integer(value, path, 1, INT_MAX - 2)
    if kind == "event_delta":
        return _integer(value, path)
    if kind == "event_profile":
        return None if value is None else _profile(value, path)
    if kind == "event_duration":
        _fields(value, {"duration", "resource_use"}, {"duration", "resource_use"}, path)
        duration = _integer(value["duration"], path + ".duration", 0, INT_MAX - 1)
        profiles = {}
        for key, profile in _object(value["resource_use"], path + ".resource_use").items():
            resource = _reference(_id_key(key, path + ".resource_use"), resources, path + ".resource_use")
            profiles[str(resource)] = _profile(profile, f"{path}.resource_use[{key!r}]")
        return {"duration": duration, "resource_use": profiles}
    if kind == "forbidden_intervals":
        intervals = []
        for index, interval in enumerate(_array(value, path)):
            where = f"{path}[{index}]"
            _array(interval, where)
            if len(interval) != 2:
                _fail(where, "expected [start, end]")
            intervals.append([_integer(endpoint, f"{where}[{j}]") for j, endpoint in enumerate(interval)])
        return intervals
    if kind == "event_dependencies":
        return _dependencies(value, events, path)
    if kind == "event_start_locks":
        times = [_integer(time, f"{path}[{index}]", 0) for index, time in enumerate(_array(value, path))]
        if len(set(times)) != len(times):
            _fail(path, "duplicate start times")
        return sorted(times)
    _fail(path, f"unsupported dimension kind {kind!r}")


def _baseline(model, dimension, resources, events):
    kind = dimension["kind"]
    if kind == "horizon":
        return model["simulation_duration"]
    if kind in LEVEL_FIELDS:
        default = 0 if kind == "resource_initial" else None
        return model.get(LEVEL_FIELDS[kind], {}).get(str(dimension["resource_id"]), default)
    if kind in {"resource_min", "resource_max"}:
        return resources[dimension["resource_id"]][kind.removeprefix("resource_")]
    if kind in COUNT_FIELDS:
        default = 0 if kind == "event_min_occurrences" else None
        return model.get(COUNT_FIELDS[kind], {}).get(_count_key(dimension), default)
    event_id = dimension["event_id"]
    event = events[event_id]
    if kind == "event_duration":
        return {"duration": event["duration"], "resource_use": deepcopy(event.get("resource_use", {}))}
    if kind in {"event_profile", "event_delta"}:
        profile = event.get("resource_use", {}).get(str(dimension["resource_id"]))
        if kind == "event_profile":
            return deepcopy(profile)
        return profile[dimension["offset"]]
    if kind == "forbidden_intervals":
        return deepcopy(model.get("event_time_restrictions", {}).get(str(event_id), {}).get("forbidden_run_intervals", []))
    if kind == "event_dependencies":
        return _dependencies(model.get("event_order_precedences", {}).get(str(event_id), {}).get("precedences", []),
                             events, "baseline dependencies")
    if kind == "event_start_locks":
        return sorted(model.get("event_start_locks", {}).get(str(event_id), []))
    raise AssertionError(kind)


def _write_paths(dimension):
    kind = dimension["kind"]
    if kind == "horizon":
        return [("simulation_duration",)]
    if kind in LEVEL_FIELDS:
        return [(LEVEL_FIELDS[kind], str(dimension["resource_id"]))]
    if kind in {"resource_min", "resource_max"}:
        return [("resources", dimension["resource_id"], kind.removeprefix("resource_"))]
    if kind in COUNT_FIELDS:
        return [(COUNT_FIELDS[kind], _count_key(dimension))]
    event = ("events", dimension["event_id"])
    if kind == "event_duration":
        return [event + ("duration",), event + ("resource_use",)]
    if kind in {"event_delta", "event_profile"}:
        path = event + ("resource_use", str(dimension["resource_id"]))
        return [path + (dimension["offset"],)] if kind == "event_delta" else [path]
    field = {"forbidden_intervals": "event_time_restrictions", "event_dependencies": "event_order_precedences",
             "event_start_locks": "event_start_locks"}[kind]
    return [(field, dimension["event_id"])]


def _collide(left, right):
    return any(a[:min(len(a), len(b))] == b[:min(len(a), len(b))]
               for a in _write_paths(left) for b in _write_paths(right))


def _automatic_name(dimension, alternative_field):
    """Make an informative report label without requiring a user-supplied name."""
    target = []
    if "event_id" in dimension:
        target.append(f"Event {dimension['event_id']}")
    elif "event_ids" in dimension:
        target.append("Events " + ", ".join(map(str, dimension["event_ids"])))
    if "resource_id" in dimension:
        target.append(f"Resource {dimension['resource_id']}")
    if "offset" in dimension:
        target.append(f"offset {dimension['offset']}")
    description = alternative_field.replace("_", " ")
    return (", ".join(target) + ": " + description) if target else description.capitalize()


def prepare_study(base, study):
    """Validate public experiments and prepare isolated case transformations."""
    model = normalize_model(base)
    resources = _index(model, "resource_dictionary", "resources")
    events = _index(model, "event_dictionary", "events")
    _fields(study, {"experiment", "combine", "target", "utility_floor"}, {"experiment"}, "study")
    experiments = _array(study["experiment"], "study.experiment")
    # Reserve every explicit name before generating labels, including names
    # belonging to later entries. Adding an unnamed experiment cannot capture a
    # supplied name or make a combination point at a different experiment.
    explicit_names = set()
    for index, source in enumerate(experiments):
        path = f"study.experiment[{index}]"
        _object(source, path)
        if "name" in source:
            name = source["name"]
            if not isinstance(name, str) or not name.strip():
                _fail(path + ".name", "expected a nonempty string")
            _unicode(name, path + ".name")
            if name in explicit_names:
                _fail(path + ".name", "duplicate experiment name")
            explicit_names.add(name)
    dimensions = []
    names = {}
    used_names = set(explicit_names)
    for index, source in enumerate(experiments):
        path = f"study.experiment[{index}]"
        alternatives = [field for field in EXPERIMENT_FIELDS if field in source]
        if len(alternatives) != 1:
            _fail(path, "expected exactly one alternatives field, such as initial_levels or resource_use_profiles")
        alternative_field = alternatives[0]
        kind = EXPERIMENT_FIELDS[alternative_field]
        selectors = ({"resource_id"} if kind in RESOURCE_KINDS else
                     {"event_id", "event_ids"} if kind in COUNT_KINDS else
                     {"event_id", "resource_id", "offset"} if kind == "event_delta" else
                     {"event_id", "resource_id"} if kind == "event_profile" else
                     set() if kind == "horizon" else {"event_id"})
        _fields(source, {"name", alternative_field} | selectors, {alternative_field}, path)
        dimension = {"kind": kind, "explicit_name": "name" in source}
        if kind in COUNT_KINDS:
            if ("event_id" in source) == ("event_ids" in source):
                _fail(path, "specify exactly one of event_id or event_ids")
            if "event_ids" in source:
                ids = [_reference(value, events, path + ".event_ids") for value in _array(source["event_ids"], path + ".event_ids")]
                if not ids or len(set(ids)) != len(ids):
                    _fail(path + ".event_ids", "expected a nonempty array of distinct event IDs")
                dimension["event_ids"] = sorted(ids)
            else:
                dimension["event_id"] = _reference(source["event_id"], events, path + ".event_id")
        else:
            for selector in sorted(selectors - {"offset"}):
                if selector not in source:
                    _fail(path, f"missing field {selector!r}")
                dimension[selector] = _reference(source[selector], resources if selector == "resource_id" else events,
                                                   path + "." + selector)
        if kind == "event_delta":
            dimension["offset"] = _integer(source.get("offset"), path + ".offset", 0, events[dimension["event_id"]]["duration"])
            profile = events[dimension["event_id"]].get("resource_use", {}).get(str(dimension["resource_id"]))
            if profile is None:
                _fail(path, "resource_deltas requires an existing resource profile; use resource_use_profiles to add one explicitly")
            if dimension["offset"] >= len(profile):
                _fail(path + ".offset", "offset is outside the existing resource profile")
        if dimension["explicit_name"]:
            name = source["name"]
        else:
            label = _automatic_name(dimension, alternative_field)
            name = label
            suffix = 2
            while name in used_names:
                name = f"{label} ({suffix})"
                suffix += 1
            used_names.add(name)
        dimension["name"] = name
        baseline = _baseline(model, dimension, resources, events)
        values = [_value(value, dimension, resources, events, f"{path}.{alternative_field}[{j}]")
                  for j, value in enumerate(_array(source[alternative_field], path + "." + alternative_field))]
        seen = set()
        for value in values:
            fingerprint = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            if fingerprint in seen:
                _fail(path + "." + alternative_field, "duplicate alternatives after normalization")
            seen.add(fingerprint)
        dimension.update(values=values, baseline_value=baseline)
        dimensions.append(dimension)
        names[name] = dimension
    interactions = []
    seen_pairs = set()
    order = {dimension["name"]: index for index, dimension in enumerate(dimensions)}
    for index, pair in enumerate(_array(study.get("combine", []), "study.combine")):
        path = f"study.combine[{index}]"
        _array(pair, path)
        if len(pair) != 2 or any(not isinstance(name, str) or name not in explicit_names for name in pair):
            _fail(path, "expected two explicitly named experiments")
        if pair[0] == pair[1]:
            _fail(path, "a combination requires two different experiments")
        canonical = tuple(sorted(pair, key=order.get))
        if canonical in seen_pairs:
            _fail(path, "duplicate combination pair")
        if _collide(names[pair[0]], names[pair[1]]):
            _fail(path, "selected experiments have overlapping writes to the same model field")
        seen_pairs.add(canonical)
        interactions.append(list(canonical))
    prepared = {"dimensions": dimensions, "interactions": interactions}
    for field in ("target", "utility_floor"):
        if field in study:
            prepared[field] = _integer(study[field], "study." + field, -SAFE_INTEGER, SAFE_INTEGER)
    return prepared


def public_study(prepared):
    """Return a reusable study in the public schema, without analysis internals."""
    experiments = []
    for dimension in prepared["dimensions"]:
        experiment = {}
        if dimension["explicit_name"]:
            experiment["name"] = dimension["name"]
        for selector in SELECTORS:
            if selector in dimension:
                experiment[selector] = deepcopy(dimension[selector])
        experiment[ALTERNATIVE_FIELDS[dimension["kind"]]] = deepcopy(dimension["values"])
        experiments.append(experiment)
    result = {"experiment": experiments}
    if prepared["interactions"]:
        result["combine"] = deepcopy(prepared["interactions"])
    for field in ("target", "utility_floor"):
        if field in prepared:
            result[field] = prepared[field]
    return result


def _apply(model, dimension, value, resources, events):
    kind = dimension["kind"]
    value = deepcopy(value)
    if kind == "horizon":
        model["simulation_duration"] = value
    elif kind in LEVEL_FIELDS or kind in COUNT_FIELDS:
        field = LEVEL_FIELDS.get(kind) or COUNT_FIELDS[kind]
        key = str(dimension["resource_id"]) if kind in LEVEL_FIELDS else _count_key(dimension)
        if value is None:
            model.get(field, {}).pop(key, None)
        else:
            model.setdefault(field, {})[key] = value
    elif kind in {"resource_min", "resource_max"}:
        resources[dimension["resource_id"]][kind.removeprefix("resource_")] = value
    elif kind == "event_duration":
        events[dimension["event_id"]].update(value)
    elif kind == "event_profile":
        event = events[dimension["event_id"]]
        key = str(dimension["resource_id"])
        if value is None:
            event.get("resource_use", {}).pop(key, None)
        else:
            event.setdefault("resource_use", {})[key] = value
    elif kind == "event_delta":
        event = events[dimension["event_id"]]
        key = str(dimension["resource_id"])
        event["resource_use"][key][dimension["offset"]] = value
    else:
        key = str(dimension["event_id"])
        if kind == "forbidden_intervals":
            model.setdefault("event_time_restrictions", {})[key] = {"forbidden_run_intervals": value}
        elif kind == "event_dependencies":
            model.setdefault("event_order_precedences", {})[key] = {"precedences": value}
        else:
            model.setdefault("event_start_locks", {})[key] = value


def _clip_windows(model, original_horizon, events):
    """Clip generated windows without repairing invalid authored intervals."""
    horizon = model["simulation_duration"]
    unsupported = None
    for key, restriction in model.get("event_time_restrictions", {}).items():
        clipped = []
        for a, b in restriction["forbidden_run_intervals"]:
            if a < 0 or b <= a or b > original_horizon:
                # Native validation must still reject malformed authored data,
                # even when that interval lies entirely outside the new horizon.
                clipped.append([a, b])
                continue
            if events.get(int(key), {}).get("duration") == 0 and a <= horizon < b:
                # A point event may start at T, but a valid window ends at most
                # at T. Clipping would therefore silently permit a banned tick.
                unsupported = unsupported or (
                    f"Cannot shorten the horizon from {original_horizon} to {horizon}: "
                    f"instantaneous event {key} is forbidden at the new final tick {horizon} "
                    f"by [{a}, {b}), and current ORCAS windows cannot preserve that restriction "
                    "without extending beyond the new horizon.")
            end = min(horizon, b)
            if a < end:
                clipped.append([a, end])
        restriction["forbidden_run_intervals"] = clipped
    return unsupported


def generate_cases(base, prepared, max_cases=200):
    """Generate baseline, single sweeps and declared pair sweeps; never triples."""
    maximum = _integer(max_cases, "max_cases", 1, SAFE_INTEGER)
    model = normalize_model(base)
    dimensions = prepared["dimensions"]
    names = {dimension["name"]: dimension for dimension in dimensions}
    values = {dimension["name"]: [value for value in dimension["values"] if value != dimension["baseline_value"]]
              for dimension in dimensions}
    total = 1 + sum(map(len, values.values()))
    for left, right in prepared["interactions"]:
        total += len(values[left]) * len(values[right])
    if total > maximum:
        _fail("study", f"would generate {total} cases, exceeding max_cases={maximum}")
    changes = [{}]
    for dimension in dimensions:
        changes.extend({dimension["name"]: value} for value in values[dimension["name"]])
    for left, right in prepared["interactions"]:
        changes.extend({left: a, right: b} for a in values[left] for b in values[right])
    cases = []
    for index, change in enumerate(changes):
        candidate = deepcopy(model)
        resources = _index(candidate, "resource_dictionary", "resources")
        events = _index(candidate, "event_dictionary", "events")
        for name, value in change.items():
            _apply(candidate, names[name], value, resources, events)
        # Shortened horizons clip absolute forbidden windows after every requested
        # write. Locks and terminal constraints retain their exact original meaning.
        horizon = candidate["simulation_duration"]
        unsupported = None
        if horizon < model["simulation_duration"]:
            unsupported = _clip_windows(candidate, model["simulation_duration"], events)
        case = {"id": "baseline" if index == 0 else f"case-{index:03d}",
                "changes": deepcopy(change), "model": candidate}
        if unsupported is not None:
            case["unsupported_reason"] = unsupported
        cases.append(case)
    return cases
