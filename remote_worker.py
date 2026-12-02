"""In-memory ORCAS priority queue with one running solver and live pause/resume."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from urllib.parse import urlsplit


BACKENDS = {"cp_sat", "cbc", "highs", "glpk", "scip"}
TERMINAL = {"succeeded", "failed", "cancelled"}
UNIQUENESS = {"unique", "multiple", "undetermined", "not_checked", "error"}
LOG_LIMIT = 8192
PRIMARY_POLL_SECONDS = 0.1
INT_MAX = 2147483647
COPY_RETENTION_SECONDS = 120
COOPERATIVE_LEASE_SECONDS = 30


def _worker_lock_key(server, name):
    """Normalize spelling and remove credentials from a local broker identity."""
    address = urlsplit(server if "://" in server else "nats://" + server)
    scheme = address.scheme.lower()
    host = address.hostname.lower().rstrip(".")
    # Native NATS and TLS URLs identify the same subject namespace. Host aliases
    # are checked by the live probe; DNS lookup must not stall acquiring a lock.
    transport = "nats" if scheme in {"nats", "tls"} else "websocket"
    port = address.port or {"nats": 4222, "tls": 4222, "ws": 80, "wss": 443}[scheme]
    path = address.path.rstrip("/") if transport == "websocket" else ""
    identity = json.dumps((transport, host, port, path, name), separators=(",", ":"))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


@contextmanager
def worker_identity_lock(server, name):
    """Serialize this user's local starts; the network probe checks live peers."""
    # A fixed host-local location works for both an interactive shell and a user
    # service even when their TMPDIR/XDG_RUNTIME_DIR environments differ.
    directory = _worker_lock_directory()
    directory.mkdir(mode=0o700, exist_ok=True)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    lock = None
    try:
        info = os.fstat(descriptor)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("Worker lock directory must be private and owned by the current user")
        lock = os.open(_worker_lock_key(server, name) + ".lock",
                       os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW,
                       0o600, dir_fd=descriptor)
        info = os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("Worker lock must be a regular file owned by the current user")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"Worker name {name!r} is already in use by another local worker for this broker. "
                             "Stop the existing worker or choose a distinct --name.") from None
        yield
    finally:
        if lock is not None:
            os.close(lock)
        os.close(descriptor)
        # Never unlink a lock inode: another starter may already have opened it.


def _worker_lock_directory():
    return Path("/tmp") / f"orcas-worker-locks-{os.getuid()}"


class _RequestError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


@dataclass
class _Job:
    job_id: str
    fingerprint: str
    settings: dict
    original: str
    priority: int
    order: int
    filename: str
    name: str
    state: str = "queued"
    held: bool = False
    submitted: float = field(default_factory=time.monotonic)
    elapsed_seconds: float | None = None
    active_seconds: float = 0.0
    active_since: float | None = None
    active_periods: list = field(default_factory=list)
    progress_objective: int | None = None
    improvement_active_seconds: float | None = None
    improvement_monotonic: float | None = None
    progress_active_end: float | None = None
    process: subprocess.Popen | None = None
    ready: bool = False
    stop_requested: bool = False
    keep_best_requested: bool = False
    stop_reason: str | None = None
    cancel_deadline: float | None = None
    exit_seen: float | None = None
    folder: tempfile.TemporaryDirectory | None = None
    model: Path | None = None
    original_fd: int | None = None
    original_identity: tuple | None = None
    tails: list = field(default_factory=lambda: [bytearray(), bytearray()])
    pipe_eof: list = field(default_factory=lambda: [False, False])
    result: str | None = None
    primary: str | None = None
    phase: str | None = None
    primary_check_at: float = 0.0
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    outcome: str | None = None
    objective: int | None = None
    best_bound: int | float | None = None
    uniqueness: str | None = None
    message: str | None = None
    cooperative_task: dict | None = None
    cooperative_parent: dict | None = None
    task_result: dict | None = None
    cooperative_last_seen: float = field(default_factory=time.monotonic)
    cooperative_exchange: dict | None = None
    cooperative_live: dict | None = None
    cooperative_live_identity: tuple | None = None


@dataclass
class _SnapshotCopy:
    job: dict
    future: Future
    last_poll: float


def _hardware():
    from install import build_resources, cgroup_directories, read_system_file

    cpus, available = build_resources()
    match = re.search(r"^MemTotal:\s+(\d+)\s+kB", read_system_file("/proc/meminfo"), re.M)
    total = int(match[1]) * 1024 if match else None
    for directory in cgroup_directories():
        limit = read_system_file(directory / "memory.max").strip()
        if limit.isdigit():
            total = int(limit) if total is None else min(total, int(limit))
    try:
        loads = os.getloadavg()
    except OSError:
        loads = (None, None, None)
    return {"hostname": socket.gethostname(), "logical_cpus": cpus,
            "memory_available_bytes": available, "memory_total_bytes": total,
            "load_1m": loads[0], "load_5m": loads[1], "load_15m": loads[2]}


def _priority(value):
    if type(value) is not int or not 0 <= value <= INT_MAX:
        raise _RequestError("invalid_request", f"priority must be an integer from 0 to {INT_MAX}")
    return value


def _settings(value):
    if not isinstance(value, dict) or set(value) - {"backend", "threads", "time_limit", "seed", "presolve_seed", "uniqueness"}:
        raise _RequestError("invalid_request", "settings accepts backend, threads, time_limit, seed and uniqueness")
    backend = value.get("backend", "cp_sat")
    if not isinstance(backend, str) or backend not in BACKENDS:
        raise _RequestError("invalid_request", "Unknown solver backend")
    result = {"backend": backend, "time_limit": 0}
    for name in ("threads", "time_limit", "seed", "presolve_seed"):
        if name in value:
            number = value[name]
            if type(number) is not int or not 0 <= number <= INT_MAX:
                raise _RequestError("invalid_request", f"{name} must be an integer from 0 to {INT_MAX}")
            result[name] = number
    if backend in {"cbc", "glpk"} and result.get("threads", 0) > 0:
        raise _RequestError("invalid_request", f"{backend} does not support a threads override")
    if backend != "cp_sat" and ("seed" in result or "presolve_seed" in result):
        raise _RequestError("invalid_request", "Only cp_sat supports an explicit seed")
    if "uniqueness" in value:
        if type(value["uniqueness"]) is not bool:
            raise _RequestError("invalid_request", "uniqueness must be a boolean")
        if value["uniqueness"]:
            result["uniqueness"] = True
    return result


def _filename(value):
    if (not isinstance(value, str) or not value or not value.isprintable()
            or value in {".", ".."} or "/" in value or "\\" in value):
        raise _RequestError("invalid_request", "filename must be a printable file basename")
    try:
        if len(value.encode("utf-8")) > 255:
            raise _RequestError("invalid_request", "filename exceeds 255 UTF-8 bytes")
    except UnicodeError:
        raise _RequestError("invalid_request", "filename must be valid UTF-8 text") from None
    return value


LIVE_TASK_STRATEGIES = frozenset({"shared", "portfolio", "cutoff", "region"})
MAX_SHARED_FACTS = 256
EXACT_JSON_INTEGER = 9007199254740991


def _wire_int(value):
    return type(value) is int and abs(value) <= EXACT_JSON_INTEGER


def _wire_identity(value):
    return isinstance(value, str) and 0 < len(value) <= 128 and all("!" <= ch <= "~" for ch in value)


def _check_presolved(candidate):
    values = candidate.get("presolved_values")
    identity = candidate.get("presolved_id")
    if values is None and identity is None:
        return
    if (candidate.get("objective") is None or not _wire_identity(identity)
            or not isinstance(values, list) or not all(_wire_int(item) for item in values)):
        raise ValueError("Invalid presolved assignment or identity")


def _check_fact_bounds(bounds):
    if not isinstance(bounds, list) or len(bounds) > MAX_SHARED_FACTS:
        raise ValueError("Invalid number of shared variable bounds")
    for row in bounds:
        if (not isinstance(row, list) or len(row) != 3 or not all(_wire_int(v) for v in row)
                or not 0 <= row[0] <= INT_MAX or row[1] > row[2]):
            raise ValueError("Invalid shared variable bound")


def _check_facts(facts, task):
    if (not isinstance(facts, dict) or set(facts) - {"suggestions"} != {"identity", "bounds", "clauses"}
            or not _wire_identity(facts["identity"])):
        raise ValueError("Invalid shared fact identity or fields")
    bounds, clauses = facts["bounds"], facts["clauses"]
    suggestions = facts.get("suggestions", [])
    _check_fact_bounds(bounds)
    _check_fact_bounds(suggestions)
    if not isinstance(clauses, list) or len(clauses) > MAX_SHARED_FACTS:
        raise ValueError("Invalid number of shared clauses")
    if (((bounds or suggestions) and not task.get("share_variable_bounds")) or (clauses and not task.get("share_clauses"))
            or not (bounds or clauses or suggestions)):
        raise ValueError("Shared facts use an empty or disabled channel")
    for row in clauses:
        if (not isinstance(row, list) or len(row) != 2 or
                any(type(v) is not int or not -INT_MAX <= v <= INT_MAX for v in row)):
            raise ValueError("Invalid shared clause literal")


def _merge_facts(old, new):
    # Repeated RPCs and the asynchronous native mailbox may coalesce before
    # the solver polls. Keep a bounded union of facts in the same coordinates.
    if not old or new["identity"] != old["identity"]:
        return new
    def merge_ranges(before, after, rotate=False):
        bounds = {row[0]: row for row in before}
        for index, lower, upper in after:
            if index in bounds:
                _, old_lower, old_upper = bounds[index]
                lower, upper = max(old_lower, lower), min(old_upper, upper)
                if lower <= upper and (lower, upper) != (old_lower, old_upper):
                    if rotate:
                        del bounds[index]
                    bounds[index] = [index, lower, upper]
            elif rotate or len(bounds) < MAX_SHARED_FACTS:
                if len(bounds) == MAX_SHARED_FACTS:
                    del bounds[next(iter(bounds))]
                bounds[index] = [index, lower, upper]
        return list(bounds.values())

    clauses = dict.fromkeys(tuple(pair) for pair in old["clauses"])
    for pair in new["clauses"]:
        if len(clauses) == MAX_SHARED_FACTS:
            break
        clauses[tuple(pair)] = None
    result = {"identity": new["identity"], "bounds": merge_ranges(old["bounds"], new["bounds"]),
              "clauses": [list(p) for p in clauses]}
    suggestions = merge_ranges(old.get("suggestions", []), new.get("suggestions", []), rotate=True)
    if suggestions:
        result["suggestions"] = suggestions
    return result


def _cooperative_task(value, max_payload):
    """Validate the private partition request before it enters the queue."""
    allowed = {"version", "task_id", "bounds", "cutoff", "settings", "hint_values", "stop_file", "strategy",
               "presolve_seed", "share_variable_bounds", "share_clauses", "export_trail", "accept_candidate", "accept_upper_bound"}
    if (not isinstance(value, dict) or set(value) - allowed
            or type(value.get("version")) is not int or value["version"] != 1):
        raise _RequestError("invalid_request", "Invalid cooperative task version or fields")
    task_id = value.get("task_id")
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", task_id):
        raise _RequestError("invalid_request", "Invalid cooperative task identity")
    bounds = value.get("bounds")
    if not isinstance(bounds, list) or any(
            not isinstance(bound, list) or len(bound) != 3
            or any(type(number) is not int for number in bound)
            or bound[0] < 0 or bound[1] > bound[2] for bound in bounds):
        raise _RequestError("invalid_request", "Cooperative bounds must contain variable/lower/upper triples")
    cutoff = value.get("cutoff")
    if cutoff is not None and type(cutoff) is not int:
        raise _RequestError("invalid_request", "Cooperative cutoff must be an integer")
    hint = value.get("hint_values")
    if hint is not None and (not isinstance(hint, list) or any(type(item) is not int for item in hint)):
        raise _RequestError("invalid_request", "Cooperative hint must contain integers")
    settings = _settings(value.get("settings", {}))
    if "presolve_seed" in settings:
        # Single-worker trial baselines use an ordinary run setting. Cooperative
        # tasks receive their common seed from their supervisor in the envelope.
        raise _RequestError("invalid_request", "A participant presolve_seed belongs in its task envelope")
    strategy = value.get("strategy")
    if strategy is not None and (not isinstance(strategy, str) or strategy not in LIVE_TASK_STRATEGIES):
        raise _RequestError("invalid_request", "Unknown native cooperation strategy")
    for field in ("share_variable_bounds", "share_clauses", "export_trail", "accept_candidate", "accept_upper_bound"):
        if field in value and type(value[field]) is not bool:
            raise _RequestError("invalid_request", f"{field} must be a boolean")
    if "presolve_seed" in value and (strategy not in LIVE_TASK_STRATEGIES or
            type(value["presolve_seed"]) is not int or not 0 <= value["presolve_seed"] <= INT_MAX):
        raise _RequestError("invalid_request", "presolve_seed must be a nonnegative CP-SAT seed on a live task")
    if value.get("export_trail") and strategy != "region":
        raise _RequestError("invalid_request", "Only region tasks can export a trail")
    if (value.get("share_variable_bounds") or value.get("share_clauses")) and strategy not in {"shared", "region"}:
        raise _RequestError("invalid_request", "Fact exchange requires a shared or region task")
    if strategy in LIVE_TASK_STRATEGIES and settings["backend"] != "cp_sat":
        raise _RequestError("invalid_request", "Live cooperation requires CP-SAT")
    if strategy in LIVE_TASK_STRATEGIES - {"region"} and (bounds or cutoff is not None):
        raise _RequestError("invalid_request", "Live cooperation requires the complete CP-SAT model")
    if settings.get("uniqueness"):
        raise _RequestError("invalid_request", "Cooperative tasks cannot run a local uniqueness check")
    copied = {**value, "settings": settings}
    copied.pop("stop_file", None)  # The worker owns its private process-control path.
    encoded = json.dumps(copied, allow_nan=False).encode("utf-8")
    if max_payload is not None and len(encoded) > max_payload:
        raise _RequestError("document_too_large", "Cooperative task exceeds the broker payload limit")
    return json.loads(encoded)


def parse_problem_json(text):
    def exact_number(token):
        # Zero is independent of its exponent. C++ accepts e.g. 0e999... even
        # when the exponent itself exceeds Decimal's representation range.
        coefficient = re.split("[eE]", token, maxsplit=1)[0]
        if all(character in "-0." for character in coefficient):
            return Decimal(0)
        try:
            return Decimal(token)
        except InvalidOperation:
            raise ValueError("JSON number is outside the supported range") from None

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    def nonfinite(value):
        raise ValueError("Non-finite JSON number")

    return json.loads(text, parse_float=exact_number, object_pairs_hook=unique, parse_constant=nonfinite)


def saved_upper_bound(solution):
    bound = solution.get("best_bound")
    if bound is None:
        return None
    # Compare the original JSON numbers before conversion to protocol metadata.
    if (type(bound) not in {int, Decimal} or not -sys.float_info.max <= bound <= sys.float_info.max
            or bound < solution["objective"]):
        raise ValueError("Saved upper bound must be finite and at least the objective")
    if isinstance(bound, Decimal):
        return int(bound) if bound == bound.to_integral_value() else float(bound)
    return bound


def _checked_output(original, saved, uniqueness=False, observed_versions=None):
    """The executable validates semantics; this checks its output boundary."""
    before, after = parse_problem_json(original), parse_problem_json(saved)
    if not isinstance(before, dict) or not isinstance(after, dict):
        raise ValueError("Expected problem JSON objects")
    if {k: v for k, v in before.items() if k != "solution"} != \
            {k: v for k, v in after.items() if k != "solution"}:
        raise ValueError("Solver output changed the submitted requirements")
    solution = after.get("solution")
    if not isinstance(solution, dict) or solution.get("status") not in {"optimal", "feasible"}:
        raise ValueError("Solver did not save a feasible or optimal solution")
    objective = solution.get("objective")
    if type(objective) is not int:
        raise ValueError("Saved objective must be an integer")
    horizon = after.get("simulation_duration")
    if type(horizon) is not int or horizon <= 0:
        raise ValueError("Saved problem has no valid horizon")
    events, resources = solution.get("event_timeline"), solution.get("resource_timeline")
    if not isinstance(events, dict) or events.get("simulation_duration") != horizon:
        raise ValueError("Saved event timeline has the wrong horizon")
    starts = events.get("starts")
    if not isinstance(starts, list) or len(starts) != horizon + 1 or any(
            not isinstance(row, list) or any(type(event) is not int for event in row) for row in starts):
        raise ValueError("Saved event timeline is malformed")
    if not isinstance(resources, dict) or resources.get("simulation_duration") != horizon:
        raise ValueError("Saved resource timeline has the wrong horizon")
    levels = resources.get("levels")
    if not isinstance(levels, dict) or any(
            not isinstance(row, list) or len(row) != horizon + 2 or any(type(level) is not int for level in row)
            for row in levels.values()):
        raise ValueError("Saved resource timeline is malformed")
    uniqueness_status = None
    if uniqueness or "uniqueness" in solution:
        report = solution.get("uniqueness")
        if (not isinstance(report, dict) or not isinstance(report.get("status"), str)
                or report["status"] not in UNIQUENESS):
            raise ValueError("Solver did not save the requested uniqueness report")
        uniqueness_status = report["status"]
    bound = saved_upper_bound(solution)
    backend, version = solution.get("backend"), solution.get("solver_version")
    if (observed_versions is not None and isinstance(backend, str) and backend in BACKENDS
            and isinstance(version, str) and 0 < len(version) <= 200 and version.isprintable()):
        observed_versions[backend] = version
    return solution["status"], objective, uniqueness_status, bound


def _active_seconds(job, now):
    return job.active_seconds + (max(0, now - job.active_since) if job.active_since is not None else 0)


def _active_at(job, instant, now):
    """Map the native monotonic publication time onto this job's active clock."""
    for start, end, active_before in reversed(job.active_periods):
        if instant >= start:
            return active_before + max(0, min(instant, end if end is not None else now) - start)
    return 0.0


def _improvement_age(job, now):
    if job.improvement_active_seconds is None:
        return None
    active = job.progress_active_end if job.progress_active_end is not None else _active_seconds(job, now)
    return round(max(0, active - job.improvement_active_seconds), 3)


def _live_progress(job, now=None):
    """Engine callbacks publish one small atomic snapshot of the primary search."""
    if job.settings["backend"] != "cp_sat" or job.folder is None:
        return {}
    try:
        with (Path(job.folder.name) / "progress.json").open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            return {}
        values = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(values, dict):
        return {}
    if now is None:
        now = time.monotonic()
    result = {}
    score = values.get("objective")
    if type(score) is int:
        result["best_score"] = score
        changed = values.get("last_improvement_monotonic")
        if type(changed) in {int, float} and 0 < changed <= sys.float_info.max:
            job.progress_objective = score
            job.improvement_monotonic = changed
            job.improvement_active_seconds = _active_at(job, changed, now)
            result["seconds_since_improvement"] = _improvement_age(job, now)
    bound = values.get("best_bound")
    if (type(bound) in {int, float} and -sys.float_info.max <= bound <= sys.float_info.max
            and ("best_score" not in result or bound >= score)):
        result["best_bound"] = bound
    return result


class SolveWorker:
    """Schedule bounded, session-local jobs; only the scheduler touches children."""

    def __init__(self, executable: Path, max_jobs=16, max_payload=None):
        if sys.platform != "linux":
            raise ValueError("The remote solver worker currently requires Linux")
        self.executable = Path(executable).expanduser().resolve()
        if not self.executable.is_file() or not os.access(self.executable, os.X_OK):
            raise ValueError(f"ORCAS executable is missing or not executable: {self.executable}")
        if type(max_jobs) is not int or max_jobs < 1:
            raise ValueError("max_jobs must be a positive integer")
        if max_payload is not None and (type(max_payload) is not int or max_payload < 1):
            raise ValueError("max_payload must be a positive integer")
        self.trial_capabilities = None
        self.trial_revision = None
        self.max_jobs = max_jobs
        self.max_payload = max_payload
        self.instance = uuid.uuid4().hex
        self._condition = threading.Condition(threading.RLock())
        self._jobs: dict[str, _Job] = {}
        self._active: str | None = None
        self._sequence = 0
        self._closed = False
        self._failure: str | None = None
        self._copies: dict[str, _SnapshotCopy] = {}
        self._delivered: dict[str, tuple[_Job, float]] = {}
        self._next_receipt_cleanup = 0.0
        self._observed_versions = {}
        self._exports = ThreadPoolExecutor(max_workers=1, thread_name_prefix="orcas-snapshot")
        self._export_lock = threading.Lock()
        self._export_child = None
        self._thread = threading.Thread(target=self._run, name="orcas-scheduler", daemon=True)
        self._thread.start()

    def _snapshot(self, job):
        now = time.monotonic()
        active = _active_seconds(job, now)
        result = {
            "job_id": job.job_id, "state": job.state,
            "name": job.name, "number": job.order, "filename": job.filename,
            "priority": job.priority, "held": job.held,
            "pid": job.process.pid if job.process is not None else None,
            "backend": job.settings["backend"], "settings": dict(job.settings),
            "elapsed_seconds": round(job.elapsed_seconds if job.elapsed_seconds is not None
                                     else now - job.submitted, 3),
            "active_seconds": round(active, 3),
            "phase": job.phase,
            "primary_available": job.primary is not None or job.result is not None,
        }
        if job.cooperative_task is not None:
            result["cooperative_task"] = True
            result["task_id"] = job.cooperative_task["task_id"]
            if job.cooperative_parent is not None:
                result["cooperative_parent"] = dict(job.cooperative_parent)
            live = job.cooperative_live or job.task_result
            if live and isinstance(live.get("sharing"), dict):
                result["sharing"] = dict(live["sharing"])
            if job.task_result is not None:
                result["task_status"] = job.task_result["status"]
        if job.keep_best_requested:
            result["keep_best_requested"] = True
        if job.stop_reason is not None:
            result["stop_reason"] = job.stop_reason
        if job.state not in TERMINAL and job.primary is None:
            result.update(_live_progress(job, now))
        elif job.settings["backend"] == "cp_sat" and job.objective is not None:
            result["best_score"] = job.objective
            if job.best_bound is not None:
                result["best_bound"] = job.best_bound
            if job.progress_objective == job.objective:
                age = _improvement_age(job, now)
                if age is not None:
                    result["seconds_since_improvement"] = age
        if job.state in TERMINAL:
            result.update(exit_code=job.exit_code, stdout=job.stdout, stderr=job.stderr)
            if job.message is not None:
                result["message"] = job.message
        if job.state in TERMINAL or job.primary is not None:
            result["outcome"] = job.outcome
            if job.objective is not None:
                result["objective"] = job.objective
            if job.uniqueness is not None:
                result["uniqueness"] = job.uniqueness
        if job.cooperative_task is not None and job.improvement_monotonic is not None:
            result["seconds_since_improvement_wall"] = max(0.0, now - job.improvement_monotonic)
        return result

    def _reply(self, **fields):
        return {"ok": True, "instance": self.instance, **fields}

    def handle(self, request: dict) -> dict:
        """Accept commands promptly; status reports the acknowledged process state."""
        try:
            with self._condition:
                if self._failure is not None:
                    raise _RequestError("worker_failed", self._failure)
                if self._closed:
                    raise _RequestError("closed", "The worker is shutting down")
                if not isinstance(request, dict):
                    raise _RequestError("invalid_request", "Request must be an object")
                op = request.get("op")
                if not isinstance(op, str) or op not in {
                        "ping", "list", "submit", "status", "result", "stop", "cancel", "ack", "pause", "resume", "priority", "snapshot", "cooperate"}:
                    raise _RequestError("invalid_request", "Unknown operation")
                fields = {"op", "trials"} if op == "ping" else {"op", "instance"}
                if op == "submit":
                    fields |= {"job_id", "problem_json", "settings", "priority", "filename", "cooperative_task", "cooperative_parent"}
                elif op == "ack":
                    fields.add("job_id")
                elif op == "snapshot":
                    fields |= {"job_id", "request_id"}
                elif op not in {"ping", "list"}:
                    fields |= {"job_id", "job"}
                if op == "priority":
                    fields.add("priority")
                if op == "cooperate":
                    fields |= {"after", "exchange"}
                if set(request) - fields:
                    raise _RequestError("invalid_request", "Request contains unsupported fields")
                if op == "ping":
                    if not isinstance(request.get("trials", False), bool):
                        raise _RequestError("invalid_request", "trials must be a boolean")
                    capabilities = {}
                    if request.get("trials"):
                        modes = self.trial_capabilities() if self.trial_capabilities else ()
                        capabilities.update(cooperative_modes=list(modes), trial_revision=self.trial_revision)
                    counts = {"running": 0, "queued": 0, "paused": 0, "held": 0}
                    for job in self._jobs.values():
                        if job.state in counts:
                            counts["held" if job.held and job.state != "running" else job.state] += 1
                    return self._reply(active_job=self._active, retained_jobs=len(self._jobs),
                                       max_jobs=self.max_jobs, keep_best=True, snapshot=True,
                                       cooperative=True, cooperative_live=True,
                                       **capabilities,
                                       hardware=_hardware(), job_counts=counts, backend_options=sorted(BACKENDS),
                                       observed_backend_versions=dict(self._observed_versions))
                if request.get("instance") != self.instance:
                    raise _RequestError("worker_restarted", "Worker instance differs; query the worker before submitting new work")
                if op == "list":
                    return self._reply(jobs=[self._snapshot(job) for job in sorted(
                        self._jobs.values(), key=lambda job: (-job.priority, job.order))])
                if op == "snapshot":
                    return self._copy_snapshot(request)
                if op in {"submit", "ack"}:
                    job_id = request.get("job_id")
                    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", job_id):
                        raise _RequestError("invalid_request", "job_id must contain 1-64 letters, digits, underscores or hyphens")
                    if op == "submit":
                        return self._submit(job_id, request)
                    job = self._jobs.get(job_id)
                    if job is not None:
                        if job.state not in TERMINAL:
                            raise _RequestError("job_running", "Final delivery cannot be acknowledged while work remains")
                        self._remember_delivery(job)
                        del self._jobs[job_id]
                    # Acknowledgement is idempotent. A short receipt lets another
                    # already attached client receive the same final outcome.
                    return self._reply(acknowledged=job_id)
                job = self._find_job(request)
                if op == "cooperate":
                    return self._cooperate(job, request)
                if op == "stop" and job.state not in TERMINAL:
                    if job.state == "cancelling":
                        raise _RequestError("job_cancelling", "Cancellation is already in progress")
                    if job.process is None:
                        raise _RequestError("job_not_started", "This job has not started a search yet")
                    self._request_keep_best(job)
                if op in {"pause", "resume", "priority"}:
                    if job.state in TERMINAL | {"cancelling"} or job.keep_best_requested:
                        raise _RequestError("job_finished", "This job is finished or stopping")
                    if op == "priority":
                        job.priority = _priority(request.get("priority"))
                    else:
                        job.held = op == "pause"
                        if job.process is None:
                            job.state = "paused" if job.held else "queued"
                if op == "cancel" and job.state not in TERMINAL:
                    job.state = "cancelling"
                    if job.process is None:
                        self._finish(job)
                self._condition.notify()
                reply = self._reply(job=self._snapshot(job))
                if op == "result" and job.task_result is not None:
                    reply["cooperative_result"] = job.task_result
                elif op == "result" and job.state == "succeeded":
                    reply["problem_json"] = job.result
                    reply["result_kind"] = "final"
                elif op == "result" and job.primary is not None:
                    reply["problem_json"] = job.primary
                    reply["result_kind"] = "primary"
                return reply
        except _RequestError as error:
            return {"ok": False, "instance": self.instance, "error": error.code, "message": error.message}

    def _find_job(self, request):
        if ("job_id" in request) == ("job" in request):
            raise _RequestError("invalid_request", "Specify one job name or number")
        if "job_id" in request:
            job_id = request["job_id"]
            if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", job_id):
                raise _RequestError("invalid_request", "Invalid internal job identity")
            job = self._jobs.get(job_id)
            if job is None and request["op"] in {"status", "result", "snapshot"}:
                now = time.monotonic()
                self._expire_deliveries(now)
                receipt = self._delivered.get(job_id)
                if receipt is not None:
                    job = receipt[0]
                    self._delivered[job_id] = (job, now)
        else:
            selector = request["job"]
            if (not isinstance(selector, str) or not selector or not selector.isprintable()
                    or len(selector) > 300):
                raise _RequestError("invalid_request", "Specify a job name or number from list")
            if re.fullmatch(r"[0-9]+", selector):
                number = int(selector)
                job = next((job for job in self._jobs.values() if job.order == number), None)
            else:
                job = next((job for job in self._jobs.values() if job.name == selector), None)
        if job is None:
            raise _RequestError("unknown_job", "Job is unknown or its final outcome was already delivered; use list")
        if job.cooperative_task is not None:
            job.cooperative_last_seen = time.monotonic()
        return job

    def _remember_delivery(self, job):
        now = time.monotonic()
        self._expire_deliveries(now)
        if job.job_id not in self._delivered and len(self._delivered) >= max(16, self.max_jobs):
            oldest = min(self._delivered, key=lambda key: self._delivered[key][1])
            del self._delivered[oldest]
        self._delivered[job.job_id] = (job, now)

    def _expire_deliveries(self, now):
        for job_id, (_, last_read) in list(self._delivered.items()):
            if now - last_read >= COPY_RETENTION_SECONDS:
                del self._delivered[job_id]

    def _copy_snapshot(self, request):
        token = request.get("request_id")
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", token):
            raise _RequestError("invalid_request", "A snapshot requires a request_id")
        now = time.monotonic()
        self._expire_copies(now)
        copy = self._copies.get(token)
        if copy is not None:
            if request.get("job_id") != copy.job["job_id"]:
                raise _RequestError("conflict", "This snapshot request belongs to another job")
        else:
            job = self._find_job(request)
            if len(self._copies) >= max(16, self.max_jobs):
                raise _RequestError("snapshot_busy", "Too many recent snapshot requests; retry shortly")
            published = job.result or job.primary
            if published is not None:
                future = Future()
                future.set_result(published)
            else:
                if job.state in TERMINAL or job.folder is None or job.settings["backend"] != "cp_sat":
                    raise _RequestError("snapshot_unavailable", "This job has no published schedule to copy yet")
                # Pin an immutable publication before ACK/cleanup or a newer
                # incumbent can replace it. Copy and replay off the scheduler lock.
                try:
                    fd = os.open(Path(job.folder.name) / "incumbent.json",
                                 os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
                except FileNotFoundError:
                    raise _RequestError("snapshot_unavailable", "No incumbent schedule has been published yet") from None
                except OSError as error:
                    raise _RequestError("snapshot_failed", str(error)) from None
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise _RequestError("snapshot_failed", "Incumbent publication is not a regular file")
                    candidate = os.fdopen(fd, "rb")
                except BaseException:
                    os.close(fd)
                    raise
                try:
                    future = self._exports.submit(self._export_snapshot, job.original, candidate)
                except BaseException:
                    candidate.close()
                    raise
            copy = _SnapshotCopy(self._snapshot(job), future, now)
            self._copies[token] = copy
        copy.last_poll = now
        reply = self._reply(request_id=token, job=copy.job, snapshot_state="pending")
        if copy.future.done():
            try:
                saved = copy.future.result()
            except _RequestError:
                raise
            except Exception as error:
                raise _RequestError("snapshot_failed", str(error)[:1000]) from None
            reply.update(snapshot_state="ready", problem_json=saved)
        return reply

    def _expire_copies(self, now):
        for token, copy in list(self._copies.items()):
            if copy.future.done() and now - copy.last_poll >= COPY_RETENTION_SECONDS:
                del self._copies[token]

    def _export_snapshot(self, original, candidate):
        with candidate, tempfile.TemporaryDirectory(prefix="orcas-export-") as directory:
            folder = Path(directory)
            source, pinned, output = folder / "original.json", folder / "candidate.json", folder / "answer.json"
            source.write_bytes(original.encode("utf-8"))
            with pinned.open("wb") as destination:
                shutil.copyfileobj(candidate, destination)
            with tempfile.TemporaryFile() as errors:
                with self._export_lock:
                    if self._closed:
                        raise ValueError("Worker is shutting down")
                    command = [sys.executable, "-I", str(Path(__file__).resolve()), "--run-export", str(os.getpid()),
                               self.executable, "--export-incumbent", source, pinned, output]
                    child = subprocess.Popen(command,
                                             cwd=folder, stdin=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL, stderr=errors, start_new_session=True)
                    self._export_child = child
                try:
                    code = child.wait()
                finally:
                    with self._export_lock:
                        self._export_child = None
                if code:
                    errors.seek(0)
                    raise ValueError(errors.read(1000).decode("utf-8", errors="replace").strip()
                                     or "Could not validate the incumbent schedule")
            if self.max_payload is not None and output.stat().st_size > self.max_payload:
                raise _RequestError("reply_too_large", "Snapshot exceeds the broker payload limit")
            saved = output.read_text(encoding="utf-8")
            outcome, _, uniqueness, _ = _checked_output(original, saved)
            if outcome != "feasible" or uniqueness is not None:
                raise ValueError("A live incumbent must be feasible and carry no uniqueness claim")
            return saved

    def _submit(self, job_id, request):
        filename = _filename(request.get("filename"))
        original = request.get("problem_json")
        if not isinstance(original, str):
            raise _RequestError("invalid_request", "problem_json must contain the original problem JSON text")
        try:
            encoded = original.encode("utf-8")
        except UnicodeError:
            raise _RequestError("invalid_request", "problem_json must be valid UTF-8 text") from None
        if self.max_payload is not None and len(encoded) > self.max_payload:
            raise _RequestError("document_too_large", f"Problem is {len(encoded)} bytes; "
                                f"the broker payload limit is {self.max_payload} bytes")
        settings = _settings(request.get("settings", {}))
        cooperative_task = None
        cooperative_parent = request.get("cooperative_parent")
        if "cooperative_task" in request:
            cooperative_task = _cooperative_task(request["cooperative_task"], self.max_payload)
            if settings != cooperative_task["settings"]:
                raise _RequestError("invalid_request", "Cooperative task and worker settings must match")
        if cooperative_parent is not None:
            if (cooperative_task is None or not isinstance(cooperative_parent, dict)
                    or set(cooperative_parent) != {"name", "number", "supervisor"}
                    or type(cooperative_parent["number"]) is not int or cooperative_parent["number"] < 1
                    or any(not isinstance(cooperative_parent[key], str) or not cooperative_parent[key]
                           or not cooperative_parent[key].isprintable() or len(cooperative_parent[key]) > 300
                           for key in ("name", "supervisor"))):
                raise _RequestError("invalid_request", "Invalid cooperative parent identity")
        priority = _priority(request.get("priority", 0))
        fingerprint = hashlib.sha256(encoded + b"\0" + json.dumps(
            {"settings": settings, "priority": priority, "filename": filename,
             "cooperative_task": cooperative_task, "cooperative_parent": cooperative_parent}, sort_keys=True).encode()).hexdigest()
        previous = self._jobs.get(job_id)
        if previous is not None:
            if previous.fingerprint != fingerprint:
                raise _RequestError("conflict", "This job_id already identifies a different submission")
            if previous.cooperative_task is not None:
                previous.cooperative_last_seen = time.monotonic()
            return self._reply(job=self._snapshot(previous))
        self._expire_deliveries(time.monotonic())
        if job_id in self._delivered:
            raise _RequestError("conflict", "This job_id was already delivered; new work needs a new job_id")
        if len(self._jobs) >= self.max_jobs:
            raise _RequestError("capacity", "Job capacity reached; finish or retrieve existing jobs before submitting more")
        self._sequence += 1
        name = f"{Path(filename).stem or filename}-{self._sequence:05d}"
        job = _Job(job_id, fingerprint, settings, original, priority, self._sequence, filename, name)
        job.cooperative_task = cooperative_task
        job.cooperative_parent = dict(cooperative_parent) if cooperative_parent is not None else None
        self._jobs[job_id] = job
        self._condition.notify()
        return self._reply(job=self._snapshot(job))

    @staticmethod
    def _signal(job, sig):
        try:
            os.killpg(job.process.pid, sig)
        except ProcessLookupError:
            # Exit can race any command. The scheduler will reap on its next pass.
            pass

    @staticmethod
    def _stopped(job):
        # Consume only stop notifications, never exit status needed by Popen.poll.
        # A group-stop notification acknowledges that all solver threads stopped.
        try:
            event = os.waitid(os.P_PID, job.process.pid, os.WSTOPPED | os.WNOHANG)
        except ChildProcessError:
            # An exit racing poll() leaves no stop notification to wait for.
            return False
        return event is not None and event.si_code == os.CLD_STOPPED

    @staticmethod
    def _drain(job):
        # Bound each pass so noisy solvers cannot starve commands or scheduling.
        for index, stream in enumerate((job.process.stdout, job.process.stderr)):
            if job.pipe_eof[index]:
                continue
            for _ in range(64):
                try:
                    block = os.read(stream.fileno(), 4096)
                except BlockingIOError:
                    break
                if not block:
                    job.pipe_eof[index] = True
                    stream.close()
                    break
                job.tails[index].extend(block)
                if len(job.tails[index]) > LOG_LIMIT:
                    del job.tails[index][:-LOG_LIMIT]

    def _deactivate(self, job):
        if job.active_since is not None:
            now = time.monotonic()
            job.active_periods[-1][1] = now
            job.active_seconds += max(0, now - job.active_since)
            job.active_since = None
        if self._active == job.job_id:
            self._active = None

    @staticmethod
    def _request_keep_best(job, reason=None):
        """Request normal native validation/delivery, without a kill deadline."""
        if job.keep_best_requested:
            return
        try:
            (Path(job.folder.name) / "stop").touch()
        except OSError as error:
            raise _RequestError("stop_failed", f"Could not request an orderly stop: {error}") from error
        job.keep_best_requested = True
        job.stop_reason = reason
        job.held = False

    def _check_time_limit(self, job, now):
        # This clock covers the entire native child, including uniqueness, while
        # queueing and acknowledged SIGSTOP intervals consume no budget. Keep the
        # native limit disabled: its elapsed clock would count paused time.
        limit = job.settings["time_limit"]
        if (limit and job.active_since is not None and not job.keep_best_requested
                and job.state != "cancelling" and _active_seconds(job, now) >= limit
                # Completion seen at the boundary wins over a timeout request.
                and job.process.poll() is None):
            self._request_keep_best(job, "time_limit")

    def _launch(self, job):
        try:
            job.folder = tempfile.TemporaryDirectory(prefix="orcas-solve-")
            job.model = Path(job.folder.name) / "problem.json"
            job.model.write_bytes(job.original.encode("utf-8"))
            # Keep the original inode alive until validation. Uniqueness saves
            # twice, and an unreferenced original inode could otherwise be reused
            # by its second atomic replacement and look like an unchanged file.
            job.original_fd = os.open(job.model, os.O_RDONLY | os.O_CLOEXEC)
            identity = os.fstat(job.original_fd)
            job.original_identity = (identity.st_dev, identity.st_ino)
            argv = [str(self.executable), str(job.model), "--backend", job.settings["backend"],
                    "--time-limit", "0", "--stop-file", "stop"]
            for key, flag in (("threads", "--threads"), ("seed", "--seed"), ("presolve_seed", "--presolve-seed")):
                if key in job.settings:
                    argv += [flag, str(job.settings[key])]
            if job.settings.get("uniqueness"):
                argv.append("--uniqueness")
            if job.settings["backend"] == "cp_sat":
                argv += ["--progress-file", "progress.json",
                         "--incumbent-file", "incumbent.json"]
            if job.cooperative_task is not None:
                task_path = Path(job.folder.name) / "task.json"
                native_task = {**job.cooperative_task,
                               "settings": {**job.settings, "time_limit": 0},
                               "stop_file": str(Path(job.folder.name) / "stop"),
                               "progress_file": str(Path(job.folder.name) / "progress.json"),
                               "incumbent_file": str(Path(job.folder.name) / "incumbent.json"),
                               "live_file": str(Path(job.folder.name) / "cooperative_live.json")}
                if job.cooperative_task.get("strategy") in {"shared", "cutoff", "region"}:
                    native_task["exchange_file"] = str(Path(job.folder.name) / "cooperative_exchange.json")
                    if job.cooperative_exchange is not None:
                        self._write_exchange(job, job.cooperative_exchange)
                task_path.write_text(json.dumps(native_task, allow_nan=False), encoding="utf-8")
                argv = [str(self.executable), "--cooperative-task", str(job.model),
                        str(task_path), str(Path(job.folder.name) / "task_result.json")]
            job.process = subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__).resolve()), "--run-child", str(os.getpid()), *argv],
                cwd=job.folder.name, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True,
            )
            for stream in (job.process.stdout, job.process.stderr):
                os.set_blocking(stream.fileno(), False)
        except Exception as error:
            if job.process is not None:
                raise  # The scheduler's failure cleanup must stop an owned child.
            self._finish(job, str(error))

    def _saved_output(self, job):
        # Inspect the opened file, not a pathname stat that can race the solver's
        # atomic replacements. The held original descriptor prevents inode reuse.
        with job.model.open("rb") as stream:
            identity = os.fstat(stream.fileno())
            if job.original_identity == (identity.st_dev, identity.st_ino):
                raise ValueError("ORCAS did not replace the input with a newly saved result")
            if self.max_payload is not None and identity.st_size > self.max_payload:
                raise ValueError(f"Saved result is {identity.st_size} bytes; "
                                 f"the broker payload limit is {self.max_payload} bytes")
            data = stream.read(-1 if self.max_payload is None else self.max_payload + 1)
            after = os.fstat(stream.fileno())
        if self.max_payload is not None and len(data) > self.max_payload:
            raise ValueError(f"Saved result exceeds the broker payload limit of {self.max_payload} bytes")
        if (identity.st_size, identity.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError("Saved result changed while being read")
        return data.decode("utf-8")

    def _capture_primary(self, job):
        if (job.cooperative_task is not None or job.primary is not None or not job.settings.get("uniqueness")
                or job.model is None or job.original_identity is None):
            return
        try:
            saved = self._saved_output(job)
            outcome, objective, uniqueness, bound = _checked_output(job.original, saved,
                                                                    observed_versions=self._observed_versions)
            if outcome != "optimal":
                return
        except Exception:
            # Missing, unchanged or incomplete files are not progress. Final
            # validation still reports a bad output explicitly when the child exits.
            return
        # Native ORCAS publishes its completed, validated optimum before starting
        # uniqueness. Cache that publication once; this is not an incumbent stream.
        now = time.monotonic()
        _live_progress(job, now)
        job.progress_active_end = _active_seconds(job, now)
        job.primary = saved
        job.outcome, job.objective, job.uniqueness, job.best_bound = outcome, objective, uniqueness, bound
        job.phase = "uniqueness"

    def _check_cooperative_output(self, job, result, live=False):
        allowed = {"version", "task_id", "status", "objective", "upper_bound", "values", "problem_json", "message",
                   "sharing", "revision", "candidate_revision", "improvement_monotonic",
                   "presolved_id", "presolved_values", "facts", "trail_bounds"}
        if (not isinstance(result, dict) or set(result) - allowed
                or type(result.get("version")) is not int or result["version"] != 1
                or result.get("task_id") != job.cooperative_task["task_id"]
                or result.get("status") not in {"optimal", "feasible", "infeasible", "unknown"}):
            raise ValueError("Cooperative result has an invalid identity, version or status")
        objective, upper = result.get("objective"), result.get("upper_bound")
        values, saved = result.get("values"), result.get("problem_json")
        if objective is not None and (type(objective) is not int or not -(1 << 63) <= objective < (1 << 63)):
            raise ValueError("Cooperative result has an invalid objective")
        if upper is not None and (type(upper) not in {int, float}
                                   or not -sys.float_info.max <= upper <= sys.float_info.max
                                   or objective is not None and upper < objective):
            raise ValueError("Cooperative result has an invalid upper bound")
        if values is not None and (not isinstance(values, list) or any(type(value) is not int for value in values)):
            raise ValueError("Cooperative result has invalid variable values")
        _check_presolved(result)
        if result.get("facts") is not None:
            _check_facts(result["facts"], job.cooperative_task)
        if "trail_bounds" in result:
            if not job.cooperative_task.get("export_trail"):
                raise ValueError("Unexpected trail for a task without trail exchange")
            _check_fact_bounds(result["trail_bounds"])
        if result.get("message") is not None and not isinstance(result["message"], str):
            raise ValueError("Cooperative result has an invalid message")
        sharing = result.get("sharing", {})
        if not isinstance(sharing, dict):
            raise ValueError("Cooperative result has invalid sharing counters")
        for key, value in sharing.items():
            if key in {"last_rejection", "last_candidate_action"}:
                valid = isinstance(value, str) and len(value) <= 2000
            elif key == "candidate_receipts":
                valid = isinstance(value, list) and len(value) <= 64 and all(
                    isinstance(row, list) and len(row) == 2 and _wire_int(row[0])
                    and isinstance(row[1], str) and 0 < len(row[1]) <= 128 for row in value)
            elif key == "last_candidate_score":
                valid = value is None or _wire_int(value)
            else:
                valid = isinstance(key, str) and type(value) is int and value >= 0
            if not valid:
                raise ValueError("Cooperative result has invalid sharing counters")
        if live:
            if type(result.get("revision")) is not int or result["revision"] < 1:
                raise ValueError("Cooperative live result has an invalid revision")
            candidate_revision = result.get("candidate_revision", result["revision"])
            if type(candidate_revision) is not int or not 0 <= candidate_revision <= result["revision"]:
                raise ValueError("Cooperative live result has an invalid candidate revision")
            changed = result.get("improvement_monotonic")
            if changed is not None and (type(changed) not in {int, float} or not 0 < changed <= sys.float_info.max):
                raise ValueError("Cooperative live result has an invalid improvement timestamp")
        if result["status"] in {"optimal", "feasible"}:
            if not isinstance(saved, str) or objective is None or values is None:
                raise ValueError("Cooperative candidate is incomplete")
            outcome, checked_objective, uniqueness, _ = _checked_output(
                job.original, saved, observed_versions=self._observed_versions)
            if outcome != "feasible" or checked_objective != objective or uniqueness not in {None, "not_checked"}:
                raise ValueError("Cooperative candidate makes an invalid global claim")
            if result["status"] == "optimal" and upper != objective:
                raise ValueError("Cooperative local optimum has inconsistent bounds")
        elif any(value is not None for value in (objective, values, saved)):
            raise ValueError("Cooperative result unexpectedly contains a candidate")
        return result

    def _cooperative_output(self, job):
        return self._check_cooperative_output(job, self._cooperative_file(job, "task_result.json"))

    def _cooperative_file(self, job, name):
        with (Path(job.folder.name) / name).open("rb") as stream:
            data = stream.read(-1 if self.max_payload is None else self.max_payload + 1)
        if self.max_payload is not None and len(data) > self.max_payload:
            raise ValueError("Cooperative message exceeds the broker payload limit")
        return json.loads(data)

    @staticmethod
    def _write_exchange(job, exchange):
        path = Path(job.folder.name) / "cooperative_exchange.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(exchange, allow_nan=False, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, path)

    def _cooperate(self, job, request):
        """Exchange monotone global discoveries without restarting a native solve."""
        if job.cooperative_task is None or job.cooperative_task.get("strategy") not in LIVE_TASK_STRATEGIES:
            raise _RequestError("invalid_request", "Live exchange requires a continuous CP-SAT participant")
        after = request.get("after", 0)
        if type(after) is not int or after < 0:
            raise _RequestError("invalid_request", "after must be a nonnegative revision")
        try:
            if "exchange" in request:
                if job.cooperative_task["strategy"] == "portfolio":
                    raise ValueError("Portfolio control runs do not import discoveries")
                delta = request["exchange"]
                if (not isinstance(delta, dict)
                        or set(delta) - {"version", "revision", "objective", "upper_bound", "values",
                                         "presolved_id", "presolved_values", "facts"}
                        or type(delta.get("version")) is not int or delta["version"] != 1
                        or type(delta.get("revision")) is not int or delta["revision"] < 1):
                    raise ValueError("Invalid cooperative exchange identity or fields")
                objective, values, upper = delta.get("objective"), delta.get("values"), delta.get("upper_bound")
                task = job.cooperative_task
                _check_presolved(delta)
                facts = delta.get("facts")
                if facts is not None:
                    _check_facts(facts, task)
                if objective is not None and not task.get("accept_candidate", True):
                    raise ValueError("Candidate imports are disabled for this task")
                if upper is not None and (not task.get("accept_upper_bound", True) or task["strategy"] == "cutoff"):
                    raise ValueError("Proof-bound imports are disabled for this task")
                if upper is None and objective is None and facts is None:
                    raise ValueError("Exchange contains no useful discovery")
                if objective is not None and (type(objective) is not int or abs(objective) > 9007199254740991):
                    raise ValueError("Exchange objective must be an exact integer")
                if ((objective is None) != (values is None)
                        or values is not None and (not isinstance(values, list)
                            or any(type(value) is not int or abs(value) > 9007199254740991 for value in values))):
                    raise ValueError("Exchange candidate must contain objective and exact variable values")
                if upper is not None and (type(upper) not in {int, float} or not -sys.float_info.max <= upper <= sys.float_info.max):
                    raise ValueError("Exchange upper bound must be finite")
                previous = job.cooperative_exchange or {"version": 1, "revision": 0,
                                                         "objective": None, "values": None, "upper_bound": None}
                if delta["revision"] > previous["revision"]:
                    merged = dict(previous)
                    merged["revision"] = delta["revision"]
                    upgrade = (objective is not None and objective == merged["objective"] and
                               values == merged["values"] and delta.get("presolved_id") and
                               not merged.get("presolved_id"))
                    if objective is not None and (merged["objective"] is None or objective > merged["objective"] or upgrade):
                        merged.update(objective=objective, values=values)
                        for key in ("presolved_id", "presolved_values"):
                            if delta.get(key) is None:
                                merged.pop(key, None)
                            else:
                                merged[key] = delta[key]
                    if facts is not None:
                        merged["facts"] = _merge_facts(previous.get("facts"), facts)
                    if upper is not None and (merged["upper_bound"] is None or upper < merged["upper_bound"]):
                        merged["upper_bound"] = upper
                    if (merged["objective"] is not None and merged["upper_bound"] is not None
                            and merged["upper_bound"] < merged["objective"]):
                        raise ValueError("Exchange bound contradicts its validated incumbent")
                    encoded = json.dumps(merged, allow_nan=False).encode("utf-8")
                    if self.max_payload is not None and len(encoded) > self.max_payload:
                        raise ValueError("Exchange exceeds the broker payload limit")
                    if job.folder is not None and job.state not in TERMINAL:
                        self._write_exchange(job, merged)
                    job.cooperative_exchange = merged
            if job.folder is not None:
                path = Path(job.folder.name) / "cooperative_live.json"
                try:
                    info = path.stat()
                except FileNotFoundError:
                    info = None
                if info is not None:
                    identity = (info.st_ino, info.st_mtime_ns, info.st_size)
                    if identity != job.cooperative_live_identity:
                        latest = self._check_cooperative_output(job, self._cooperative_file(job, path.name), live=True)
                        if job.cooperative_live is None or latest["revision"] > job.cooperative_live["revision"]:
                            job.cooperative_live = latest
                        job.cooperative_live_identity = identity
            reply = self._reply(job=self._snapshot(job))
            if job.cooperative_live is not None and job.cooperative_live["revision"] > after:
                live = dict(job.cooperative_live)
                changed = live.pop("improvement_monotonic", None)
                if changed is not None:
                    now = time.monotonic()
                    active = job.progress_active_end if job.progress_active_end is not None else _active_seconds(job, now)
                    live["seconds_since_improvement"] = max(0.0, active - _active_at(job, changed, now))
                    live["seconds_since_improvement_wall"] = max(0.0, now - changed)
                if live["status"] != "optimal" and live.get("candidate_revision", live["revision"]) <= after:
                    live.update(objective=None, values=None, problem_json=None)
                    live.pop("presolved_id", None)
                    live.pop("presolved_values", None)
                    if live["status"] == "feasible":
                        live["status"] = "unknown"
                reply["cooperative_live"] = live
            return reply
        except (OSError, ValueError, TypeError, RecursionError) as error:
            raise _RequestError("cooperation_failed", str(error)) from error

    def _finish(self, job, error=None):
        cancelled = job.state == "cancelling"
        self._deactivate(job)
        _live_progress(job)
        if job.progress_active_end is None:
            job.progress_active_end = job.active_seconds
        self._capture_primary(job)
        saved, outcome, objective, uniqueness, bound = None, None, None, None, None
        job.exit_code = job.process.returncode if job.process is not None else None
        job.stdout, job.stderr = (tail.decode("utf-8", errors="replace") for tail in job.tails)
        if not cancelled:
            try:
                if error is not None:
                    raise RuntimeError(error)
                if job.cooperative_task is not None:
                    if job.exit_code != 0:
                        raise ValueError("ORCAS cooperative task did not complete successfully")
                    job.task_result = self._cooperative_output(job)
                    saved = job.task_result.get("problem_json")
                    outcome = "feasible" if saved is not None else job.task_result["status"]
                    objective = job.task_result.get("objective")
                    bound = job.task_result.get("upper_bound")
                elif job.exit_code != 0:
                    match = re.search(r"^Status:\s*(optimal|feasible|infeasible|unbounded|unknown|invalid_model|error)\s*$",
                                      job.stderr, re.MULTILINE)
                    outcome = match.group(1) if match else "error"
                    error = "ORCAS did not return a validated result"
                    if job.keep_best_requested and outcome == "unknown":
                        reason = "Time limit reached" if job.stop_reason == "time_limit" else "Stopped"
                        error = f"{reason} before a feasible schedule was available; no result was saved."
                    elif any(f"Error: unknown option: {flag}" in job.stderr
                             for flag in ("--progress-file", "--incumbent-file", "--stop-file")):
                        error = "The worker's bin/orcas is older than remote_worker.py; rebuild bin/orcas on the worker."
                else:
                    saved = self._saved_output(job)
                    outcome, objective, uniqueness, bound = _checked_output(
                        job.original, saved, job.settings.get("uniqueness", False), self._observed_versions)
            except Exception as failure:
                saved, outcome, error = None, "error", str(failure)
                job.task_result = None
        completed = saved is not None or job.task_result is not None
        job.state = "cancelled" if cancelled else ("succeeded" if completed and error is None else "failed")
        job.phase = None
        job.result = saved if job.state == "succeeded" else None
        if job.state == "succeeded" or job.primary is None:
            job.outcome = outcome if not cancelled else None
            job.objective = objective if job.state == "succeeded" else None
            job.best_bound = bound if job.state == "succeeded" else None
            job.uniqueness = uniqueness if job.state == "succeeded" else None
        if job.state == "succeeded":
            job.primary = None  # The final result supersedes this extra copy.
        job.message = error
        job.elapsed_seconds = time.monotonic() - job.submitted
        if job.original_fd is not None:
            os.close(job.original_fd)
            job.original_fd = None
        if job.process is not None:
            for stream in (job.process.stdout, job.process.stderr):
                stream.close()
        job.process = None
        job.original = ""
        job.tails = []
        if job.folder is not None:
            job.folder.cleanup()
            job.folder = None

    def _poll(self):
        now = time.monotonic()
        if (self._copies or self._delivered) and now >= self._next_receipt_cleanup:
            self._expire_copies(now)
            self._expire_deliveries(now)
            self._next_receipt_cleanup = now + 1
        for job in self._jobs.values():
            if (job.cooperative_task is not None and job.state not in TERMINAL | {"cancelling"}
                    and not job.keep_best_requested
                    and now - job.cooperative_last_seen >= COOPERATIVE_LEASE_SECONDS):
                # An absent coordinator must not leave a paused process in RAM
                # forever. Existing graceful finalization preserves any answer;
                # unstarted work can be cancelled without launching a process.
                if job.process is None:
                    job.state = "cancelling"
                    self._finish(job)
                else:
                    self._request_keep_best(job)
            if job.process is None:
                continue
            self._drain(job)
            if (job.settings.get("uniqueness") and job.primary is None
                    and now >= job.primary_check_at):
                job.primary_check_at = now + PRIMARY_POLL_SECONDS
                self._capture_primary(job)
            if job.process.poll() is not None:
                self._deactivate(job)
                if job.exit_seen is None:
                    job.exit_seen = now
                if all(job.pipe_eof):
                    self._finish(job)
                elif now - job.exit_seen >= 5:
                    self._finish(job, "Solver output pipes did not close")
                continue
            if job.state == "cancelling":
                if job.cancel_deadline is None:
                    # A stopped child must never be resumed merely to terminate it.
                    # Running children get the existing short graceful shutdown.
                    running = self._active == job.job_id and not job.stop_requested
                    self._signal(job, signal.SIGTERM if running else signal.SIGKILL)
                    job.cancel_deadline = now + (1 if running else 0)
                elif now >= job.cancel_deadline:
                    self._signal(job, signal.SIGKILL)
                continue
            if not job.ready or job.stop_requested:
                if self._stopped(job):
                    job.ready = True
                    job.stop_requested = False
                    self._deactivate(job)
                    job.state = "paused"
            self._check_time_limit(job, time.monotonic())

    def _schedule(self):
        eligible = [job for job in self._jobs.values()
                    if job.state in {"queued", "running", "paused"} and not job.held]
        # A stopped search may need a short turn on the single solver slot to
        # write and validate its incumbent, even if it was previously preempted.
        candidate = min(eligible, key=lambda job: (not job.keep_best_requested, -job.priority, job.order), default=None)
        if self._active is not None:
            active = self._jobs[self._active]
            if active.state == "cancelling" or active.stop_requested:
                return
            if active.held or (candidate is not None and not active.keep_best_requested
                               and (candidate.keep_best_requested or candidate.priority > active.priority)):
                self._signal(active, signal.SIGSTOP)
                active.stop_requested = True
            return
        if candidate is None:
            return
        if candidate.process is None:
            # Wait for any bootstrap to acknowledge its initial stop first.
            if not any(job.process is not None and not job.ready for job in self._jobs.values()):
                self._launch(candidate)
        elif candidate.ready and candidate.process.returncode is None:
            self._signal(candidate, signal.SIGCONT)
            candidate.state = "running"
            if candidate.phase is None:
                candidate.phase = "solving"
            candidate.active_since = time.monotonic()
            candidate.active_periods.append([candidate.active_since, None, candidate.active_seconds])
            self._active = candidate.job_id

    def _run(self):
        try:
            with self._condition:
                while True:
                    self._poll()
                    if self._closed:
                        if all(job.state in TERMINAL for job in self._jobs.values()):
                            return
                    else:
                        self._schedule()
                    self._condition.wait(timeout=0.01)
        except Exception as failure:
            # A broken scheduler must not leave an unseen solver running or start
            # another one. Report a sticky failure and clean up every owned child.
            with self._condition:
                self._failure = f"Solver scheduler failed: {failure}"
                self._closed = True
                for job in self._jobs.values():
                    if job.process is not None:
                        try:
                            self._signal(job, signal.SIGKILL)
                            job.process.wait(timeout=5)
                        except Exception as cleanup_error:
                            self._failure += f"; could not stop {job.job_id}: {cleanup_error}"
                            # Retain ownership when cleanup cannot confirm exit.
                            continue
                    if job.state not in TERMINAL:
                        try:
                            self._finish(job, self._failure)
                        except Exception as cleanup_error:
                            self._failure += f"; could not release {job.job_id}: {cleanup_error}"

    def close(self):
        with self._condition:
            self._closed = True
            for job in self._jobs.values():
                if job.state not in TERMINAL:
                    job.state = "cancelling"
                    if job.process is None:
                        self._finish(job)
            self._condition.notify()
        self._thread.join(timeout=10)
        with self._export_lock:
            if self._export_child is not None:
                self._export_child.kill()
        self._exports.shutdown(wait=True)
        self._copies.clear()
        self._delivered.clear()
        if self._thread.is_alive():
            raise RuntimeError("Solver worker did not finish shutdown")
        # Retry any child cleanup that a failed scheduler could not complete.
        # Its thread has exited, so these process operations have a single owner.
        with self._condition:
            for job in self._jobs.values():
                if job.process is not None:
                    try:
                        self._signal(job, signal.SIGKILL)
                        job.process.wait(timeout=5)
                    except Exception as failure:
                        raise RuntimeError(f"Could not stop solver {job.job_id}: {failure}") from failure
                    self._finish(job, self._failure)


def _run_child():
    # Set the parent-death signal in a fresh, single-threaded process, never in
    # preexec_fn of the threaded worker. Check the parent again to close the race.
    import ctypes

    expected_parent = int(sys.argv[2])
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "Could not set solver parent-death signal")
    if os.getppid() != expected_parent:
        raise SystemExit("Solver worker exited before the child started")
    # Only solver jobs join the pausable queue. Exports run independently so a
    # held solver never needs to wake up to validate and deliver its incumbent.
    if sys.argv[1] == "--run-child":
        os.kill(os.getpid(), signal.SIGSTOP)
    os.execv(sys.argv[3], sys.argv[3:])


if __name__ == "__main__":
    if len(sys.argv) < 5 or sys.argv[1] not in {"--run-child", "--run-export"}:
        raise SystemExit("Use orcas-remote worker to run the remote solver worker")
    _run_child()
