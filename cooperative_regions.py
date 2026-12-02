"""Lease exact disjoint regions, transfer descendant-safe evidence, and probe objective levels."""

import copy
import math
import re
import time
from collections import Counter

from cooperative_search import (FactRelay, Ledger, REGIONAL_STRATEGIES, _Region,
                                better_representation, candidate_fields, enable_channels, needs_candidate)


class RegionTrialLedger(Ledger):
    """The leaf union covers every assignment; an objective probe is extra evidence.

    Busy searches run until proof, loss, or a request from an idle peer. A donor
    stops cooperatively before its remaining region becomes two exhaustive
    complementary children. No live CP-SAT process is cloned or migrated.
    """

    def __init__(self, plan, workers, strategy, max_depth=20):
        if strategy not in REGIONAL_STRATEGIES or not workers or len(workers) != len(set(workers)):
            raise ValueError("Invalid region trial or participants")
        super().__init__(plan, max_depth=max_depth, initial_partitions=1)
        self.strategy = strategy
        self._workers = tuple(workers)
        self._parents = {}
        self._trail = strategy in {"split_trail", "split_all", "all"}
        self._info = strategy in {"split_all", "all"}
        self._probing = strategy in {"probe", "all"}
        self._waiting = {}
        self._handoffs = {}
        self._intent = {}
        self._targets = set()
        self._relay = FactRelay()
        self._learned = {}
        self._fact_floor = {}
        self._cutoff_yields = Counter()
        self._inherited = {}
        self._donated_by = {}
        self._stolen = set()
        self._revision = 0
        self._metrics = Counter()
        if strategy != "probe":
            while self._pending_count() < len(workers):
                leaves = sorted(self._pending(), key=lambda r: (r.depth, r.number))
                if not any(self._split(r) for r in leaves):
                    break

    def _split(self, region):
        start = self._next_region
        if not super()._split(region):
            return False
        for number in range(start, self._next_region):
            self._parents[number] = region.number
        return True

    def _target(self):
        if not self._probing or self.objective is None or self.upper_bound is None:
            return None
        if any(r.kind == "probe" for r, _, _ in self._leases.values()):
            return None
        lower, upper = self.objective, math.floor(self.upper_bound)
        # Try the strongest attainable objective first, then progressively
        # bisect if a previous probe exhausted its private search budget.
        while upper > lower:
            if upper not in self._targets:
                return upper
            upper = lower + (upper - lower) // 2
        return None

    def _helper(self, worker, settings, cutoff=None):
        number = self._next_task
        self._next_task += 1
        kind = "probe" if cutoff is not None else "scout"
        node = _Region(-number, kind=kind, state="active", task_id=f"task-{number}")
        task = {"version": 1, "task_id": node.task_id, "bounds": [],
                "strategy": "region", "cutoff": cutoff, "settings": dict(settings or {})}
        enable_channels(task, self.strategy)
        task["settings"]["time_limit"] = 45 if kind == "probe" else 0
        self._leases[node.task_id] = (node, worker, copy.deepcopy(task))
        self._metrics[kind + "s_started"] += 1
        if cutoff is not None:
            self._targets.add(cutoff + 1)
        return task

    def claim(self, worker, settings=None):
        with self._lock:
            if worker not in self._workers:
                raise ValueError("Unknown region participant")
            if self.finished or any(name == worker for _, name, _ in self._leases.values()):
                return None
            self._waiting.pop(worker, None)
            # At least one host must maintain ordinary proof coverage. A host
            # joining late can take over an unfinished coverage lease.
            covering = any(r.kind == "partition" for r, _, _ in self._leases.values())
            intent = self._intent.pop(worker, None)
            target = self._target() if covering else None
            if target is not None and (intent == "probe" or self.strategy == "probe"):
                return self._helper(worker, settings, cutoff=target - 1)
            task = super().claim(worker, settings)
            if task is None:
                if self.strategy == "probe" and covering:
                    return self._helper(worker, settings)
                self._waiting[worker] = time.monotonic()
                return None
            task["strategy"] = "region"
            task["cutoff"] = self.objective if self._info else None
            if task["cutoff"] is not None:
                self._metrics["external_region_cutoffs"] += 1
            task.pop("hint_values", None)
            task["settings"]["time_limit"] = 0
            enable_channels(task, self.strategy)
            if self._trail:
                task["export_trail"] = True
            region, _, _ = self._leases[task["task_id"]]
            self._leases[task["task_id"]] = (region, worker, copy.deepcopy(task))
            self._metrics["region_leases"] += 1
            if region.number in self._donated_by and self._donated_by[region.number] != worker and region.number not in self._stolen:
                self._stolen.add(region.number)
                self._metrics["work_steals"] += 1
            for source, inherited, donor in self._inherited.get(region.number, []):
                self._metrics[source + "_bounds_applied"] += inherited
                if donor != worker:
                    self._metrics[source + "_bounds_cross_worker"] += inherited
            return task

    def wants_handoff(self, task_id, active_seconds):
        with self._lock:
            if task_id in self._handoffs:
                return True
            lease = self._leases.get(task_id)
            if lease is None or active_seconds < 3 or self.finished:
                return False
            region, worker, _ = lease
            if region.kind == "probe":
                return False
            if region.kind == "partition" and region.state == "closed":
                self._handoffs[task_id] = "bound_closed"
                return True
            if region.kind == "scout" or (self.strategy == "all" and worker != self._workers[0]):
                target = self._target()
                other_coverage = any(r.kind == "partition" and name != worker
                                     for r, name, _ in self._leases.values())
                if target is not None and other_coverage and (region.kind == "scout" or active_seconds >= 15):
                    self._handoffs[task_id] = "probe"
                    return True
            recent_waiter = any(time.monotonic() - t < 2 for t in self._waiting.values())
            if (recent_waiter and self.strategy != "probe" and region.kind == "partition"
                    and not self._pending() and not self._handoffs
                    and region.depth < self._max_depth and any(
                        region.bounds.get(i, self._domains[i])[0] < region.bounds.get(i, self._domains[i])[1]
                        for i in self._split_variables)):
                self._handoffs[task_id] = "divide"
                return True
            # A sibling's schedule usually violates this branch. Install only
            # its certified objective threshold. Changing the model requires
            # a restart; cap the rate and avoid replacing a productive search
            # on every incremental global improvement.
            floor = lease[2]["cutoff"]
            values = (self._incumbent or {}).get("values")
            if (self._info and region.kind == "partition" and active_seconds >= 20
                    and self._cutoff_yields[region.number] < 2 and values is not None
                    and any(not lo <= values[i] <= hi for i, (lo, hi) in region.bounds.items())
                    and (floor is None or (self.objective > floor and region.upper_bound is not None
                         and 4 * (self.objective - floor) >= region.upper_bound - floor))):
                self._handoffs[task_id] = "raise_cutoff"
                self._cutoff_yields[region.number] += 1
                self._metrics["region_cutoff_restarts"] += 1
                return True
            return False

    def _tighten_global(self, bound):
        if self.objective is not None and bound < self.objective:
            raise ValueError("Global proof contradicts validated incumbent")
        for region in self._regions.values():
            if region.state in {"active", "pending"}:
                region.upper_bound = bound if region.upper_bound is None else min(region.upper_bound, bound)
        self._prune()

    def update(self, task_id, result):
        with self._lock:
            lease = self._leases.get(task_id)
            if lease is None:
                return False
            region, _, task = lease
            status, objective, bound = self._validate_response(task_id, result, task, region)
            improved = objective is not None and (self.objective is None or objective > self.objective)
            if improved or better_representation(result, self._incumbent):
                self._incumbent = copy.deepcopy(result)
                self._metrics["incumbent_updates"] += int(improved)
            facts = result.get("facts")
            if (facts and self._trail and region.kind != "probe"
                    and re.fullmatch(r"original-v1-[0-9a-f]{16}", facts.get("identity", ""))):
                self._learned[region.number] = copy.deepcopy(facts)
                self._fact_floor[region.number] = task["cutoff"]
                self._relay.record(region.number, facts)
            ceiling = self.upper_bound
            if status == "optimal":
                bound = objective
            if region.kind == "probe":
                # Every original assignment either satisfies the probe, or has
                # objective <= its cutoff. A refutation rules out only the former.
                if status == "infeasible":
                    bound = task["cutoff"]
                if bound is not None:
                    self._tighten_global(max(task["cutoff"], bound))
            elif region.kind == "scout":
                if status == "infeasible":
                    if self.objective is not None:
                        raise ValueError("Scout infeasibility contradicts incumbent")
                    for leaf in self._regions.values():
                        if leaf.state in {"active", "pending"}:
                            leaf.state = "closed"
                elif bound is not None:
                    self._tighten_global(bound)
            elif bound is not None:
                if task["cutoff"] is not None:
                    bound = max(task["cutoff"], bound)
                region.upper_bound = bound if region.upper_bound is None else min(bound, region.upper_bound)
            self._prune()
            if self.upper_bound is not None and (ceiling is None or self.upper_bound < ceiling):
                self._metrics["bound_updates"] += 1
            return True

    def _apply_trail(self, region, rows):
        changes = {}
        for index, lo, hi in rows:
            if any(type(n) is not int for n in (index, lo, hi)) or index not in self._domains:
                raise ValueError("Invalid donor trail coordinate")
            initial = region.bounds.get(index, self._domains[index])
            old = changes.get(index, initial)
            merged = max(lo, old[0]), min(hi, old[1])
            if merged[0] > merged[1]:
                # A contradictory branch can be proved by its next ordinary
                # search. Never discard coverage on a telemetry discrepancy.
                return 0
            if merged != old:
                changes[index] = merged
        region.bounds.update(changes)
        return len(changes)

    def complete(self, task_id, result):
        with self._lock:
            if not self.update(task_id, result):
                return False
            region, worker, task = self._leases.pop(task_id)
            self._relay.forget(task_id)
            reason = self._handoffs.pop(task_id, None)
            status = result["status"]
            if region.kind == "probe":
                self._metrics["probes_" + {"optimal":"solved", "infeasible":"refuted",
                                           "feasible":"feasible", "unknown":"inconclusive"}[status]] += 1
            if reason == "probe":
                self._intent[worker] = "probe"
            if region.kind != "partition":
                return True
            region.task_id = None
            if status in ("optimal", "infeasible"):
                region.state = "closed"
            elif region.state != "closed":
                region.state = "pending"
                if reason == "divide":
                    transfers = []
                    if self._trail:
                        native = self._learned.get(region.number, {})
                        # Both source forms prove implications in the original
                        # coordinate system of this exact ancestor. Never apply
                        # them to a sibling, or to an objective-probe parent.
                        for source, rows in (("native_trail", native.get("bounds", [])),
                                             ("linear_trail", result.get("trail_bounds", []))):
                            n = self._apply_trail(region, rows)
                            if n:
                                transfers.append((source, n, worker))
                    start = self._next_region
                    if self._split(region):
                        self._metrics["donation_splits"] += 1
                        for number in range(start, self._next_region):
                            self._donated_by[number] = worker
                            self._inherited[number] = transfers
            self._prune()
            return True

    def release(self, task_id):
        with self._lock:
            lease = self._leases.get(task_id)
            if lease and lease[0].kind == "probe":
                self._targets.discard(lease[2]["cutoff"] + 1)
            self._handoffs.pop(task_id, None)
            self._relay.forget(task_id)
            released = super().release(task_id)
            if released:
                self._metrics["released_leases"] += 1
            return released

    def exchange(self, objective=None, upper_bound=None, task_id=None, presolved_id=None):
        with self._lock:
            lease = self._leases.get(task_id)
            if lease is None:
                return None
            region, _, task = lease
            incumbent = self._incumbent or {}
            values = incumbent.get("values")
            candidate = (self._info and needs_candidate(incumbent, objective, presolved_id) and
                         (task["cutoff"] is None or incumbent["objective"] > task["cutoff"]) and
                         all(lo <= values[i] <= hi for i, (lo, hi) in region.bounds.items()))
            # The best bound from one region is meaningless for its sibling.
            # The maximum of all still-open leaf bounds is safe for every leaf.
            ceiling = self.upper_bound
            send_upper = self._info and ceiling is not None and (upper_bound is None or ceiling < upper_bound)
            ancestors = set()
            ancestor = region.number
            while ancestor in self._parents:
                ancestor = self._parents[ancestor]
                ancestors.add(ancestor)
            if self._info:
                # Unrestricted scout deductions and root-region deductions are global.
                ancestors.update(n for n in self._learned if n < 0 or n == 0)
            ancestors = {n for n in ancestors if self._fact_floor.get(n) is None or
                         (task["cutoff"] is not None and self._fact_floor[n] <= task["cutoff"])}
            facts = self._relay.next(task_id, region.number, ancestors) if self._trail else None
            if self._info and facts is None:
                # These are untrusted hypotheses at the sibling. The native
                # recipient must independently prove each implication before
                # passing it to CP-SAT. Sibling data never enter claim.bounds.
                unrelated = set(self._learned) - ancestors
                facts = self._relay.next(task_id, region.number, unrelated)
                if facts:
                    self._metrics["sibling_recertification_batches"] += 1
            if not candidate and not send_upper and not facts:
                return None
            self._revision += 1
            delta = {"version": 1, "revision": self._revision,
                     "objective": incumbent["objective"] if candidate else None,
                     "values": copy.deepcopy(values) if candidate else None,
                     "upper_bound": ceiling if send_upper else None}
            if candidate:
                delta.update(candidate_fields(incumbent))
            if facts:
                delta["facts"] = facts
            return delta

    def snapshot(self):
        with self._lock:
            summary = super().snapshot()
            summary["helpers"] = sum(r.kind in {"scout", "probe"} for r, _, _ in self._leases.values())
            summary["sharing"] = dict(self._metrics)
            return summary
