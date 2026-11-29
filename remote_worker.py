"""In-memory ORCAS priority queue with one running solver and live pause/resume."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid


BACKENDS = {"cp_sat", "cbc", "highs", "glpk", "scip"}
TERMINAL = {"succeeded", "failed", "cancelled"}
UNIQUENESS = {"unique", "multiple", "undetermined", "not_checked", "error"}
LOG_LIMIT = 8192
PRIMARY_POLL_SECONDS = 0.1
INT_MAX = 2147483647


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
    process: subprocess.Popen | None = None
    ready: bool = False
    stop_requested: bool = False
    keep_best_requested: bool = False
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


def _priority(value):
    if type(value) is not int or not 0 <= value <= INT_MAX:
        raise _RequestError("invalid_request", f"priority must be an integer from 0 to {INT_MAX}")
    return value


def _settings(value):
    if not isinstance(value, dict) or set(value) - {"backend", "threads", "time_limit", "seed", "uniqueness"}:
        raise _RequestError("invalid_request", "settings accepts backend, threads, time_limit, seed and uniqueness")
    backend = value.get("backend", "cp_sat")
    if not isinstance(backend, str) or backend not in BACKENDS:
        raise _RequestError("invalid_request", "Unknown solver backend")
    result = {"backend": backend, "time_limit": 0}
    for name in ("threads", "time_limit", "seed"):
        if name in value:
            number = value[name]
            if type(number) is not int or not 0 <= number <= INT_MAX:
                raise _RequestError("invalid_request", f"{name} must be an integer from 0 to {INT_MAX}")
            result[name] = number
    if result["time_limit"] != 0:
        raise _RequestError("invalid_request", "Remote pause/resume requires time_limit=0; use cancel to stop a job")
    if backend in {"cbc", "glpk"} and result.get("threads", 0) > 0:
        raise _RequestError("invalid_request", f"{backend} does not support a threads override")
    if backend != "cp_sat" and "seed" in result:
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


def _checked_output(original, saved, uniqueness=False):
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
    return solution["status"], objective, uniqueness_status, saved_upper_bound(solution)


def _live_progress(job):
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
    result = {}
    score = values.get("objective")
    if type(score) is int:
        result["best_score"] = score
        changed = values.get("last_improvement_at")
        if type(changed) in {int, float} and 0 < changed <= sys.float_info.max:
            result["seconds_since_improvement"] = round(max(0, time.time() - changed), 3)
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
        self.max_jobs = max_jobs
        self.max_payload = max_payload
        self.instance = uuid.uuid4().hex
        self._condition = threading.Condition(threading.RLock())
        self._jobs: dict[str, _Job] = {}
        self._active: str | None = None
        self._sequence = 0
        self._closed = False
        self._failure: str | None = None
        self._thread = threading.Thread(target=self._run, name="orcas-scheduler", daemon=True)
        self._thread.start()

    def _snapshot(self, job):
        now = time.monotonic()
        active = job.active_seconds + (now - job.active_since if job.active_since is not None else 0)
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
        if job.keep_best_requested:
            result["keep_best_requested"] = True
        if job.state not in TERMINAL and job.primary is None:
            result.update(_live_progress(job))
        elif job.settings["backend"] == "cp_sat" and job.objective is not None:
            result["best_score"] = job.objective
            if job.best_bound is not None:
                result["best_bound"] = job.best_bound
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
                        "ping", "list", "submit", "status", "result", "stop", "cancel", "ack", "pause", "resume", "priority"}:
                    raise _RequestError("invalid_request", "Unknown operation")
                fields = {"op"} if op == "ping" else {"op", "instance"}
                if op == "submit":
                    fields |= {"job_id", "problem_json", "settings", "priority", "filename"}
                elif op == "ack":
                    fields.add("job_id")
                elif op not in {"ping", "list"}:
                    fields |= {"job_id", "job"}
                if op == "priority":
                    fields.add("priority")
                if set(request) - fields:
                    raise _RequestError("invalid_request", "Request contains unsupported fields")
                if op == "ping":
                    return self._reply(active_job=self._active, retained_jobs=len(self._jobs),
                                       max_jobs=self.max_jobs, keep_best=True)
                if request.get("instance") != self.instance:
                    raise _RequestError("worker_restarted", "Worker instance differs; query the worker before submitting new work")
                if op == "list":
                    return self._reply(jobs=[self._snapshot(job) for job in sorted(
                        self._jobs.values(), key=lambda job: (-job.priority, job.order))])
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
                        del self._jobs[job_id]
                    # Retrying a lost acknowledgement does not need a retained
                    # receipt; the instance and exact ID prevent deleting another job.
                    return self._reply(acknowledged=job_id)
                job = self._find_job(request)
                if op == "stop" and job.state not in TERMINAL:
                    if job.settings["backend"] != "cp_sat":
                        raise _RequestError("unsupported_backend", "Stopping with the best schedule requires CP-SAT")
                    if job.state == "cancelling":
                        raise _RequestError("job_cancelling", "Cancellation is already in progress")
                    if job.process is None:
                        raise _RequestError("job_not_started", "This job has not started a search yet")
                    if not job.keep_best_requested:
                        try:
                            (Path(job.folder.name) / "stop").touch()
                        except OSError as error:
                            raise _RequestError("stop_failed", f"Could not request an orderly stop: {error}") from error
                        job.keep_best_requested = True
                        job.held = False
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
                if op == "result" and job.state == "succeeded":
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
        return job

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
        priority = _priority(request.get("priority", 0))
        fingerprint = hashlib.sha256(encoded + b"\0" + json.dumps(
            {"settings": settings, "priority": priority, "filename": filename}, sort_keys=True).encode()).hexdigest()
        previous = self._jobs.get(job_id)
        if previous is not None:
            if previous.fingerprint != fingerprint:
                raise _RequestError("conflict", "This job_id already identifies a different submission")
            return self._reply(job=self._snapshot(previous))
        if len(self._jobs) >= self.max_jobs:
            raise _RequestError("capacity", "Job capacity reached; finish or retrieve existing jobs before submitting more")
        self._sequence += 1
        name = f"{Path(filename).stem or filename}-{self._sequence:05d}"
        job = _Job(job_id, fingerprint, settings, original, priority, self._sequence, filename, name)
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
            job.active_seconds += time.monotonic() - job.active_since
            job.active_since = None
        if self._active == job.job_id:
            self._active = None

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
            argv = [str(self.executable), str(job.model), "--backend", job.settings["backend"], "--time-limit", "0"]
            for key, flag in (("threads", "--threads"), ("seed", "--seed")):
                if key in job.settings:
                    argv += [flag, str(job.settings[key])]
            if job.settings.get("uniqueness"):
                argv.append("--uniqueness")
            if job.settings["backend"] == "cp_sat":
                argv += ["--progress-file", "progress.json", "--stop-file", "stop"]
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
        if (job.primary is not None or not job.settings.get("uniqueness")
                or job.model is None or job.original_identity is None):
            return
        try:
            saved = self._saved_output(job)
            outcome, objective, uniqueness, bound = _checked_output(job.original, saved)
            if outcome != "optimal":
                return
        except Exception:
            # Missing, unchanged or incomplete files are not progress. Final
            # validation still reports a bad output explicitly when the child exits.
            return
        # Native ORCAS publishes its completed, validated optimum before starting
        # uniqueness. Cache that publication once; this is not an incumbent stream.
        job.primary = saved
        job.outcome, job.objective, job.uniqueness, job.best_bound = outcome, objective, uniqueness, bound
        job.phase = "uniqueness"

    def _finish(self, job, error=None):
        cancelled = job.state == "cancelling"
        self._deactivate(job)
        self._capture_primary(job)
        saved, outcome, objective, uniqueness, bound = None, None, None, None, None
        job.exit_code = job.process.returncode if job.process is not None else None
        job.stdout, job.stderr = (tail.decode("utf-8", errors="replace") for tail in job.tails)
        if not cancelled:
            try:
                if error is not None:
                    raise RuntimeError(error)
                if job.exit_code != 0:
                    match = re.search(r"^Status:\s*(optimal|feasible|infeasible|unbounded|unknown|invalid_model|error)\s*$",
                                      job.stderr, re.MULTILINE)
                    outcome = match.group(1) if match else "error"
                    error = "ORCAS did not return a validated result"
                    if job.keep_best_requested and outcome == "unknown":
                        error = "Stopped before a feasible schedule was available; no result was saved."
                    elif "Error: unknown option: --progress-file" in job.stderr:
                        error = "The worker's bin/orcas is older than remote_worker.py; rebuild bin/orcas on the worker."
                else:
                    saved = self._saved_output(job)
                    outcome, objective, uniqueness, bound = _checked_output(
                        job.original, saved, job.settings.get("uniqueness", False))
            except Exception as failure:
                saved, outcome, error = None, "error", str(failure)
        job.state = "cancelled" if cancelled else ("succeeded" if saved is not None and error is None else "failed")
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
        for job in self._jobs.values():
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
    # The parent will observe this stop before allowing the solver to execute.
    # Parent-death protection is therefore already installed for every paused job.
    os.kill(os.getpid(), signal.SIGSTOP)
    os.execv(sys.argv[3], sys.argv[3:])


if __name__ == "__main__":
    if len(sys.argv) < 5 or sys.argv[1] != "--run-child":
        raise SystemExit("Use remote.py to run the remote solver worker")
    _run_child()
