"""Exact search-region accounting for cooperative integer optimization.

The ledger owns proof coverage, not solver processes. An unfinished or lost task
always remains part of that coverage. Bounds refer to maximization objectives.
"""

import copy
import math
import random
import threading
from dataclasses import dataclass, field


from trial_modes import SCREEN_MODES as TRIAL_MODES
TRIAL_STRATEGIES = frozenset(TRIAL_MODES)
REGIONAL_STRATEGIES = frozenset({"split", "split_trail", "split_all", "probe", "all"})
CONTINUOUS_STRATEGIES = frozenset({"shared", "solutions", "bounds", "portfolio", "cutoff",
                                   "domains", "clauses", "all_info"})
LIVE_STRATEGIES = CONTINUOUS_STRATEGIES | REGIONAL_STRATEGIES


def enable_channels(task, strategy):
    if strategy == "cutoff":
        task["strategy"] = "cutoff"
    if strategy in {"domains", "all_info", "split_all", "all", "split_trail"}:
        task["share_variable_bounds"] = True
    if strategy in {"clauses", "all_info", "split_all", "all"}:
        task["share_clauses"] = True
    # Keep the established native requests stable for older regular modes.
    if strategy in TRIAL_STRATEGIES - {"portfolio"}:
        task["accept_candidate"] = strategy in {"cutoff", "solutions", "all_info", "split_all", "all"}
        task["accept_upper_bound"] = strategy in {"bounds", "all_info", "split_all", "all"}
    return task


class FactRelay:
    """Latest bounded native fact snapshot per donor and revision per recipient.
    Batches are retransmitted on lease replacement. A receiver checks each
    deduction against its own model before using it.
    """

    def __init__(self):
        self._by_source = {}
        self._seen = {}

    def record(self, worker, facts):
        if not facts or not (facts.get("bounds") or facts.get("clauses") or facts.get("suggestions")):
            return
        previous = self._by_source.get(worker)
        if previous is None or previous[1] != facts:
            self._by_source[worker] = (1 if previous is None else previous[0] + 1, copy.deepcopy(facts))

    def next(self, task_id, worker, donors=None):
        for source, (version, facts) in self._by_source.items():
            if source == worker or (donors is not None and source not in donors):
                continue
            key = (task_id, source)
            if self._seen.get(key, 0) < version:
                self._seen[key] = version
                return copy.deepcopy(facts)
        return None

    def forget(self, task_id):
        self._seen = {key: value for key, value in self._seen.items() if key[0] != task_id}


def candidate_fields(result):
    if not result:
        return {}
    fields = {}
    if "presolved_id" in result and "presolved_values" in result:
        fields["presolved_id"] = result["presolved_id"]
        fields["presolved_values"] = result["presolved_values"]
    return fields


def better_representation(candidate, incumbent):
    """A score can arrive before its usable original/presolved assignment."""
    if not incumbent or candidate.get("objective") != incumbent.get("objective"):
        return False
    if candidate.get("values") is None:
        return False
    if incumbent.get("values") is None:
        return True
    return (candidate.get("values") == incumbent.get("values") and
            candidate.get("presolved_id") is not None and incumbent.get("presolved_id") is None)


def needs_candidate(incumbent, objective, presolved_id):
    if not incumbent or incumbent.get("values") is None:
        return False
    return (objective is None or incumbent["objective"] > objective or
            (incumbent["objective"] == objective and incumbent.get("presolved_id") is not None and
             incumbent.get("presolved_id") != presolved_id))


def _integer(value, name):
    if type(value) is not int or not -(2**63) <= value < 2**63:
        raise ValueError(f"{name} must be a signed 64-bit integer")
    return value


def _bound(value):
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("upper bound must be finite or null")
    return value


@dataclass
class _Region:
    number: int
    bounds: dict = field(default_factory=dict)
    upper_bound: object = None
    depth: int = 0
    state: str = "pending"
    task_id: object = None
    attempts: int = 0
    kind: str = "partition"


class Ledger:
    """Partition coverage and a shared, natively validated incumbent.

    Native responses are trusted to have validated original model constraints.
    This class additionally checks task membership, integer domains, cutoffs and
    bound consistency. Its public methods are safe from concurrent callers.
    """

    def __init__(self, plan, max_depth=12, initial_partitions=4, strategy="partition"):
        if not isinstance(plan, dict) or plan.get("version") != 1 or plan.get("maximize") is not True:
            raise ValueError("cooperative search requires a version 1 maximization plan")
        if type(max_depth) is not int or max_depth < 0:
            raise ValueError("max_depth must be nonnegative")
        if type(initial_partitions) is not int or initial_partitions < 1:
            raise ValueError("initial_partitions must be positive")
        if strategy not in ("partition", "neighborhood"):
            raise ValueError("unknown cooperative search strategy")
        self.strategy = strategy
        self._lock = threading.RLock()
        self._domains = {}
        for item in plan.get("variables", []):
            if not isinstance(item, list) or len(item) != 3:
                raise ValueError("invalid variable domain")
            index, lower, upper = (_integer(value, "variable domain") for value in item)
            if index < 0 or index in self._domains or lower > upper:
                raise ValueError("invalid or duplicate variable domain")
            self._domains[index] = (lower, upper)
        if set(self._domains) != set(range(len(self._domains))):
            raise ValueError("variable indices must form a contiguous assignment")
        self._split_variables = list(plan.get("split_variables", []))
        if any(type(index) is not int or index not in self._domains for index in self._split_variables):
            raise ValueError("unknown split variable")
        if len(set(self._split_variables)) != len(self._split_variables):
            raise ValueError("duplicate split variable")
        self._max_depth = max_depth
        self._regions = {0: _Region(0, upper_bound=_bound(plan.get("upper_bound")))}
        self._next_region = 1
        self._next_task = 1
        self._leases = {}
        self._incumbent = None
        self._seed_start_values = {}
        for item in plan.get("incumbent_start_values", []):
            if not isinstance(item, list) or len(item) != 2:
                raise ValueError("invalid incumbent start value")
            index, value = item
            _integer(index, "incumbent start index")
            _integer(value, "incumbent start value")
            if index not in self._domains or index in self._seed_start_values:
                raise ValueError("invalid or duplicate incumbent start index")
            lower, upper = self._domains[index]
            if not lower <= value <= upper:
                raise ValueError("incumbent start value is outside its domain")
            self._seed_start_values[index] = value
        seed = plan.get("incumbent")
        if seed is not None:
            _, objective, _ = self._validate_response("seed", seed, {"cutoff": None}, self._regions[0])
            if objective is None:
                raise ValueError("initial incumbent must be a feasible native result")
            self._incumbent = copy.deepcopy(seed)
            self._prune()
        while strategy == "partition" and self._pending_count() < initial_partitions:
            candidates = sorted(self._pending(), key=lambda region: (region.depth, region.number))
            if not any(self._split(region) for region in candidates):
                break

    def _pending(self):
        return [region for region in self._regions.values() if region.state == "pending"]

    def _pending_count(self):
        return len(self._pending())

    def _split(self, region):
        if region.depth >= self._max_depth:
            return False
        for index in self._split_variables:
            lower, upper = region.bounds.get(index, self._domains[index])
            if lower >= upper:
                continue
            middle = lower + (upper - lower) // 2
            region.state = "split"
            for bounds in ((lower, middle), (middle + 1, upper)):
                changes = dict(region.bounds)
                changes[index] = bounds
                number = self._next_region
                self._next_region += 1
                self._regions[number] = _Region(number, changes, region.upper_bound, region.depth + 1)
            return True
        return False

    def _prune(self):
        if self._incumbent is None:
            return
        objective = self._incumbent["objective"]
        for region in self._regions.values():
            if region.state in ("pending", "active") and region.upper_bound is not None and region.upper_bound <= objective:
                region.state = "closed"

    def _neighborhood(self):
        """A restricted improvement task, deliberately outside proof coverage."""
        if self.strategy != "neighborhood" or self._incumbent is None or self.finished:
            return None
        values = self._incumbent.get("values")
        if values is None and self._incumbent.get("task_id") == "seed" and self._seed_start_values:
            values = self._seed_start_values
        if values is None:
            return None
        choices = [index for index in self._split_variables if self._domains[index][0] < self._domains[index][1]]
        if isinstance(values, dict):
            choices = [index for index in choices if index in values]
        if len(choices) < 2:
            return None
        generator = random.Random(self._next_task)
        fraction = generator.uniform(0.5, 0.75)
        count = max(1, min(len(choices) - 1, int(len(choices) * fraction)))
        fixed = generator.sample(choices, count)
        bounds = {index: (values[index], values[index]) for index in fixed}
        return _Region(-self._next_task, bounds, kind="neighborhood")

    def claim(self, worker, settings=None):
        """Lease an unexplored region; cutoff is incumbent L, not L + 1."""
        if not isinstance(worker, str) or not worker:
            raise ValueError("worker name is required")
        with self._lock:
            self._prune()
            candidates = self._pending()
            if not candidates:
                region = self._neighborhood()
                if region is None:
                    return None
            else:
                region = min(candidates, key=lambda item: (item.attempts, item.depth, item.number))
            task_id = f"task-{self._next_task}"
            self._next_task += 1
            task_settings = copy.deepcopy(settings or {})
            seconds = task_settings.get("time_limit")
            if type(seconds) in (int, float) and math.isfinite(seconds) and seconds > 0 and region.attempts:
                task_settings["time_limit"] = min(max(seconds, 600), seconds * 2**min(region.attempts, 20))
            task = {
                "version": 1,
                "task_id": task_id,
                "bounds": [[index, lower, upper] for index, (lower, upper) in sorted(region.bounds.items())],
                "cutoff": self.objective,
                "settings": task_settings
            }
            # A global candidate can violate this region. It is only guidance;
            # the native solver validates any resulting local solution.
            if self._incumbent is not None and self._incumbent.get("values") is not None:
                values = self._incumbent["values"]
                if all(lower <= values[index] <= upper for index, (lower, upper) in region.bounds.items()):
                    task["hint_values"] = copy.deepcopy(values)
            region.state = "active"
            region.task_id = task_id
            region.attempts += 1
            self._leases[task_id] = (region, worker, copy.deepcopy(task))
            return task

    def _validate_response(self, task_id, result, task, region):
        if not isinstance(result, dict) or result.get("version") != 1 or result.get("task_id") != task_id:
            raise ValueError("native result does not match its task")
        status = result.get("status")
        if status not in ("optimal", "feasible", "infeasible", "unknown"):
            raise ValueError(result.get("message") or "native cooperative task failed")
        objective = result.get("objective")
        bound = _bound(result.get("upper_bound"))
        if status in ("optimal", "feasible"):
            _integer(objective, "candidate objective")
        elif objective is not None:
            raise ValueError("a task without a feasible status cannot supply a candidate")
        if objective is not None:
            if task["cutoff"] is not None and objective <= task["cutoff"]:
                raise ValueError("candidate does not improve the task cutoff")
            if bound is not None and bound < objective:
                raise ValueError("candidate exceeds its reported upper bound")
            if region.upper_bound is not None and objective > region.upper_bound:
                raise ValueError("candidate contradicts an established region bound")
            if self.upper_bound is not None and objective > self.upper_bound:
                raise ValueError("candidate contradicts the established global bound")
            values = result.get("values")
            if values is not None:
                if not isinstance(values, list) or len(values) != len(self._domains):
                    raise ValueError("candidate assignment has the wrong size")
                for index, (lower, upper) in self._domains.items():
                    if index >= len(values):
                        raise ValueError("candidate assignment index is missing")
                    value = _integer(values[index], "candidate value")
                    lower, upper = region.bounds.get(index, (lower, upper))
                    if not lower <= value <= upper:
                        raise ValueError("candidate violates its search region")
        return status, objective, bound

    def complete(self, task_id, result):
        """Accept one current lease response, leaving invalid responses leased."""
        with self._lock:
            lease = self._leases.get(task_id)
            if lease is None:
                return False
            region, _, task = lease
            status, objective, bound = self._validate_response(task_id, result, task, region)
            if objective is not None and (self._incumbent is None or objective > self._incumbent["objective"]):
                self._incumbent = copy.deepcopy(result)
            del self._leases[task_id]
            region.task_id = None
            if region.kind == "neighborhood":
                # A local optimum or infeasible neighborhood says nothing
                # about unexplored assignments outside that neighborhood.
                self._prune()
                return True
            if task["cutoff"] is not None and bound is not None:
                # Search excluded scores <= cutoff. Its bound alone need not
                # cover those excluded assignments in the original region.
                bound = max(task["cutoff"], bound)
            if bound is not None:
                region.upper_bound = bound if region.upper_bound is None else min(region.upper_bound, bound)
            if status in ("optimal", "infeasible"):
                region.state = "closed"
            elif region.state != "closed":
                region.state = "pending"
            self._prune()
            if region.state == "pending" and self.strategy == "partition":
                self._split(region)
            return True

    def release(self, task_id):
        """Invalidate a lease and preserve its entire unfinished search region."""
        with self._lock:
            lease = self._leases.pop(task_id, None)
            if lease is None:
                return False
            region = lease[0]
            region.task_id = None
            if region.state == "active":
                region.state = "pending"
            return True

    @property
    def incumbent(self):
        with self._lock:
            return copy.deepcopy(self._incumbent)

    @property
    def objective(self):
        with self._lock:
            return self._incumbent["objective"] if self._incumbent is not None else None

    @property
    def upper_bound(self):
        with self._lock:
            regions = [region for region in self._regions.values() if region.state in ("pending", "active")]
            if any(region.upper_bound is None for region in regions):
                return None
            bounds = [region.upper_bound for region in regions]
            if self._incumbent is not None:
                bounds.append(self._incumbent["objective"])
            return max(bounds) if bounds else None

    @property
    def finished(self):
        with self._lock:
            return not any(region.state in ("pending", "active") for region in self._regions.values())

    @property
    def outcome(self):
        with self._lock:
            if not self.finished:
                return "running"
            return "optimal" if self._incumbent is not None else "infeasible"

    def snapshot(self):
        with self._lock:
            best, upper = self.objective, self.upper_bound
            return {
                "best": best,
                "upper_bound": upper,
                "gap": None if best is None or upper is None else upper - best,
                "pending": self._pending_count(),
                "running": sum(region.state == "active" for region in self._regions.values()),
                "helpers": sum(lease[0].kind == "neighborhood" for lease in self._leases.values()),
                "completed": sum(region.state == "closed" for region in self._regions.values()),
                "strategy": self.strategy,
                "outcome": self.outcome
            }


class FullModelLedger:
    """Merge proofs from uninterrupted searches of the same complete model.

    Every participant covers the full feasible set. Consequently the tightest
    upper bound is the minimum, unlike the maximum needed for partition unions.
    All strategies use the same accounting. Exchange can carry schedules only,
    proof bounds only, both, or neither without changing the search problems.
    """

    def __init__(self, plan, workers, strategy="shared"):
        if strategy not in CONTINUOUS_STRATEGIES:
            raise ValueError("full-model search requires shared, solutions, bounds, or portfolio strategy")
        if not workers or len(set(workers)) != len(workers):
            raise ValueError("full-model search requires distinct workers")
        self.strategy = strategy
        self._validator = Ledger(plan, initial_partitions=1, strategy="neighborhood")
        self._lock = threading.RLock()
        self._workers = tuple(workers)
        self._leases = {}
        self._worker_tasks = {}
        self._completed = set()
        self._next_task = 1
        self._incumbent = self._validator.incumbent
        self._upper_bound = _bound(plan.get("upper_bound"))
        self._infeasible = False
        self._revision = 1
        self._incumbent_updates = 0
        self._bound_updates = 0
        self._facts = FactRelay()

    def claim(self, worker, settings=None):
        with self._lock:
            if worker not in self._workers:
                raise ValueError("worker is not a selected participant")
            if self.finished or worker in self._worker_tasks or worker in self._completed:
                return None
            task_id = f"task-{self._next_task}"
            self._next_task += 1
            task_settings = copy.deepcopy(settings or {})
            # The supervisor applies the whole-job active budget. There is no
            # independent quantum and no restart on an ordinary elapsed timer.
            task_settings["time_limit"] = 0
            task = {"version": 1, "task_id": task_id, "bounds": [],
                    "cutoff": None, "settings": task_settings,
                    "strategy": "portfolio" if self.strategy == "portfolio" else "shared"}
            enable_channels(task, self.strategy)
            self._leases[task_id] = (worker, copy.deepcopy(task))
            self._worker_tasks[worker] = task_id
            return task

    def update(self, task_id, result):
        """Accept a checked live discovery without ending its native search."""
        with self._lock:
            lease = self._leases.get(task_id)
            if lease is None:
                return False
            worker, task = lease
            region = self._validator._regions[0]
            status, objective, bound = self._validator._validate_response(task_id, result, task, region)
            if self._infeasible and objective is not None:
                raise ValueError("feasible schedule contradicts established full-model infeasibility")
            candidate_best = self.objective if objective is None else max(
                objective, self.objective if self.objective is not None else objective)
            candidate_bound = self._upper_bound
            if bound is not None:
                candidate_bound = bound if candidate_bound is None else min(candidate_bound, bound)
            if status == "optimal":
                candidate_bound = objective if candidate_bound is None else min(candidate_bound, objective)
            if (candidate_best is not None and candidate_bound is not None
                    and candidate_best > candidate_bound):
                raise ValueError("full-model discovery contradicts the established global objective or bound")
            if status == "infeasible" and candidate_best is not None:
                raise ValueError("full-model infeasibility contradicts a validated feasible schedule")
            if task.get("share_variable_bounds") or task.get("share_clauses"):
                self._facts.record(worker, result.get("facts"))
            changed = False
            improved = objective is not None and (self.objective is None or objective > self.objective)
            if improved or better_representation(result, self._incumbent):
                self._incumbent = copy.deepcopy(result)
                self._incumbent_updates += int(improved)
                changed = True
            if candidate_bound is not None and (self._upper_bound is None or candidate_bound < self._upper_bound):
                self._upper_bound = candidate_bound
                self._bound_updates += 1
                changed = True
            if status == "infeasible":
                self._infeasible = True
                changed = True
            if changed:
                self._revision += 1
            return True

    def complete(self, task_id, result):
        with self._lock:
            if not self.update(task_id, result):
                return False
            self._facts.forget(task_id)
            worker, _ = self._leases.pop(task_id)
            self._worker_tasks.pop(worker, None)
            self._completed.add(worker)
            return True

    def release(self, task_id):
        with self._lock:
            lease = self._leases.pop(task_id, None)
            if lease is None:
                return False
            self._facts.forget(task_id)
            self._worker_tasks.pop(lease[0], None)
            # Already established full-model bounds remain valid after a lost
            # process. A replacement resumes searching from those discoveries.
            return True

    def exchange(self, objective=None, upper_bound=None, task_id=None, presolved_id=None):
        """Return only the discoveries enabled by this controlled strategy.

        Keep this filtering at the supervisor boundary: a bound-only run must
        never receive another search's assignment or incumbent cutoff, even
        when a worker joins late or replaces a lost process. Native tasks keep
        the same full model and seeds in every mode.
        """
        with self._lock:
            if self.strategy == "portfolio":
                return None
            incumbent = self._incumbent
            new_candidate = (self.strategy in {"shared", "solutions", "cutoff", "all_info"}
                             and needs_candidate(incumbent, objective, presolved_id)
                             and (self.strategy != "cutoff" or objective is None or incumbent["objective"] > objective))
            new_bound = (self.strategy in {"shared", "bounds", "all_info"} and self._upper_bound is not None
                         and (upper_bound is None or self._upper_bound < upper_bound))
            facts = None
            if task_id in self._leases:
                worker, _ = self._leases[task_id]
                facts = self._facts.next(task_id, worker)
            if not new_candidate and not new_bound and facts is None:
                return None
            if facts is not None:
                self._revision += 1
            delta = {"version": 1, "revision": self._revision,
                    "objective": incumbent["objective"] if new_candidate else None,
                    "values": copy.deepcopy(incumbent["values"]) if new_candidate else None,
                    "upper_bound": self._upper_bound if new_bound else None}
            if new_candidate and self.strategy != "cutoff":
                delta.update(candidate_fields(incumbent))
            if facts is not None:
                delta["facts"] = facts
            return delta

    @property
    def incumbent(self):
        with self._lock:
            return copy.deepcopy(self._incumbent)

    @property
    def objective(self):
        with self._lock:
            return None if self._incumbent is None else self._incumbent["objective"]

    @property
    def upper_bound(self):
        with self._lock:
            return self._upper_bound

    @property
    def finished(self):
        with self._lock:
            return self._infeasible or (self.objective is not None and self._upper_bound is not None
                                        and self.objective >= self._upper_bound)

    @property
    def outcome(self):
        with self._lock:
            return "infeasible" if self._infeasible else ("optimal" if self.finished else "running")

    def snapshot(self):
        with self._lock:
            best, upper = self.objective, self.upper_bound
            return {"best": best, "upper_bound": upper,
                    "gap": None if best is None or upper is None else upper - best,
                    "pending": 0 if self.finished else len(self._workers) - len(self._leases) - len(self._completed),
                    "running": len(self._leases), "helpers": 0,
                    "completed": len(self._completed), "strategy": self.strategy,
                    "outcome": self.outcome,
                    "sharing": {"incumbent_updates": self._incumbent_updates,
                                "bound_updates": self._bound_updates}}
