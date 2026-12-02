"""Worker-owned coordination of live full-model and reference partition searches.

The controller stays on the accepting worker when a client disconnects. Search
state is session-local, just like ordinary remote jobs. Participants use their
existing priority queues; no solver or transport work runs on the request thread.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
import uuid

from cooperative_search import CONTINUOUS_STRATEGIES, LIVE_STRATEGIES, REGIONAL_STRATEGIES
from cooperative_regions import RegionTrialLedger
from remote_worker import (TERMINAL, COPY_RETENTION_SECONDS, _RequestError,
                           _filename, _priority, _settings, _checked_output,
                           parse_problem_json)


class _PeerError(Exception):
    def __init__(self, reply):
        self.code = reply.get("error", "worker_error")
        super().__init__(reply.get("message", self.code))


def _exact_json(value):
    # Preserve decimal requirements while changing only solution metadata.
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(k) + ":" + _exact_json(v) for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_exact_json(v) for v in value) + "]"
    return json.dumps(value, allow_nan=False)


@dataclass
class _Group:
    job_id: str
    number: int
    filename: str
    original: str
    settings: dict
    priority: int
    workers: tuple
    fingerprint: str
    strategy: str = "shared"
    submitted: float = field(default_factory=time.monotonic)
    state: str = "queued"
    held: bool = False
    stopping: bool = False
    cancelling: bool = False
    stop_reason: str | None = None
    message: str | None = None
    result: str | None = None
    objective: int | None = None
    bound: int | float | None = None
    outcome: str | None = None
    elapsed: float | None = None
    active: float = 0.0
    last_tick: float = field(default_factory=time.monotonic)
    active_periods: list = field(default_factory=list)
    improvement_active: float | None = None
    ledger: object | None = None
    participants: dict = field(default_factory=dict)
    thread: threading.Thread | None = None
    plan_process: subprocess.Popen | None = None

    @property
    def name(self):
        return f"{Path(self.filename).stem or self.filename}-{self.number:05d}"


class CooperativeWorker:
    """Wrap a SolveWorker with worker-owned cooperative parent jobs.

    ``call(worker, request)`` must be safe from several background threads and
    return the normal decoded protocol reply. Calls to this worker should route
    to ``base.handle`` so participant tasks do not recursively create parents.
    """
    def __init__(self, base, name, call):
        self.base, self.name, self.call = base, name, call
        self.instance = base.instance
        self._lock = threading.RLock()
        self._groups = {}
        self._delivered = {}
        self._copies = {}
        self._closed = threading.Event()

    def _reply(self, **fields):
        return {"ok": True, "instance": self.instance, **fields}

    def _tick(self, group):
        now = time.monotonic()
        # A sampled union of participating searches, not their summed CPU time.
        # A stale running observation conservatively continues consuming budget.
        running = any(p.get("state") in {"running", "stopping"}
                      for p in group.participants.values())
        if group.state not in TERMINAL and running:
            group.active += max(0.0, now - group.last_tick)
            if now > group.last_tick:
                if group.active_periods and group.active_periods[-1][1] == group.last_tick:
                    group.active_periods[-1] = (group.active_periods[-1][0], now)
                else:
                    group.active_periods.append((group.last_tick, now))
        group.last_tick = now
        limit = group.settings.get("time_limit", 0)
        if limit and group.active >= limit and group.state not in TERMINAL:
            group.stopping = True
            group.stop_reason = "time_limit"
        if group.state not in TERMINAL:
            if group.cancelling:
                group.state = "cancelling"
            elif group.stopping:
                group.state = "running" if running else "queued"
            elif group.held:
                # Do not acknowledge a pause until each active child does.
                group.state = "running" if running else "paused"
            elif running:
                group.state = "running"
            elif group.ledger is not None and any(p.get("state") == "paused" for p in group.participants.values()):
                group.state = "paused"
            else:
                group.state = "queued"

    def _peer_sharing(self, peer):
        totals = dict(peer.get("previous_sharing", {}))
        for key, value in peer.get("sharing", {}).items():
            if key == "candidate_receipts":
                totals[key] = (totals.get(key, []) + value)[-64:]
            elif key == "last_candidate_score":
                if type(value) is int:
                    totals[key] = value
            elif type(value) is int and value >= 0:
                totals[key] = totals.get(key, 0) + value
            elif isinstance(value, str) and value:
                totals[key] = value
        return totals

    def _peer_health(self, peer):
        return peer.setdefault("health", {
            "version": 1, "rpc_failures": 0, "protocol_failures": 0,
            "connection_interruptions": 0, "unavailable_seconds": 0.0,
            "worker_instance_changes": 0, "search_restarts": 0,
            "lease_losses": 0, "attempts_total": 0, "attempts": [],
        })

    def _health_snapshot(self, peer, observed_at=None):
        health = self._peer_health(peer)
        result = {key: value for key, value in health.items() if not key.startswith("_")}
        result["attempts"] = [dict(attempt) for attempt in health["attempts"]]
        started = health.get("_outage_started")
        result["unavailable"] = started is not None
        now = time.monotonic() if observed_at is None else observed_at
        result["unavailable_seconds"] = round(health["unavailable_seconds"] + (
            max(0.0, now - started) if started is not None else 0.0), 3)
        return result

    def _peer_unavailable(self, peer):
        # This clock begins when a failed RPC is observed, not when an
        # unobservable network fault first occurred. Keep it across lease loss.
        health = self._peer_health(peer)
        health["rpc_failures"] += 1
        if "_outage_started" not in health:
            health["_outage_started"] = time.monotonic()
            health["connection_interruptions"] += 1

    def _peer_recovered(self, peer):
        health = self._peer_health(peer)
        started = health.pop("_outage_started", None)
        if started is not None:
            health["unavailable_seconds"] += max(0.0, time.monotonic() - started)

    def _begin_attempt(self, peer, group, task, child, session):
        health = self._peer_health(peer)
        if health.pop("_restart_pending", False):
            health["search_restarts"] += 1
        health["attempts_total"] += 1
        health["attempts"].append({
            "job_id": child, "task_id": task["task_id"], "instance": session,
            "seed": task.get("settings", {}).get("seed"), "presolve_seed": task.get("presolve_seed"),
            "started_elapsed_seconds": round(max(0.0, time.monotonic() - group.submitted), 3),
        })
        # Long reference partition runs can create many tasks. Counters retain
        # the entire run; recent attempt identities keep reports bounded.
        del health["attempts"][:-16]

    def _end_attempt(self, peer, group, reason, *, replace=False):
        health = self._peer_health(peer)
        attempts = health["attempts"]
        if attempts and "end_reason" not in attempts[-1]:
            attempts[-1].update(
                ended_elapsed_seconds=round(max(0.0, time.monotonic() - group.submitted), 3),
                end_reason=reason)
            if replace and group.strategy in CONTINUOUS_STRATEGIES:
                health["_restart_pending"] = True

    def _reset_peer(self, peer, state="queued", message=None):
        total_active = peer.get("total_active", 0.0)
        previous_sharing = self._peer_sharing(peer)
        exchanges = peer.get("exchange_updates", 0)
        health = self._peer_health(peer)
        peer.clear()
        peer.update(state=state, total_active=total_active, active_seconds=total_active,
                    previous_sharing=previous_sharing, exchange_updates=exchanges,
                    health=health)
        if message:
            peer["message"] = message

    def _sharing(self, group):
        totals = dict(group.ledger.snapshot().get("sharing", {})) if group.ledger else {}
        totals["exchange_updates"] = sum(peer.get("exchange_updates", 0) for peer in group.participants.values())
        for peer in group.participants.values():
            for key, value in self._peer_sharing(peer).items():
                if key != "last_candidate_score" and type(value) is int and value >= 0:
                    totals[key] = totals.get(key, 0) + value
        return totals

    def _worker_active(self, group):
        return round(sum(peer.get("total_active", 0.0) for peer in group.participants.values()), 3)

    def _snapshot(self, group):
        self._tick(group)
        terminal = group.state in TERMINAL
        health_observed_at = group.submitted + group.elapsed if terminal else None
        cooperative = group.ledger.snapshot() if group.ledger else {"pending": 0, "running": 0, "completed": 0, "outcome": "planning", "strategy": group.strategy}
        cooperative.update(sharing=self._sharing(group), worker_active_seconds=self._worker_active(group))
        result = {"job_id": group.job_id, "number": group.number, "name": group.name,
                  "filename": group.filename, "priority": group.priority, "held": group.held,
                  "pid": None, "backend": group.settings["backend"],
                  "settings": dict(group.settings), "state": group.state,
                  "phase": None if terminal or group.ledger is None else "solving",
                  "active_seconds": round(group.active, 3),
                  "elapsed_seconds": round(group.elapsed if terminal else time.monotonic() - group.submitted, 3),
                  "primary_available": group.result is not None,
                  "cooperative": cooperative, "workers": list(group.workers),
                  "worker_active_seconds": self._worker_active(group),
                  "timing_estimated": True,
                  "participants": {name: {**{k: v for k, v in peer.items()
                                              if k in {"state", "job_id", "name", "message", "best_score", "best_bound", "active_seconds"}},
                                          "sharing": self._peer_sharing(peer),
                                          "health": self._health_snapshot(peer, health_observed_at)}
                                   for name, peer in group.participants.items()}}
        if group.objective is not None:
            result["best_score"] = group.objective
            if group.improvement_active is not None:
                result["seconds_since_improvement"] = max(0.0, round(group.active - group.improvement_active, 3))
        if group.bound is not None:
            result["best_bound"] = group.bound
        if group.stopping:
            result["keep_best_requested"] = True
        if group.stop_reason:
            result["stop_reason"] = group.stop_reason
        if terminal:
            result.update(outcome=group.outcome, exit_code=0 if group.state == "succeeded" else 1,
                          stdout="", stderr="")
            if group.result is not None:
                result["objective"] = group.objective
            if group.message:
                result["message"] = group.message
        return result

    def _find(self, request):
        if "job_id" in request:
            key = request["job_id"]
            found = self._groups.get(key)
            if found is None and request.get("op") in {"status", "result", "snapshot"}:
                receipt = self._delivered.get(key)
                if receipt and time.monotonic() - receipt[1] < COPY_RETENTION_SECONDS:
                    self._delivered[key] = (receipt[0], time.monotonic())
                    found = receipt[0]
            return found
        selector = request.get("job")
        if not isinstance(selector, str):
            return None
        return next((g for g in self._groups.values()
                     if g.name == selector or selector.isdecimal() and g.number == int(selector)), None)

    def handle(self, request):
        try:
            with self._lock:
                if not isinstance(request, dict):
                    return self.base.handle(request)
                op = request.get("op")
                if op == "ping":
                    reply = self.base.handle(request)
                    if reply.get("ok"):
                        reply["cooperative"] = True
                        reply["retained_jobs"] += len(self._groups)
                    return reply
                if request.get("instance") != self.instance:
                    return self.base.handle(request)
                if op == "submit" and "workers" in request:
                    return self._submit(request)
                if op == "list":
                    reply = self.base.handle(request)
                    if reply.get("ok"):
                        reply["jobs"].extend(self._snapshot(g) for g in self._groups.values())
                        reply["jobs"].sort(key=lambda j: (-j["priority"], j["number"]))
                    return reply
                group = self._find(request)
                if group is None:
                    if op == "submit":
                        with self.base._condition:
                            if len(self.base._jobs) + len(self._groups) >= self.base.max_jobs:
                                # Retries of an existing ordinary job are still valid.
                                if request.get("job_id") not in self.base._jobs:
                                    raise _RequestError("capacity", "Worker job capacity reached")
                    return self.base.handle(request)
                allowed = {"op", "instance", "job_id", "job"}
                if op == "priority":
                    allowed.add("priority")
                if op == "snapshot":
                    allowed.add("request_id")
                if set(request) - allowed:
                    raise _RequestError("invalid_request", "Request contains unsupported fields")
                if op == "ack":
                    if group.state not in TERMINAL:
                        raise _RequestError("job_running", "Final delivery cannot be acknowledged while work remains")
                    self._delivered[group.job_id] = (group, time.monotonic())
                    self._groups.pop(group.job_id, None)
                    self._expire_receipts()
                    return self._reply(acknowledged=group.job_id)
                if op in {"pause", "resume", "priority"}:
                    if group.state in TERMINAL or group.stopping or group.cancelling:
                        raise _RequestError("job_finished", "This job is finished or stopping")
                    if op == "priority":
                        group.priority = _priority(request.get("priority"))
                    else:
                        group.held = op == "pause"
                elif op == "stop" and group.state not in TERMINAL:
                    group.stopping = True
                elif op == "cancel" and group.state not in TERMINAL:
                    group.cancelling = True
                elif op not in {"status", "result", "snapshot", "stop", "cancel"}:
                    raise _RequestError("invalid_request", "Unknown operation")
                reply = self._reply(job=self._snapshot(group))
                if op == "result" and group.result is not None:
                    reply.update(problem_json=group.result, result_kind="final")
                if op == "snapshot":
                    token = request.get("request_id")
                    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", token):
                        raise _RequestError("invalid_request", "A snapshot requires a request_id")
                    old = self._copies.get(token)
                    if old is not None and time.monotonic() - old[2] < COPY_RETENTION_SECONDS:
                        if old[0] != group.job_id:
                            raise _RequestError("conflict", "This snapshot token belongs to a different job")
                        return old[1]
                    saved = group.result or self._saved(group, optimal=False)
                    if saved is None:
                        raise _RequestError("snapshot_unavailable", "No checked cooperative schedule is available yet")
                    reply.update(request_id=token, snapshot_state="ready", problem_json=saved)
                    self._copies = {key: value for key, value in self._copies.items() if time.monotonic() - value[2] < COPY_RETENTION_SECONDS}
                    if len(self._copies) >= max(16, self.base.max_jobs):
                        raise _RequestError("snapshot_busy", "Too many recent snapshot requests; retry shortly")
                    self._copies[token] = (group.job_id, reply, time.monotonic())
                return reply
        except _RequestError as error:
            return {"ok": False, "instance": self.instance, "error": error.code, "message": error.message}

    def _expire_receipts(self):
        now = time.monotonic()
        self._delivered = {key: value for key, value in self._delivered.items()
                           if now - value[1] < COPY_RETENTION_SECONDS}
        while len(self._delivered) > max(16, self.base.max_jobs):
            del self._delivered[min(self._delivered, key=lambda k: self._delivered[k][1])]

    def _submit(self, request):
        if self._closed.is_set():
            raise _RequestError("closed", "The worker is shutting down")
        allowed = {"op", "instance", "job_id", "problem_json", "settings", "priority", "filename", "workers", "cooperative_strategy"}
        if set(request) - allowed:
            raise _RequestError("invalid_request", "Request contains unsupported fields")
        workers = request.get("workers")
        if (not isinstance(workers, list) or len(workers) < 2 or len(workers) > 32
                or any(not isinstance(w, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", w) for w in workers)
                or len(set(workers)) != len(workers)):
            raise _RequestError("invalid_request", "Cooperative work requires 2-32 distinct worker names")
        strategy = request.get("cooperative_strategy", "shared")
        if not isinstance(strategy, str) or strategy not in LIVE_STRATEGIES | {"partition", "neighborhood"}:
            raise _RequestError("invalid_request", "Unknown cooperative strategy")
        settings = _settings(request.get("settings", {}))
        if strategy in LIVE_STRATEGIES and settings["backend"] != "cp_sat":
            raise _RequestError("invalid_request", "Live cooperative search currently requires cp_sat")
        if settings.get("uniqueness"):
            raise _RequestError("invalid_request", "Cooperative uniqueness is not implemented; run uniqueness on the final result separately")
        original = request.get("problem_json")
        if not isinstance(original, str):
            raise _RequestError("invalid_request", "problem_json must contain the original JSON text")
        if self.base.max_payload is not None and len(original.encode("utf-8")) > self.base.max_payload:
            raise _RequestError("document_too_large", "Problem exceeds the broker payload limit")
        filename = _filename(request.get("filename"))
        priority = _priority(request.get("priority", 0))
        job_id = request.get("job_id")
        if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", job_id):
            raise _RequestError("invalid_request", "Invalid internal job identity")
        fingerprint = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
        previous = self._groups.get(job_id)
        if previous:
            if previous.fingerprint != fingerprint:
                raise _RequestError("conflict", "This job_id already identifies a different submission")
            return self._reply(job=self._snapshot(previous))
        with self.base._condition:
            if job_id in self.base._jobs or job_id in self._delivered or job_id in self.base._delivered:
                raise _RequestError("conflict", "This job identity has already been used")
            if len(self.base._jobs) + len(self._groups) >= self.base.max_jobs:
                raise _RequestError("capacity", "Worker job capacity reached")
            self.base._sequence += 1
            group = _Group(job_id, self.base._sequence, filename, original, settings,
                           priority, tuple(workers), fingerprint, strategy)
            self._groups[job_id] = group
        group.thread = threading.Thread(target=self._coordinate, args=(group,),
                                        name=f"orcas-group-{group.number}", daemon=True)
        group.thread.start()
        return self._reply(job=self._snapshot(group))

    def _peer(self, worker, request):
        if worker == self.name and request.get("op") == "submit":
            with self._lock, self.base._condition:
                if request.get("job_id") not in self.base._jobs and len(self.base._jobs) + len(self._groups) >= self.base.max_jobs:
                    raise _PeerError({"error": "capacity", "message": "Worker job capacity reached"})
                reply = self.call(worker, request)
        else:
            reply = self.call(worker, request)
        if not isinstance(reply, dict) or not reply.get("ok"):
            raise _PeerError(reply if isinstance(reply, dict) else {"message": "Invalid worker reply"})
        return reply

    def _coordinate(self, group):
        try:
            from cooperative_search import FullModelLedger, Ledger
            with tempfile.TemporaryDirectory(prefix="orcas-cooperative-") as directory:
                source, target = Path(directory) / "problem.json", Path(directory) / "plan.json"
                source.write_text(group.original, encoding="utf-8")
                with tempfile.TemporaryFile() as errors:
                    process = subprocess.Popen([str(self.base.executable), "--cooperative-plan", str(source), str(target)],
                                               stdout=subprocess.DEVNULL, stderr=errors)
                    with self._lock:
                        group.plan_process = process
                    while process.poll() is None:
                        if self._closed.wait(0.1) or group.cancelling or group.stopping:
                            process.terminate()
                            try:
                                process.wait(timeout=3)
                            except subprocess.TimeoutExpired:
                                process.kill()
                                process.wait()
                            break
                    if group.cancelling or group.stopping or self._closed.is_set():
                        self._finish(group)
                        return
                    if process.returncode:
                        errors.seek(0)
                        raise ValueError("Cooperative model planning failed: " + errors.read(4000).decode("utf-8", "replace"))
                plan = json.loads(target.read_text(encoding="utf-8"))
            with self._lock:
                group.plan_process = None
                group.ledger = (FullModelLedger(plan, group.workers, strategy=group.strategy)
                                if group.strategy in CONTINUOUS_STRATEGIES else
                                RegionTrialLedger(plan, group.workers, strategy=group.strategy)
                                if group.strategy in REGIONAL_STRATEGIES else
                                Ledger(plan, initial_partitions=max(2, len(group.workers) * 2), strategy=group.strategy))
                group.participants = {name: {"state": "queued"} for name in group.workers}
            threads = [threading.Thread(target=self._participant, args=(group, name),
                                         name=f"orcas-part-{group.number}-{i}", daemon=True)
                       for i, name in enumerate(group.workers)]
            for thread in threads:
                thread.start()
            while any(thread.is_alive() for thread in threads):
                with self._lock:
                    self._tick(group)
                    self._refresh(group)
                self._closed.wait(0.1)
            self._finish(group)
        except Exception as error:
            with self._lock:
                group.message = str(error)
                group.cancelling = True
            self._finish(group, failed=True)

    def _refresh(self, group, improvement_age=None, improvement_wall_age=None):
        if group.ledger is None:
            return
        objective = group.ledger.objective
        if objective is not None and (group.objective is None or objective > group.objective):
            group.objective = objective
            age = improvement_age if type(improvement_age) in (int, float) and math.isfinite(improvement_age) and improvement_age >= 0 else 0.0
            if (type(improvement_wall_age) in (int, float) and math.isfinite(improvement_wall_age)
                    and improvement_wall_age >= 0):
                discovered = time.monotonic() - improvement_wall_age
                # Native monotonic clocks are local to each machine. Its age
                # maps the discovery into this supervisor's sampled active
                # periods, including work by other participants while the
                # discovering worker was paused. Transport latency is estimated.
                sampled_age = sum(max(0.0, end - max(start, discovered))
                                  for start, end in group.active_periods)
                age = max(age, sampled_age)
            group.improvement_active = max(0.0, group.active - age)
        group.bound = group.ledger.upper_bound

    def _participant(self, group, name):
        session = None
        child = None
        task = None
        command_state = None
        priority = None
        completed = 0
        unavailable_since = None
        abandoned = []
        while True:
            with self._lock:
                self._tick(group)
                done = group.cancelling or group.stopping or self._closed.is_set() or group.ledger.finished
                if done and child is None:
                    group.participants[name]["state"] = "finished"
                    return
            try:
                if session is None:
                    hello = self._peer(name, {"op": "ping"})
                    if hello.get("cooperative") is not True:
                        raise _PeerError({"error": "unsupported", "message": "Worker does not support cooperative tasks; update all workers"})
                    if group.strategy in LIVE_STRATEGIES and hello.get("cooperative_live") is not True:
                        raise _PeerError({"error": "unsupported", "message": "Worker does not support live cooperative search; update all selected workers"})
                    session = hello["instance"]
                    with self._lock:
                        health = self._peer_health(group.participants[name])
                        previous_instance = health.get("last_instance")
                        if previous_instance is not None and previous_instance != session:
                            health["worker_instance_changes"] += 1
                        health["last_instance"] = session
                if abandoned:
                    old_session, old_child = abandoned[0]
                    if old_session != session:
                        abandoned.pop(0)
                    else:
                        try:
                            self._peer(name, {"op": "cancel", "instance": session, "job_id": old_child})
                            old = self._peer(name, {"op": "status", "instance": session, "job_id": old_child})
                            if old["job"]["state"] in TERMINAL:
                                self._peer(name, {"op": "ack", "instance": session, "job_id": old_child})
                                abandoned.pop(0)
                            else:
                                self._closed.wait(0.2)
                                continue
                        except _PeerError as error:
                            if error.code == "unknown_job":
                                abandoned.pop(0)
                            else:
                                raise
                if child is None:
                    with self._lock:
                        if group.held:
                            group.participants[name]["state"] = "paused"
                            task = None
                        else:
                            settings = {k: v for k, v in group.settings.items() if k not in {"uniqueness", "presolve_seed"}}
                            if group.strategy in LIVE_STRATEGIES:
                                settings["time_limit"] = 0
                                settings["seed"] = (settings.get("seed", 0) + 104729 * group.workers.index(name)) % 2147483648
                            else:
                                settings["time_limit"] = 60
                            task = group.ledger.claim(name, settings=settings)
                        if task is not None:
                            if group.strategy in LIVE_STRATEGIES:
                                task["presolve_seed"] = group.settings.get("presolve_seed", group.settings.get("seed", 0))
                            child = uuid.uuid4().hex
                            self._begin_attempt(group.participants[name], group, task, child, session)
                            group.participants[name].update(job_id=child, state="queued")
                            command_state, priority = None, group.priority
                    if task is None:
                        self._closed.wait(0.2)
                        continue
                submission = {"op": "submit", "instance": session, "job_id": child,
                              "filename": f"cooperative-{group.number}-{name}.json",
                              "problem_json": group.original,
                              "settings": dict(task["settings"]),
                              "priority": priority, "cooperative_task": task,
                              "cooperative_parent": {"name": group.name, "number": group.number,
                                                     "supervisor": self.name}}
                # Retrying this exact submission is idempotent after reply loss.
                peer = group.participants[name]
                if not peer.get("submitted"):
                    reply = self._peer(name, submission)
                    with self._lock:
                        peer["submitted"] = True
                        peer["name"] = reply["job"]["name"]
                with self._lock:
                    desired = "cancel" if group.cancelling or self._closed.is_set() else (
                        "stop" if group.stopping or group.ledger.finished else ("pause" if group.held else "resume"))
                    if (desired == "resume" and group.strategy in REGIONAL_STRATEGIES and
                            group.ledger.wants_handoff(task["task_id"], peer.get("child_active", 0))):
                        desired = "stop"
                    wanted_priority = group.priority
                if desired != command_state:
                    try:
                        self._peer(name, {"op": desired, "instance": session, "job_id": child})
                        command_state = desired
                    except _PeerError as error:
                        if error.code not in {"job_finished", "job_not_started", "job_cancelling"}:
                            raise
                        if error.code == "job_not_started" and desired in {"stop", "cancel"}:
                            self._peer(name, {"op": "cancel", "instance": session, "job_id": child})
                            command_state = "cancel"
                if wanted_priority != priority and desired not in {"stop", "cancel"}:
                    try:
                        self._peer(name, {"op": "priority", "instance": session, "job_id": child,
                                          "priority": wanted_priority})
                    except _PeerError as error:
                        if error.code not in {"job_finished", "job_cancelling"}:
                            raise
                    priority = wanted_priority
                if group.strategy in LIVE_STRATEGIES and desired not in {"cancel", "stop"}:
                    with self._lock:
                        exchange = peer.get("pending_exchange")
                        if exchange is None:
                            score = peer.get("known_objective")
                            offered_score, offered_id = peer.get("offered_native", (None, None))
                            layout = offered_id if offered_id and offered_score == score else peer.get("known_presolved_id")
                            exchange = group.ledger.exchange(score, peer.get("known_bound"),
                                                             task_id=task["task_id"], presolved_id=layout)
                            if exchange is not None:
                                peer["pending_exchange"] = exchange
                        operation = {"op": "cooperate", "instance": session, "job_id": child,
                                     "after": peer.get("live_revision", 0)}
                        if exchange is not None:
                            operation["exchange"] = exchange
                    reply = self._peer(name, operation)
                    with self._lock:
                        if exchange is not None:
                            peer.pop("pending_exchange", None)
                            if exchange["objective"] is not None:
                                peer["known_objective"] = exchange["objective"]
                                peer["offered_native"] = (exchange["objective"], exchange.get("presolved_id"))
                            if exchange["upper_bound"] is not None:
                                peer["known_bound"] = exchange["upper_bound"]
                            peer["exchange_updates"] = peer.get("exchange_updates", 0) + 1
                else:
                    reply = self._peer(name, {"op": "status", "instance": session, "job_id": child})
                with self._lock:
                    self._tick(group)
                    peer["state"] = reply["job"]["state"]
                    reported_active = reply["job"].get("active_seconds", 0.0)
                    peer["total_active"] = peer.get("total_active", 0.0) + max(0.0, reported_active - peer.get("child_active", 0.0))
                    peer["child_active"] = reported_active
                    peer["active_seconds"] = peer["total_active"]
                    for key in ("best_score", "best_bound"):
                        if reply["job"].get(key) is not None:
                            peer[key] = reply["job"][key]
                    group.active = max(group.active, max((p.get("total_active", 0.0) for p in group.participants.values()), default=0.0))
                    live = reply.get("cooperative_live")
                    if live is not None and group.strategy in LIVE_STRATEGIES:
                        group.ledger.update(task["task_id"], live)
                        peer["live_revision"] = live["revision"]
                        if live.get("objective") is not None:
                            previous = peer.get("known_objective")
                            if previous is None or live["objective"] > previous:
                                peer["known_objective"] = live["objective"]
                                peer["known_presolved_id"] = live.get("presolved_id")
                            elif live["objective"] == previous and live.get("presolved_id") is not None:
                                peer["known_presolved_id"] = live["presolved_id"]
                        if live.get("upper_bound") is not None:
                            previous = peer.get("known_bound")
                            peer["known_bound"] = live["upper_bound"] if previous is None else min(previous, live["upper_bound"])
                        if isinstance(live.get("sharing"), dict):
                            peer["sharing"] = live["sharing"]
                        self._refresh(group, live.get("seconds_since_improvement"), live.get("seconds_since_improvement_wall"))
                    peer.pop("message", None)
                    self._peer_recovered(peer)
                    unavailable_since = None
                if reply["job"]["state"] in TERMINAL:
                    result = self._peer(name, {"op": "result", "instance": session, "job_id": child})
                    envelope = result.get("cooperative_result")
                    with self._lock:
                        if group.cancelling:
                            group.ledger.release(task["task_id"])
                        elif envelope is not None:
                            group.ledger.complete(task["task_id"], envelope)
                        else:
                            group.ledger.release(task["task_id"])
                            if not group.cancelling and not group.stopping and not group.ledger.finished:
                                raise ValueError(result["job"].get("message", "Participant returned no cooperative result"))
                        if isinstance(envelope, dict) and isinstance(envelope.get("sharing"), dict):
                            peer["sharing"] = envelope["sharing"]
                        self._refresh(group, reply["job"].get("seconds_since_improvement"), reply["job"].get("seconds_since_improvement_wall"))
                    self._peer(name, {"op": "ack", "instance": session, "job_id": child})
                    with self._lock:
                        self._end_attempt(peer, group, "completed")
                        if group.strategy in CONTINUOUS_STRATEGIES:
                            peer["state"] = "finished"
                            peer.pop("job_id", None)
                            return
                        self._reset_peer(peer)
                    child, task = None, None
                    completed += 1
                self._closed.wait(0.2)
            except _PeerError as error:
                with self._lock:
                    peer = group.participants[name]
                    self._peer_health(peer)["protocol_failures"] += 1
                    peer["message"] = str(error)
                    if error.code in {"worker_restarted", "unknown_job", "closed"}:
                        if task is not None:
                            group.ledger.release(task["task_id"])
                        self._end_attempt(peer, group, error.code, replace=True)
                        self._reset_peer(peer)
                        child, task, session = None, None, None
                    elif error.code not in {"capacity", "worker_failed"}:
                        group.message = f"{name}: {error}"
                        group.cancelling = True
                        if child is None:
                            if task is not None:
                                group.ledger.release(task["task_id"])
                            return
                        # Keep ownership until cancellation is acknowledged.
                        # The next loop uses ordinary status, so a failed live
                        # exchange cannot block cleanup of its native process.
                        command_state = None
                if self._closed.wait(1):
                    return
            except (ValueError, KeyError, TypeError) as error:
                with self._lock:
                    group.message = group.message or f"{name}: {error}"
                    group.cancelling = True
                # Next iteration cancels the known child before exiting.
                if child is None:
                    return
                command_state = None
                self._closed.wait(0.2)
            except Exception as error:
                # Transport ambiguity never reissues a claim or changes session.
                # The same submission/status is retried after reconnection.
                with self._lock:
                    now = time.monotonic()
                    peer = group.participants[name]
                    self._peer_unavailable(peer)
                    unavailable_since = unavailable_since if unavailable_since is not None else now
                    duration = now - unavailable_since
                    group.participants[name]["message"] = f"Connection unavailable: {error}"
                    stopping = group.stopping or group.cancelling or self._closed.is_set() or group.ledger.finished
                    if stopping and duration >= 10:
                        if task is not None:
                            group.ledger.release(task["task_id"])
                        group.participants[name]["state"] = "unreachable"
                        group.participants[name]["message"] = "Stop unconfirmed; participant task lease will expire"
                        self._end_attempt(peer, group, "stop_unconfirmed")
                        return
                    if duration >= 30:
                        if child is not None:
                            self._peer_health(peer)["lease_losses"] += 1
                            self._end_attempt(peer, group, "lease_lost", replace=True)
                        if child is not None and session is not None:
                            abandoned.append((session, child))
                        if task is not None:
                            group.ledger.release(task["task_id"])
                        self._reset_peer(group.participants[name], state="unreachable",
                                         message="Task lease lost; unfinished search will restart")
                        child, task, session = None, None, None
                        unavailable_since = now
                if self._closed.wait(1):
                    return

    def _saved(self, group, optimal=False):
        if group.ledger is None or group.ledger.incumbent is None:
            return None
        saved = group.ledger.incumbent.get("problem_json")
        if not isinstance(saved, str):
            raise ValueError("Cooperative incumbent omitted its checked schedule")
        document = parse_problem_json(saved)
        solution = document["solution"]
        solution["status"] = "optimal" if optimal else "feasible"
        bound = group.ledger.upper_bound
        if optimal:
            solution["best_bound"] = solution["objective"]
        elif bound is not None:
            solution["best_bound"] = bound
        else:
            solution.pop("best_bound", None)
        solution.pop("uniqueness", None)
        solution["cooperative"] = {"strategy": group.strategy, "worker_count": len(group.workers),
                                   "active_seconds_estimate": round(group.active, 3),
                                   "worker_active_seconds": self._worker_active(group),
                                   "sharing": self._sharing(group),
                                   "participants": {name: {"active_seconds": round(peer.get("total_active", 0.0), 3),
                                                           "sharing": self._peer_sharing(peer)}
                                                    for name, peer in group.participants.items()},
                                   "complete_proof": bool(optimal)}
        count_key = "completed_searches" if group.strategy in CONTINUOUS_STRATEGIES else "partition_count"
        solution["cooperative"][count_key] = group.ledger.snapshot().get("completed", 0)
        output = _exact_json(document)
        _checked_output(group.original, output)
        return output

    def _finish(self, group, failed=False):
        with self._lock:
            self._tick(group)
            self._refresh(group)
            optimal = group.ledger is not None and group.ledger.finished and group.ledger.outcome == "optimal"
            aborted = failed or bool(group.message and group.cancelling)
            if not group.cancelling or aborted:
                try:
                    group.result = self._saved(group, optimal=optimal)
                except Exception as error:
                    group.result = None
                    group.message = f"Could not publish cooperative result: {error}"
                    aborted = True
            if group.result is not None:
                # Preserve a checked feasible answer if a participant failed.
                # The message records interruption; no incomplete proof becomes optimal.
                group.state = "succeeded"
            elif aborted:
                group.state = "failed"
            elif group.cancelling:
                group.state = "cancelled"
            elif group.ledger is not None and group.ledger.finished and group.ledger.outcome == "infeasible":
                group.state = "failed"
                group.message = "The complete cooperative search proved the problem infeasible."
            else:
                group.state = "failed"
                group.message = group.message or "Stopped before a feasible schedule was available; no result was saved."
            group.outcome = "optimal" if optimal else ("feasible" if group.result else (
                "infeasible" if group.ledger is not None and group.ledger.outcome == "infeasible" else "unknown"))
            group.elapsed = time.monotonic() - group.submitted

    def close(self):
        self._closed.set()
        with self._lock:
            groups = list(self._groups.values())
            for group in groups:
                group.cancelling = True
        # Independent requests prevent one offline worker blocking all cleanup.
        cleanup = []
        for group in groups:
            for name, peer in list(group.participants.items()):
                if peer.get("job_id"):
                    def cancel(name=name, peer=dict(peer)):
                        try:
                            hello = self._peer(name, {"op": "ping"})
                            self._peer(name, {"op": "cancel", "instance": hello["instance"], "job_id": peer["job_id"]})
                        except Exception:
                            pass
                    thread = threading.Thread(target=cancel, daemon=True)
                    thread.start()
                    cleanup.append(thread)
        deadline = time.monotonic() + 6
        for thread in cleanup:
            thread.join(max(0, deadline - time.monotonic()))
        self.base.close()
