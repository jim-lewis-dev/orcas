"""One live ORCAS solve with session-local job records; no transport dependency."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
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
LOG_LIMIT = 8192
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
    state: str = "running"
    started: float = field(default_factory=time.monotonic)
    elapsed_seconds: float | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    process: subprocess.Popen | None = None
    result: str | None = None
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    outcome: str | None = None
    objective: int | None = None
    message: str | None = None


def _settings(value):
    if not isinstance(value, dict) or set(value) - {"backend", "threads", "time_limit", "seed"}:
        raise _RequestError("invalid_request", "settings accepts backend, threads, time_limit and seed")
    backend = value.get("backend", "cp_sat")
    if not isinstance(backend, str) or backend not in BACKENDS:
        raise _RequestError("invalid_request", "Unknown solver backend")
    result = {"backend": backend, "time_limit": 0}
    if backend in {"cp_sat", "scip", "highs"}:
        result["threads"] = 1
    for name in ("threads", "time_limit", "seed"):
        if name in value:
            number = value[name]
            if type(number) is not int or not 0 <= number <= INT_MAX:
                raise _RequestError("invalid_request", f"{name} must be an integer from 0 to {INT_MAX}")
            result[name] = number
    if backend in {"cbc", "glpk"} and result.get("threads", 0) > 0:
        raise _RequestError("invalid_request", f"{backend} does not support a threads override")
    if backend != "cp_sat" and "seed" in result:
        raise _RequestError("invalid_request", "Only cp_sat supports an explicit seed")
    return result


def _strict_json(text):
    def exact_number(token):
        # Zero is independent of its exponent. C++ accepts e.g. 0e999... even
        # when the exponent itself exceeds Decimal's representation range.
        coefficient = re.split("[eE]", token, maxsplit=1)[0]
        if all(character in "-0." for character in coefficient):
            return Decimal(0)
        return Decimal(token)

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


def _checked_output(original, saved):
    """The executable validates semantics; this checks its output boundary."""
    before, after = _strict_json(original), _strict_json(saved)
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
    return solution["status"], objective


class SingleSolveWorker:
    """Accept one active solve; retain bounded results until explicitly forgotten."""

    def __init__(self, executable: Path, max_jobs=16, max_document_bytes=1024 * 1024):
        if sys.platform != "linux":
            raise ValueError("The remote solver worker currently requires Linux")
        self.executable = Path(executable).expanduser().resolve()
        if not self.executable.is_file() or not os.access(self.executable, os.X_OK):
            raise ValueError(f"ORCAS executable is missing or not executable: {self.executable}")
        for name, value in (("max_jobs", max_jobs), ("max_document_bytes", max_document_bytes)):
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        self.max_jobs = max_jobs
        self.max_document_bytes = max_document_bytes
        self.instance = uuid.uuid4().hex
        self._lock = threading.RLock()
        self._jobs: dict[str, _Job] = {}
        self._active: str | None = None
        self._closed = False

    def _snapshot(self, job):
        result = {
            "job_id": job.job_id, "state": job.state,
            "backend": job.settings["backend"], "settings": dict(job.settings),
            "elapsed_seconds": round(job.elapsed_seconds if job.elapsed_seconds is not None
                                     else time.monotonic() - job.started, 3),
        }
        if job.state in TERMINAL:
            result.update(exit_code=job.exit_code, stdout=job.stdout, stderr=job.stderr,
                          outcome=job.outcome)
            if job.objective is not None:
                result["objective"] = job.objective
            if job.message is not None:
                result["message"] = job.message
        return result

    def _reply(self, **fields):
        return {"ok": True, "instance": self.instance, **fields}

    def handle(self, request: dict) -> dict:
        """Handle an application request without waiting for solver completion."""
        try:
            with self._lock:
                if self._closed:
                    raise _RequestError("closed", "The worker is shutting down")
                if not isinstance(request, dict):
                    raise _RequestError("invalid_request", "Request must be an object")
                op = request.get("op")
                if not isinstance(op, str) or op not in {"ping", "submit", "status", "result", "cancel", "forget"}:
                    raise _RequestError("invalid_request", "Unknown operation")
                fields = {"op"} if op == "ping" else {"op", "instance", "job_id"}
                if op == "submit":
                    fields |= {"problem_json", "settings"}
                if set(request) - fields:
                    raise _RequestError("invalid_request", "Request contains unsupported fields")
                if op == "ping":
                    return self._reply(active_job=self._active, retained_jobs=len(self._jobs), max_jobs=self.max_jobs)
                if request.get("instance") != self.instance:
                    raise _RequestError("worker_restarted", "Worker instance differs; query the worker before submitting new work")
                job_id = request.get("job_id")
                if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", job_id):
                    raise _RequestError("invalid_request", "job_id must contain 1-64 letters, digits, underscores or hyphens")
                if op == "submit":
                    return self._submit(job_id, request)
                job = self._jobs.get(job_id)
                if job is None:
                    raise _RequestError("unknown_job", "Job is unknown or was explicitly forgotten")
                if op == "forget":
                    if job.state not in TERMINAL:
                        raise _RequestError("job_running", "Cancel or finish the job before forgetting it")
                    del self._jobs[job_id]
                    return self._reply(forgotten=job_id)
                if op == "cancel" and job.state not in TERMINAL:
                    job.state = "cancelling"
                    job.cancel.set()
                reply = self._reply(job=self._snapshot(job))
                if op == "result" and job.state == "succeeded":
                    reply["problem_json"] = job.result
                return reply
        except _RequestError as error:
            return {"ok": False, "instance": self.instance, "error": error.code, "message": error.message}

    def _submit(self, job_id, request):
        original = request.get("problem_json")
        if not isinstance(original, str):
            raise _RequestError("invalid_request", "problem_json must contain the original problem JSON text")
        try:
            encoded = original.encode("utf-8")
        except UnicodeError:
            raise _RequestError("invalid_request", "problem_json must be valid UTF-8 text") from None
        if len(encoded) > self.max_document_bytes:
            raise _RequestError("document_too_large", "Problem exceeds the worker document limit")
        settings = _settings(request.get("settings", {}))
        fingerprint = hashlib.sha256(encoded + b"\0" + json.dumps(settings, sort_keys=True).encode()).hexdigest()
        previous = self._jobs.get(job_id)
        if previous is not None:
            if previous.fingerprint != fingerprint:
                raise _RequestError("conflict", "This job_id already identifies a different problem or settings")
            return self._reply(job=self._snapshot(previous))
        if self._active is not None:
            raise _RequestError("busy", "The worker is already solving another problem")
        if len(self._jobs) >= self.max_jobs:
            raise _RequestError("capacity", "Retained job capacity reached; forget a completed job")
        job = _Job(job_id, fingerprint, settings)
        self._jobs[job_id] = job
        self._active = job_id
        job.thread = threading.Thread(target=self._run, args=(job, original), name=f"orcas-solve-{job_id}", daemon=True)
        try:
            job.thread.start()
        except Exception:
            del self._jobs[job_id]
            self._active = None
            raise _RequestError("start_failed", "Could not start the solver worker thread") from None
        return self._reply(job=self._snapshot(job))

    @staticmethod
    def _drain(stream, tail):
        try:
            while block := stream.read(4096):
                tail.extend(block)
                if len(tail) > LOG_LIMIT:
                    del tail[:-LOG_LIMIT]
        finally:
            stream.close()

    @staticmethod
    def _stop(process):
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)

    def _run(self, job, original):
        process = None
        readers = []
        tails = [bytearray(), bytearray()]
        saved, outcome, objective, error = None, None, None, None
        exit_code = None
        try:
            with tempfile.TemporaryDirectory(prefix="orcas-solve-") as folder:
                model = Path(folder) / "problem.json"
                model.write_bytes(original.encode("utf-8"))
                original_identity = model.stat()
                argv = [str(self.executable), str(model), "--backend", job.settings["backend"],
                        "--time-limit", str(job.settings["time_limit"])]
                for key, flag in (("threads", "--threads"), ("seed", "--seed")):
                    if key in job.settings:
                        argv += [flag, str(job.settings[key])]
                with self._lock:
                    if job.cancel.is_set():
                        return
                    process = subprocess.Popen(
                        [sys.executable, "-I", str(Path(__file__).resolve()), "--run-child", str(os.getpid()), *argv],
                        cwd=folder, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        start_new_session=True,
                    )
                    job.process = process
                for stream, tail in zip((process.stdout, process.stderr), tails):
                    reader = threading.Thread(target=self._drain, args=(stream, tail), daemon=True)
                    reader.start()
                    readers.append(reader)
                while process.poll() is None:
                    if job.cancel.wait(0.05):
                        self._stop(process)
                        break
                exit_code = process.wait()
                for reader in readers:
                    reader.join(timeout=5)
                if any(reader.is_alive() for reader in readers):
                    raise RuntimeError("Solver output pipes did not close")
                if not job.cancel.is_set() and exit_code == 0:
                    saved_identity = model.stat()
                    if (original_identity.st_dev, original_identity.st_ino) == (saved_identity.st_dev, saved_identity.st_ino):
                        raise ValueError("ORCAS did not replace the input with a newly saved result")
                    with model.open("rb") as stream:
                        data = stream.read(self.max_document_bytes + 1)
                    if len(data) > self.max_document_bytes:
                        raise ValueError("Saved result exceeds the worker document limit")
                    saved = data.decode("utf-8")
                    outcome, objective = _checked_output(original, saved)
                elif not job.cancel.is_set():
                    match = re.search(r"^Status:\s*(optimal|feasible|infeasible|unbounded|unknown|invalid_model|error)\s*$",
                                      tails[1].decode("utf-8", errors="replace"), re.MULTILINE)
                    outcome = match.group(1) if match else "error"
                    error = "ORCAS did not return a validated result"
        except Exception as failure:
            saved = None
            outcome = "error"
            error = str(failure)
        finally:
            if process is not None:
                try:
                    self._stop(process)
                except Exception as failure:
                    saved = None
                    error = f"Could not stop the solver process: {failure}"
                    outcome = "error"
                exit_code = process.returncode
            for reader in readers:
                reader.join(timeout=1)
            with self._lock:
                job.state = "cancelled" if job.cancel.is_set() else ("succeeded" if saved is not None and error is None else "failed")
                job.result = saved if job.state == "succeeded" else None
                job.exit_code = exit_code
                job.stdout, job.stderr = (tail.decode("utf-8", errors="replace") for tail in tails)
                job.outcome = outcome if job.state != "cancelled" else None
                job.objective = objective if job.state == "succeeded" else None
                job.message = error
                job.elapsed_seconds = time.monotonic() - job.started
                job.process = None
                if self._active == job.job_id:
                    self._active = None

    def close(self):
        with self._lock:
            self._closed = True
            threads = []
            for job in self._jobs.values():
                if job.state not in TERMINAL:
                    job.state = "cancelling"
                    job.cancel.set()
                if job.thread is not None:
                    threads.append(job.thread)
        for thread in threads:
            thread.join(timeout=10)
        if any(thread.is_alive() for thread in threads):
            raise RuntimeError("Solver worker did not finish shutdown")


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
    os.execv(sys.argv[3], sys.argv[3:])


if __name__ == "__main__":
    if len(sys.argv) < 5 or sys.argv[1] != "--run-child":
        raise SystemExit("Use remote.py to run the remote solver worker")
    _run_child()
