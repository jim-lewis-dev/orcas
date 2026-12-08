"""Coordinate independent full-model CP-SAT searches over the ordinary worker protocol."""

from dataclasses import dataclass, field
from decimal import Decimal
import hashlib
import json
import math
import re
import threading
import time
import uuid

from remote_config import checked_worker
from remote_worker import (
    INT_MAX, PARTICIPANT_LEASE, TERMINAL, _RequestError, _checked_output, parse_problem_json
)


def validate_submission(worker, names, parent, encoded, settings):
    if worker.peer_connection is None or settings["backend"] != "cp_sat":
        raise _RequestError("invalid_request", "Portfolio requires a CP-SAT portfolio worker")
    if names is not None and parent is None:
        if (not isinstance(names, list) or not 2 <= len(names) <= 32
                or any(not isinstance(name, str) for name in names) or len(set(names)) != len(names)):
            raise _RequestError("invalid_request", "Specify 2 to 32 distinct portfolio workers")
        try:
            for name in names:
                checked_worker(name)
        except ValueError as error:
            raise _RequestError("invalid_request", str(error)) from error
        return {"workers": names}
    if names is None and isinstance(parent, dict) and set(parent) == {
            "worker", "instance", "job_id", "number", "model_sha256", "stage"}:
        try:
            checked_worker(parent["worker"])
            if (re.fullmatch(r"[0-9a-f]{32}", parent["instance"])
                    and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", parent["job_id"])
                    and type(parent["number"]) is int and parent["number"] > 0
                    and parent["stage"] in {"search", "uniqueness"}
                    and parent["model_sha256"] == hashlib.sha256(encoded).hexdigest()):
                return {"parent": parent}
        except (TypeError, ValueError):
            pass
    raise _RequestError("invalid_request", "Invalid portfolio parent or model identity")


def exact_json(value):
    # Input coefficients can be decimal. Rewriting a solution must preserve every
    # original number, including decimals that cannot round-trip through a float.
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(k) + ":" + exact_json(v) for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(exact_json(v) for v in value) + "]"
    return json.dumps(value, allow_nan=False, separators=(",", ":"))


def merged_time(intervals):
    total = 0.0
    end = -math.inf
    for start, stop in sorted(intervals):
        total += max(0.0, stop - max(start, end))
        end = max(end, stop)
    return total


@dataclass
class Participant:
    name: str
    seed: int
    stage: str = "search"
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    instance: str | None = None
    state: str = "waiting"
    anchor: float | None = None
    anchor_rtt: float = math.inf
    held: bool = False
    periods: list = field(default_factory=list)
    number: int | None = None
    score: int | None = None
    bound: float | int | None = None
    exact: int | None = None
    captured: int | None = None
    observed_at: float = 0.0
    error: str | None = None
    done: bool = False
    sent: bool = False
    verifying: bool = False
    stale: bool = False


class Portfolio:
    def __init__(self, worker, job, names):
        self.worker = worker
        self.job = job
        self.lock = worker._condition
        self.digest = hashlib.sha256(job.original.encode()).hexdigest()
        self.members = []
        # The first worker uses the requested seed verbatim. Further seeds are
        # distinct for the full supported list, including at the integer limit.
        seed = job.settings.get("seed", 1)
        for index, name in enumerate(names):
            self.members.append(Participant(name, (seed + index) % (INT_MAX + 1)))
        self.best = None
        self.best_host = None
        self.score = None
        self.starts = None
        self.alternative = None
        self.proof = None
        self.proven_score = None
        self.fault = None
        self.shutting_down = False
        self.infeasible = False
        self.verifier = None
        self.analysis = None
        self.analysis_report = None
        self.improved_at = None
        self.uniqueness_start = None
        self.thread = threading.Thread(target=self._run, name="orcas-portfolio", daemon=True)

    def start(self):
        self.thread.start()

    def join(self, timeout):
        self.thread.join(timeout)

    def details(self):
        participants = [{"worker": p.name, "seed": p.seed, "state": p.state, "number": p.number,
                         "best_score": p.score, "best_bound": p.bound, "stale": p.stale,
                         "stage": p.stage, "checking_bound": p.verifying, "message": p.error} for p in self.members]
        fields = {"role": "supervisor", "participants": participants, "supervisor": self.worker.name}
        if self.proof:
            fields["proof"] = self.proof
        if self.score is not None and self.job.state != "cancelled":
            fields["best_score"] = self.score
            if self.improved_at is not None:
                fields["seconds_since_improvement"] = max(0.0, self.job.active_seconds - self.improved_at)
        if self.job.state not in TERMINAL and self.job.primary is None:
            bounds = [p.bound for p in self.members if p.stage == "search" and p.bound is not None
                      and (self.score is None or p.bound >= self.score)]
            if self.proof:
                fields["best_bound"] = self.score
            elif bounds:
                fields["best_bound"] = min(bounds)
        return fields

    def _clock(self):
        now = time.monotonic()
        intervals = [(lo, min(hi if hi is not None else p.observed_at, now))
                     for p in self.members for lo, hi in p.periods]
        self.job.active_seconds = max(self.job.active_seconds, merged_time(intervals))
        job = self.job
        if job.settings["time_limit"] and job.active_seconds >= job.settings["time_limit"] and not job.keep_best_requested:
            job.keep_best_requested = True
            job.stop_reason = "time_limit"
            job.held = False

    def _accept(self, peer, saved):
        # The source is a native final publication or --export-incumbent replay.
        status, score, _, _ = _checked_output(self.job.original, saved)
        doc = parse_problem_json(saved)
        solution = doc["solution"]
        if solution.get("backend") != "cp_sat":
            raise ValueError("Participant returned a different backend")
        if peer.stage == "uniqueness":
            if status != "optimal" or score != self.score or "uniqueness" not in solution:
                raise ValueError("Uniqueness returned a different primary answer")
            if tuple(tuple(sorted(tick)) for tick in solution["event_timeline"]["starts"]) != self.starts:
                raise ValueError("Uniqueness returned a different event schedule")
            self.analysis_report = solution["uniqueness"]
            return
        applied = solution.get("settings", {}).get("random_seed")
        if type(applied) is not int or applied != peer.seed:
            raise ValueError("Schedule carries a different participant seed")
        if self.proven_score is not None and score > self.proven_score:
            raise ValueError("A new schedule exceeds the proved optimal score")
        if self.infeasible:
            raise ValueError("An infeasibility proof contradicts a validated schedule")
        starts = tuple(tuple(sorted(tick)) for tick in solution["event_timeline"]["starts"])
        peer.captured = score if peer.captured is None else max(peer.captured, score)
        if self.score is None or score > self.score:
            self.score, self.best, self.best_host, self.starts = score, saved, peer.name, starts
            self.alternative = None
            self.improved_at = self.job.active_seconds
        elif score == self.score and starts != self.starts:
            self.alternative = solution["event_timeline"]
        if status == "optimal":
            if self.score != score:
                raise ValueError("Native optimality contradicts a better validated schedule")
            self.proven_score = score
            if not self.proof:
                self.proof = {"method": "native", "schedule_worker": self.best_host, "bound_worker": peer.name}
        self._check_proof()

    def _check_proof(self):
        if self.best is None:
            return
        for peer in self.members:
            if peer.exact is None or peer.stage != "search":
                continue
            if peer.exact < self.score:
                raise ValueError("An integer proof bound contradicts a validated schedule")
            if not self.proof and peer.exact == self.score:
                self.proven_score = self.score
                method = "combined" if self.best_host != peer.name else "integer"
                self.proof = {"method": method, "schedule_worker": self.best_host, "bound_worker": peer.name}

    def _document(self, report=None):
        if self.best is None:
            return None
        doc = parse_problem_json(self.best)
        sol = doc["solution"]
        if self.proof:
            sol.update(status="optimal", best_bound=self.score)
        else:
            bounds = [p.exact for p in self.members if p.exact is not None and p.exact >= self.score]
            if bounds:
                prior = sol.get("best_bound")
                sol["best_bound"] = min(bounds) if prior is None else min(prior, *bounds)
        sol["portfolio"] = {"supervisor": self.worker.name, "schedule_worker": self.best_host,
                            "workers": [{"worker": p.name, "seed": p.seed} for p in self.members
                                        if p.stage == "search"]}
        if self.proof:
            sol["portfolio"]["proof"] = self.proof
        if report is not None:
            sol["uniqueness"] = report
        return exact_json(doc)

    def _observe(self, peer, row, parent, now, dispatched):
        if (row.get("job_id") != peer.job_id or row.get("parent") != parent or
                row.get("settings", {}).get("seed") != peer.seed):
            raise ValueError("Portfolio reply belongs to a different model, participant or seed")
        elapsed = row["elapsed_seconds"]
        periods = row["active_periods"]
        previous = 0.0
        for index, (lo, hi) in enumerate(periods):
            if (type(lo) not in (float, int) or not previous <= lo <= elapsed + 0.002
                    or hi is not None and (type(hi) not in (float, int) or not lo <= hi <= elapsed + 0.002)
                    or hi is None and index != len(periods) - 1):
                raise ValueError("Invalid participant active intervals")
            previous = hi if hi is not None else lo
        # Each host has its own monotonic epoch. Anchor relative intervals using
        # a small status request, excluding file transfer, and prefer a shorter
        # round trip. Terminal elapsed time is frozen at completion.
        rtt = now - dispatched
        if peer.anchor is None or (row["state"] not in TERMINAL and rtt < peer.anchor_rtt):
            peer.anchor = (dispatched + now) / 2 - elapsed
            peer.anchor_rtt = rtt
        peer.periods = [(peer.anchor + lo, peer.anchor + hi if hi is not None else None) for lo, hi in periods]
        peer.number, peer.state, peer.held = row["number"], row["state"], row["held"]
        peer.score, peer.bound = row.get("best_score"), row.get("best_bound")
        certificate = row.get("exact_upper")
        if certificate is not None:
            if type(certificate) is not int or not -(1 << 63) <= certificate < 1 << 63:
                raise ValueError("Invalid integer proof bound")
            peer.exact = certificate if peer.exact is None else min(peer.exact, certificate)
            self._check_proof()
        peer.stale = False
        peer.error = None
        peer.observed_at = min(now, peer.anchor + elapsed)
        self._clock()

    def _goal(self, peer):
        job = self.job
        if self.shutting_down or self.fault or job.state == "cancelling" or self.infeasible:
            return "cancel"
        if peer.stage == "search" and self.proof:
            return "cancel"
        if job.keep_best_requested or peer.verifying:
            return "stop"
        # The scalar best-bound callback is for display only. If another running
        # participant owns a checked matching schedule, this worker can finish
        # gracefully and return the exact integer field of its native response.
        # Never ask the remaining search to stop based on this observation.
        if (not job.held and peer.stage == "search" and self.verifier is None
                and self.best is not None and peer.name != self.best_host
                and peer.state == "running" and peer.bound == self.score
                and abs(self.score) < (1 << 53) and (peer.exact is None or peer.exact > self.score)
                and any(p.name == self.best_host and not p.stale and not p.done and p.state == "running"
                        for p in self.members)):
            self.verifier = peer
            peer.verifying = True
            return "stop"
        return "pause" if job.held else "resume"

    def _participant(self, peer, original):
        digest = self.digest if peer.stage == "search" else hashlib.sha256(original.encode()).hexdigest()
        parent = {"worker": self.worker.name, "instance": self.worker.instance,
                  "job_id": self.job.job_id, "number": self.job.order, "model_sha256": digest, "stage": peer.stage}
        # A participant also enforces the remaining budget if the network goes away.
        budget = self.job.settings["time_limit"]
        remaining = max(1, math.ceil(budget - self.job.active_seconds)) if budget else 0
        settings = {**self.job.settings, "seed": peer.seed, "time_limit": remaining}
        settings.pop("uniqueness", None)
        initial_priority = self.job.priority
        accepted = False
        token = None
        last_contact = time.monotonic()
        try:
            while True:
                with self.lock:
                    goal = self._goal(peer)
                    if goal == "pause" and not peer.sent:
                        self.lock.wait(timeout=0.2)
                        continue
                    if goal in {"cancel", "stop"} and (not peer.sent or
                            peer.stale and time.monotonic() - last_contact > PARTICIPANT_LEASE):
                        break
                try:
                    with self.worker.peer_connection(peer.name) as call:
                        if peer.instance is None:
                            ping = call({"op": "ping"})
                            if not ping.get("portfolio"):
                                raise ValueError(f"{peer.name} does not support portfolio")
                            peer.instance = ping["instance"]
                        identity = {"instance": peer.instance, "job_id": peer.job_id}

                        def send(op, **fields):
                            reply = call({"op": op, **identity, **fields})
                            if reply.get("instance") != peer.instance:
                                raise ValueError("Participant worker session changed")
                            return reply

                        while True:
                            t0 = time.monotonic()
                            if not accepted:
                                with self.lock:
                                    if not peer.sent and self._goal(peer) in {"cancel", "stop"}:
                                        return
                                    peer.sent = True
                                send("submit", filename=self.job.filename, problem_json=original,
                                             settings=settings, priority=initial_priority, parent=parent)
                                accepted = True
                                t0 = time.monotonic()
                            reply = send("status")
                            row = reply["job"]
                            last_contact = time.monotonic()
                            with self.lock:
                                self._observe(peer, row, parent, last_contact, t0)
                                goal = self._goal(peer)
                                priority = self.job.priority
                            if row["state"] in TERMINAL:
                                if row["state"] == "succeeded":
                                    result = send("result")
                                    with self.lock:
                                        self._accept(peer, result["problem_json"])
                                elif row.get("outcome") == "infeasible" and peer.stage == "search":
                                    with self.lock:
                                        if self.best is not None:
                                            raise ValueError("Infeasibility contradicts the saved schedule")
                                        self.infeasible = True
                                elif row["state"] == "failed":
                                    peer.error = row.get("message") or "Participant search failed"
                                if peer.verifying and not self.proof:
                                    peer.error = "Native response did not certify the matching bound"
                                peer.verifying = False
                                send("ack")
                                return
                            want_copy = (peer.stage == "search" and peer.score is not None
                                         and (peer.captured is None or peer.score > peer.captured)
                                         and (self.score is None or peer.score > self.score or
                                              self.job.settings.get("uniqueness") and peer.score == self.score))
                            if want_copy or token:
                                token = token or uuid.uuid4().hex
                                try:
                                    snapshot = send("snapshot", request_id=token)
                                    if snapshot["snapshot_state"] == "ready":
                                        with self.lock:
                                            self._accept(peer, snapshot["problem_json"])
                                            goal = self._goal(peer)
                                        send("release_snapshot", request_id=token)
                                        token = None
                                except _RequestError as error:
                                    if error.code not in {"snapshot_unavailable", "snapshot_busy"}:
                                        raise
                                    token = None
                            # Give an already captured second witness a chance to finish
                            # native replay before cancelling the participant.
                            if (goal == "cancel" and token and self.proof and self.job.settings.get("uniqueness")
                                    and not self.job.keep_best_requested and self.job.state != "cancelling"):
                                time.sleep(0.1)
                                continue
                            if goal in {"cancel", "stop"}:
                                if goal == "stop" and not row.get("pid"):
                                    goal = "cancel"
                                if row["state"] != "cancelling" and (goal == "cancel" or not row.get("keep_best_requested")):
                                    send(goal)
                            else:
                                if row["priority"] != priority:
                                    send("priority", priority=priority)
                                if (goal == "pause") != row["held"]:
                                    send(goal)
                            time.sleep(0.2)
                except _RequestError as error:
                    if error.code in {"worker_restarted", "unknown_job", "conflict", "closed", "worker_failed"}:
                        peer.error = str(error)
                        return
                    if error.code not in {"capacity", "reply_transfer_failed", "job_finished", "job_not_started",
                                          "job_cancelling", "snapshot_busy"}:
                        raise ValueError(str(error)) from error
                except (OSError, TimeoutError, ConnectionError) as error:
                    peer.error = str(error)
                with self.lock:
                    peer.stale = True
                    self.lock.wait(timeout=0.4)
        except Exception as error:
            with self.lock:
                peer.error = str(error)
                self.fault = f"{peer.name}: {error}"
        finally:
            with self.lock:
                peer.done = True
                if self.verifier is peer:
                    self.verifier = None
                peer.verifying = False
                peer.periods = [(lo, peer.observed_at if hi is None else hi) for lo, hi in peer.periods]
                self.lock.notify_all()

    def _start_member(self, peer, original):
        thread = threading.Thread(target=self._participant, args=(peer, original),
                                  name=f"orcas-portfolio-{peer.name}", daemon=True)
        thread.start()

    def _run(self):
        job = self.job
        try:
            for peer in self.members:
                self._start_member(peer, job.original)
            with self.lock:
                while True:
                    self._clock()
                    running = any(not p.done and p.state == "running" for p in self.members)
                    if job.state != "cancelling":
                        held = job.held and all(not p.sent or p.done or (p.held and p.state == "paused" and not p.stale)
                                                for p in self.members)
                        paused = held or (not job.held and any(not p.done and p.state == "paused" for p in self.members))
                        job.state = "running" if running else ("paused" if paused else "queued")
                    if running and job.phase is None:
                        job.phase = "solving"
                    if all(p.done for p in self.members):
                        if (self.proof and job.settings.get("uniqueness") and self.alternative is None
                                and self.analysis is None and not self.fault and not job.keep_best_requested
                                and job.state != "cancelling"):
                            winner = next(p for p in self.members if p.name == self.best_host)
                            self.analysis = Participant(winner.name, winner.seed, stage="uniqueness")
                            self.members.append(self.analysis)
                            job.primary = self._document()
                            job.outcome, job.objective, job.best_bound = "optimal", self.score, self.score
                            job.phase = "uniqueness"
                            self.uniqueness_start = job.active_seconds
                            self._start_member(self.analysis, job.primary)
                        else:
                            break
                    self.lock.wait(timeout=0.1)
                self._finish()
        except Exception as error:
            with self.lock:
                self.fault = str(error)
                self._finish()

    def _finish(self):
        job = self.job
        if self.shutting_down or job.state == "cancelling":
            job.state, job.message = "cancelled", "Portfolio cancelled"
        elif self.fault or self.best is None:
            job.state = "failed"
            if job.primary is None:
                job.outcome = "error" if self.fault else ("infeasible" if self.infeasible else "unknown")
            job.message = self.fault or ("Full model proved infeasible" if self.infeasible else
                          next((p.error for p in self.members if p.error), "No feasible schedule was available"))
        else:
            report = None
            if job.settings.get("uniqueness"):
                if self.proof and self.alternative is not None:
                    report = {"status": "multiple", "elapsed_seconds": 0,
                              "alternative_event_timeline": self.alternative}
                else:
                    report = self.analysis_report or {"status": "undetermined" if self.proof else "not_checked",
                              "elapsed_seconds": max(0, job.active_seconds - (self.uniqueness_start or job.active_seconds))}
            job.result = self._document(report)
            job.outcome, job.objective, job.uniqueness, job.best_bound = _checked_output(
                job.original, job.result, bool(job.settings.get("uniqueness")))
            job.state, job.exit_code = "succeeded", 0
            job.primary = None
        job.phase = None
        job.elapsed_seconds = time.monotonic() - job.submitted
        job.original = ""
        self.best = None
        self.alternative = None
        self.lock.notify_all()
