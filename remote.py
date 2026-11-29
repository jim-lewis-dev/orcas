#!/usr/bin/env python3
"""Solve and manage remote ORCAS jobs through Agent Messenger."""

import argparse
import contextlib
import json
import math
import os
from pathlib import Path
import queue
import re
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import unicodedata

from remote_worker import SolveWorker, parse_problem_json, saved_upper_bound
from remote_config import checked_worker, config_path, display_server, resolve_remote, save_remote


ROOT = Path(__file__).resolve().parent
TERMINAL = {"succeeded", "failed", "cancelled"}
STATES = TERMINAL | {"queued", "running", "paused", "cancelling"}
UNIQUENESS = {"unique", "multiple", "undetermined", "not_checked", "error"}
NETWORK_ERRORS = (OSError, TimeoutError)


class RemoteError(Exception):
    pass


class WorkerError(RemoteError):
    """An error explicitly reported by the worker."""

    def __init__(self, code, message):
        self.code = code
        super().__init__(f"{code}: {message}")


class MessageTooLarge(RemoteError):
    pass


class ConnectionFailure(RemoteError):
    """Transport failure, distinct from an invalid reply or rejected operation."""


def destination_label(args):
    return f"{args.worker} via {display_server(args.server)}"


def network_message(args, error):
    text = str(error) or type(error).__name__
    text = text.replace(args.server, display_server(args.server))
    text = re.sub(r"(?:nats|tls|ws|wss)://[^\s'\"<>]+",
                  lambda match: display_server(match.group()), text)
    for name in ("NATS_TOKEN", "NATS_CREDS"):
        if os.environ.get(name):
            text = text.replace(os.environ[name], "[redacted]")
    target = args.name if args.command == "worker" else args.worker
    return (f"{target} via {display_server(args.server)} "
            f"(request timeout {args.request_timeout:g} s): {text}")


def encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def decode(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON field: " + key)
            result[key] = value
        return result

    def constant(value):
        raise ValueError("non-finite JSON value: " + value)

    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)


def messaging():
    global NETWORK_ERRORS
    try:
        from agent_messenger import AgentMessenger, AgentMessengerError
        from nats_transport import NatsTransport, NatsTransportError
    except ImportError as error:
        raise RemoteError("Install remote dependencies first: "
                          ".venv/bin/python -m pip install -r requirements-remote.txt") from error
    NETWORK_ERRORS = (OSError, TimeoutError, AgentMessengerError, NatsTransportError)

    class BoundedTransport(NatsTransport):
        @property
        def max_payload(self):
            return self._nc.max_payload

        def publish(self, topic, data, *, timeout=None):
            # The reviewed, pinned transport owns this nats-py connection.
            # Inspect its negotiated limit, including Messenger's encoded envelope.
            limit = self.max_payload
            if len(data) > limit:
                raise MessageTooLarge(f"Encoded message is {len(data)} bytes; "
                                      f"the broker limit is {limit} bytes")
            return super().publish(topic, data, timeout=timeout)

    return AgentMessenger, BoundedTransport, (AgentMessengerError, NatsTransportError)


@contextlib.contextmanager
def connection(args, on_event=None):
    AgentMessenger, Transport, errors = messaging()
    owner = None
    try:
        options = {}
        if os.environ.get("NATS_TOKEN"):
            options["token"] = os.environ["NATS_TOKEN"]
        if os.environ.get("NATS_CREDS"):
            options["user_credentials"] = os.environ["NATS_CREDS"]
        owner = Transport(args.server, connect_timeout=args.request_timeout,
                          operation_timeout=args.request_timeout, **options)
        transport = owner
        name = args.name if args.command == "worker" else "orcas-client-" + uuid.uuid4().hex[:12]
        owner = AgentMessenger(name, transport, prefix="agents", on_event=on_event,
                               discovery_groups=("orcas-workers",) if args.command == "worker" else ())
        yield owner, transport
    except NETWORK_ERRORS as error:
        raise ConnectionFailure(network_message(args, error)) from error
    finally:
        if owner is not None:
            try:
                owner.close()
            except errors as error:
                print(f"Messenger shutdown: {network_message(args, error)}", file=sys.stderr)


def oversized(error):
    while error is not None:
        if isinstance(error, MessageTooLarge):
            return True
        error = error.__cause__
    return False


def run_worker(args):
    events = queue.Queue(maxsize=128)
    stopping = threading.Event()

    def incoming(event):
        if event["type"] == "in_request":
            try:
                events.put_nowait(event)
            except queue.Full:
                print("Request backlog full; request was not accepted.", file=sys.stderr)

    worker = None
    previous = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        previous[sig] = signal.signal(sig, lambda signum, frame: stopping.set())
    try:
        with connection(args, incoming) as (messenger, transport):
            worker = SolveWorker(args.executable, max_jobs=args.max_jobs, max_payload=transport.max_payload)
            print(f"{messenger.name} ready; priority queue, one running solve.", flush=True)
            while not stopping.is_set():
                try:
                    event = events.get(timeout=0.1)
                except queue.Empty:
                    continue
                if event["deadline"] <= time.monotonic():
                    continue
                try:
                    request = decode(event["payload"])
                    reply = worker.handle(request)
                except (ValueError, TypeError, RecursionError) as error:
                    reply = {"ok": False, "instance": worker.instance,
                             "error": "invalid_request", "message": str(error)[:1000]}
                try:
                    messenger.respond(event["request_id"], encode(reply))
                except Exception as error:
                    if oversized(error):
                        try:
                            messenger.respond(event["request_id"], encode({
                                "ok": False, "instance": worker.instance,
                                "error": "reply_too_large",
                                "message": "The encoded reply exceeds the broker payload limit. "
                                           "The job and its result remain retained on this worker.",
                            }))
                        except Exception as fallback_error:
                            print(f"Could not reply: {fallback_error}", file=sys.stderr)
                    else:
                        # A lost/expired reply does not undo a submission or cancel a solve.
                        print(f"Could not reply: {error}", file=sys.stderr)
    finally:
        if worker is not None:
            worker.close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return 0


def valid_filename(value):
    return (isinstance(value, str) and bool(value) and value not in {".", ".."}
            and value.isprintable() and "/" not in value and "\\" not in value
            and len(value.encode("utf-8")) <= 255)


def validate_identity(job):
    if (not isinstance(job, dict) or type(job.get("number")) is not int or job["number"] < 1
            or not isinstance(job.get("name"), str) or not job["name"].isprintable()
            or "/" in job["name"] or "\\" in job["name"]
            or not job["name"].endswith(f"-{job['number']:05d}")
            or len(job["name"]) <= len(f"-{job['number']:05d}")):
        raise RemoteError("Worker returned an invalid job name or number")


def validate_job(job):
    validate_identity(job)
    if (not isinstance(job, dict)
            or not isinstance(job.get("job_id"), str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", job["job_id"])
            or not valid_filename(job.get("filename"))
            or job["name"] != f"{Path(job['filename']).stem or job['filename']}-{job['number']:05d}"
            or not isinstance(job.get("state"), str) or job["state"] not in STATES
            or type(job.get("priority")) is not int or not 0 <= job["priority"] <= 2147483647
            or type(job.get("held")) is not bool or "pid" not in job
            or not isinstance(job.get("backend"), str)
            or job["backend"] not in {"cp_sat", "cbc", "highs", "glpk", "scip"}
            or (job["pid"] is not None and (type(job["pid"]) is not int or job["pid"] <= 0))):
        raise RemoteError("Worker returned an invalid job")
    for field in ("active_seconds", "elapsed_seconds"):
        if field in job and (type(job[field]) not in {int, float}
                             or not 0 <= job[field] <= sys.float_info.max):
            raise RemoteError("Worker returned invalid job timing")
    if "objective" in job and type(job["objective"]) is not int:
        raise RemoteError("Worker returned an invalid objective")
    if "best_score" in job and (type(job["best_score"]) is not int
                                or not -(1 << 63) <= job["best_score"] < (1 << 63)):
        raise RemoteError("Worker returned an invalid search score")
    if "best_bound" in job and (type(job["best_bound"]) not in {int, float}
                                or not -sys.float_info.max <= job["best_bound"] <= sys.float_info.max):
        raise RemoteError("Worker returned an invalid search bound")
    published_score = job.get("objective") if job.get("primary_available") is True else None
    score = job.get("best_score", published_score)
    if (published_score is not None and score != published_score
            or score is not None and "best_bound" in job and job["best_bound"] < score
            or "seconds_since_improvement" in job and (
                "best_score" not in job or type(job["seconds_since_improvement"]) not in {int, float}
                or not 0 <= job["seconds_since_improvement"] <= sys.float_info.max)
            or "keep_best_requested" in job and type(job["keep_best_requested"]) is not bool):
        raise RemoteError("Worker returned invalid search progress")
    if "uniqueness" in job and (not isinstance(job["uniqueness"], str)
                                or job["uniqueness"] not in UNIQUENESS):
        raise RemoteError("Worker returned invalid uniqueness metadata")
    settings = job.get("settings", {})
    if not isinstance(settings, dict) or ("uniqueness" in settings and type(settings["uniqueness"]) is not bool):
        raise RemoteError("Worker returned invalid job settings")
    if ("phase" not in job or job["phase"] not in (None, "solving", "uniqueness")
            or type(job.get("primary_available")) is not bool):
        raise RemoteError("Worker returned invalid progress metadata; update both client and worker")
    if (job["state"] in TERMINAL and job["phase"] is not None
            or job["state"] == "succeeded" and not job["primary_available"]
            or job["phase"] == "uniqueness" and (
                not job["primary_available"] or not settings.get("uniqueness", False)
                or job.get("outcome") != "optimal")
            or job["primary_available"] and (
                type(job.get("objective")) is not int
                or job.get("outcome") not in ("optimal", "feasible")
                or job["phase"] == "solving")
            or "uniqueness" in job and not job["primary_available"]):
        raise RemoteError("Worker returned inconsistent progress metadata")


def matches_selector(job, selector):
    return job["number"] == int(selector) if re.fullmatch(r"[0-9]+", selector) else job["name"] == selector


def request(messenger, args, payload):
    try:
        response = messenger.request(args.worker, encode(payload), timeout=args.request_timeout)
    except NETWORK_ERRORS as error:
        raise ConnectionFailure(network_message(args, error)) from error
    reply = decode(response)
    if not isinstance(reply, dict) or type(reply.get("ok")) is not bool:
        raise RemoteError("Worker returned an invalid reply")
    instance = reply.get("instance")
    if not isinstance(instance, str) or not re.fullmatch(r"[0-9a-f]{32}", instance):
        raise RemoteError("Worker returned an invalid instance identity")
    if not reply["ok"]:
        if not isinstance(reply.get("error"), str) or not isinstance(reply.get("message"), str):
            raise RemoteError("Worker returned an invalid error reply")
        raise WorkerError(reply["error"], reply["message"])
    if "instance" in payload and instance != payload["instance"]:
        raise RemoteError("Worker reply belongs to a different instance")
    if payload["op"] == "ack":
        if reply.get("acknowledged") != payload["job_id"]:
            raise RemoteError("Worker acknowledged a different job")
    elif payload["op"] == "list":
        jobs = reply.get("jobs")
        if not isinstance(jobs, list):
            raise RemoteError("Worker returned an invalid job list")
        seen, numbers, names = set(), set(), set()
        for job in jobs:
            validate_job(job)
            if job["job_id"] in seen or job["number"] in numbers or job["name"] in names:
                raise RemoteError("Worker returned duplicate jobs")
            seen.add(job["job_id"])
            numbers.add(job["number"])
            names.add(job["name"])
    elif payload["op"] != "ping":
        job = reply.get("job")
        validate_job(job)
        if ("job_id" in payload and job["job_id"] != payload["job_id"]
                or "job" in payload and not matches_selector(job, payload["job"])):
            raise RemoteError("Worker reply belongs to a different job")
        if payload["op"] == "submit" and job["filename"] != payload["filename"]:
            raise RemoteError("Worker reply belongs to a different input file")
    return reply


def validate_selector(value):
    if (not value or not value.isprintable() or "/" in value or "\\" in value
            or re.fullmatch(r"[0-9]+", value) and int(value) == 0):
        raise RemoteError("Use the job name or positive number shown by orcas-remote list")


def read_problem(path):
    path = path.expanduser().resolve()
    if path.suffix.lower() != ".echo":
        # Keep original numeric tokens and duplicate keys for ORCAS's strict parser.
        return path.read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="orcas-remote-echo-") as folder:
        output = Path(folder) / "problem.json"
        result = subprocess.run([str(ROOT / "bin/echo"), str(path), "-o", str(output)],
                                capture_output=True, text=True)
        if result.returncode:
            raise RemoteError("Echo compilation failed: " + (result.stderr or result.stdout)[-8000:])
        return output.read_text(encoding="utf-8")


class OutputFile:
    def __init__(self, path):
        self.path = path.expanduser().absolute()
        self.before = self.read_current()

    def read_current(self):
        if self.path.is_symlink():
            raise RemoteError("Output must not be a symbolic link")
        if not self.path.exists():
            return None
        if not self.path.is_file():
            raise RemoteError("Output must be a regular file")
        return self.path.read_bytes()

    def save(self, text):
        data = text.encode("utf-8")
        current = self.read_current()
        if current == data:
            self.before = data
            return
        if current != self.before:
            raise RemoteError("Output changed while waiting; retrieve the retained result to another path")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix=".remote-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            current = self.read_current()
            if current == data:
                self.before = data
                return
            if current != self.before:
                raise RemoteError("Output changed while saving; retrieve the retained result to another path")
            if self.path.exists():
                temporary.chmod(stat.S_IMODE(self.path.stat().st_mode))
            os.replace(temporary, self.path)
            temporary = None
            self.before = data
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


class AutomaticOutput:
    """Claim a new result filename atomically; later stages update that same file."""

    def __init__(self, directory, name):
        self.directory = directory
        self.name = name
        self.output = None

    def filename(self, number):
        prefix, separator, job_number = self.name.rpartition("-")
        if not separator or not job_number.isdecimal():
            raise RemoteError("Cannot name a result without the worker's job number")
        collision = "" if number == 1 else f".{number}"
        suffix = f"-{job_number}{collision}.result.json"
        budget = 255 - len(suffix.encode("utf-8"))
        if budget < 1:
            raise RemoteError("The result filename is too long; specify a shorter path with -o")
        # Filename limits are bytes. Never split a UTF-8 character, and keep
        # the public job number and result suffix even for a long model name.
        prefix = prefix.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
        return (prefix or "job") + suffix

    @property
    def path(self):
        if self.output is not None:
            return self.output.path
        number = 1
        while True:
            path = self.directory / self.filename(number)
            if not path.exists() and not path.is_symlink():
                return path
            number += 1

    def save(self, text):
        if self.output is not None:
            return self.output.save(text)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.directory, prefix=".remote-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(text.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            number = 1
            while True:
                path = self.directory / self.filename(number)
                try:
                    # A hard link publishes complete bytes and fails if any file
                    # already owns this name, including a dangling symlink.
                    os.link(temporary, path)
                    break
                except FileExistsError:
                    number += 1
            self.output = OutputFile(path)
            self.output.before = text.encode("utf-8")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


class AttachedRequests:
    """Reconnect read-only observation to one worker session, never resubmit work."""

    def __init__(self, messenger, args, instance):
        self.messenger = messenger
        self.args = args
        self.instance = instance
        self.connections = contextlib.ExitStack()
        self.stale = False
        self.recoveries = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return self.connections.__exit__(*exc)

    def read(self, payload):
        if payload.get("op") not in {"status", "list", "result", "snapshot"}:
            raise RemoteError("Only read-only monitoring requests may reconnect automatically")
        if payload.get("instance") != self.instance:
            raise RemoteError("Monitoring request changed worker identity")
        reconnect = False
        while True:
            try:
                if reconnect:
                    self.connections.close()
                    self.messenger, _ = self.connections.enter_context(connection(self.args))
                    ready = request(self.messenger, self.args, {"op": "ping"})
                    if ready["instance"] != self.instance:
                        raise RemoteError("Monitoring ended: the worker restarted. Last-known state is stale; "
                                          "use orcas-remote list --all to inspect the new session.")
                reply = request(self.messenger, self.args, payload)
                if self.stale:
                    print(f"Connection restored: {destination_label(self.args)}.", flush=True)
                    self.stale = False
                    self.recoveries += 1
                return reply
            except WorkerError as error:
                if error.code == "worker_restarted":
                    raise RemoteError("Monitoring ended: the worker restarted. Last-known state is stale; "
                                      "use orcas-remote list --all to inspect the new session.") from error
                if error.code == "unknown_job":
                    raise RemoteError("Monitoring ended: this job is no longer retained on the worker. "
                                      "Another client may have delivered its final result. "
                                      "Use orcas-remote list --all to inspect retained jobs.") from error
                raise
            except ConnectionFailure as error:
                if not self.stale:
                    print(f"Connection lost: {error}. Last-known state is stale; retrying "
                          "the same worker session. Ctrl-C detaches without cancelling.",
                          file=sys.stderr, flush=True)
                    self.stale = True
                reconnect = True
                time.sleep(1.0)


def state_label(job):
    if job.get("keep_best_requested") and job["state"] in {"running", "queued", "paused"}:
        return "stopping (keep best)"
    if job["held"] and job["state"] == "running":
        return "pausing"
    if job["held"] and job["state"] == "paused":
        return "paused (held)"
    return job["state"]


def phase_label(job):
    if job.get("phase") == "uniqueness" and "uniqueness" in job:
        return "Uniqueness report ready"
    return {"solving": "Solving", "uniqueness": "Checking uniqueness"}.get(job.get("phase"))


class Progress:
    """Print observed changes without inventing states between polls."""

    def __init__(self):
        self.name = None
        self.state = None
        self.phase = None
        self.search = (None, None)

    def show(self, reply):
        job = reply["job"]
        if self.name is None:
            self.name = job["name"]
            print(f"Job: {self.name}", flush=True)
        label = state_label(job)
        if label != self.state:
            print(f"State: {label}", flush=True)
            self.state = label
        label = phase_label(job)
        if label != self.phase:
            if label is not None:
                print(f"Phase: {label}", flush=True)
            self.phase = label
        score, bound = best_score(job), job.get("best_bound")
        if (score, bound) != self.search:
            self.search = (score, bound)
            fields = []
            if score is not None:
                fields.append(f"Best score: {score}")
            if bound is not None:
                fields.append(f"Upper bound: {bound}")
            if score is not None and bound is not None:
                fields.append(f"Gap: {bound - score}")
            if "seconds_since_improvement" in job:
                fields.append(f"Last improvement: {job['seconds_since_improvement']:.1f} s ago")
            if fields:
                print("  ".join(fields), flush=True)


def show_failure(job):
    if job["state"] == "failed":
        print(str(job.get("message") or "Solve failed").strip(), file=sys.stderr)
        diagnostics = job.get("stderr") or job.get("stdout")
        if diagnostics:
            print(str(diagnostics).strip(), file=sys.stderr)


def show_timing(job):
    values = [f"{label}: {job[field]:.3f} s" for field, label in
              (("active_seconds", "Active"), ("elapsed_seconds", "Elapsed")) if field in job]
    if values:
        print("; ".join(values))


def show_job(reply, details=False):
    job = reply["job"]
    Progress().show(reply)
    if details:
        print(f"Number: {job['number']:05d}")
        print(f"Priority: {job['priority']}")
        print(f"Backend: {job['backend']}")
        if job["held"]:
            print("Hold: manual; use resume to make this job eligible again")
        elif job["state"] == "paused":
            print("Hold: queue scheduling; this job remains eligible to run")
        if "primary_available" in job:
            print("Answer: " + ("available" if job["primary_available"] else "not available"))
        for field, label in (("active_seconds", "Active"), ("elapsed_seconds", "Elapsed")):
            if field in job:
                print(f"{label}: {job[field]:.3f} s")
        if job["pid"] is not None:
            print(f"PID: {job['pid']}")
        if "objective" in job:
            print(f"Utility: {job['objective']}")
        if "uniqueness" in job:
            print(f"Uniqueness: {job['uniqueness']}")
    show_failure(job)


def best_score(job):
    return job.get("best_score", job.get("objective") if job.get("primary_available") else None)


def number_text(value):
    return "-" if value is None else str(value) if type(value) is int else f"{value:g}"


def list_text(jobs):
    if not jobs:
        return "No jobs."
    rows = [("ID", "JOB", "STATE", "PRIORITY", "BEST", "UPPER", "GAP", "ACTIVE")]
    for job in jobs:
        score, bound = best_score(job), job.get("best_bound")
        label = state_label(job) + (f" / {job['phase']}" if job.get("phase") else "")
        rows.append((f"{job['number']:05d}", job["name"], label, str(job["priority"]),
                     number_text(score), number_text(bound),
                     number_text(bound - score if score is not None and bound is not None else None),
                     f"{job['active_seconds']:.1f}s" if "active_seconds" in job else "-"))
    widths = [max(len(row[index]) for row in rows) for index in range(len(rows[0]))]
    return "\n".join("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip()
                     for row in rows)


def show_list(jobs):
    print(list_text(jobs), flush=True)


class QueueDisplay:
    def __init__(self):
        self.lines = 0
        self.previous = None
        self.tty = sys.stdout.isatty()
        self.width = None

    def show(self, jobs):
        comparison = [{key: value for key, value in job.items()
                       if key not in {"active_seconds", "elapsed_seconds", "seconds_since_improvement"}}
                      for job in jobs]
        self.render(list_text(jobs), comparison)

    def render(self, text, comparison):
        width = shutil.get_terminal_size((80, 24)).columns
        resized = self.width is not None and self.width != width
        if resized:
            self.lines = 0
        self.width = width
        def line_width(line):
            return sum(0 if unicodedata.combining(char) else
                       2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1 for char in line)
        # Keep full job names. When a table would wrap, print changed snapshots
        # instead of moving the cursor by an incorrect number of screen rows.
        fits = all(line_width(line) < width - 1 for line in text.splitlines())
        if not fits:
            self.lines = 0
        if (not self.tty or not fits) and comparison == self.previous and not resized:
            return
        self.previous = comparison
        if self.tty and self.lines:
            print(f"\x1b[{self.lines}A", end="")
            lines = text.splitlines()
            for index in range(max(self.lines, len(lines))):
                print("\x1b[2K" + (lines[index] if index < len(lines) else ""))
            if self.lines > len(lines):
                print(f"\x1b[{self.lines - len(lines)}A", end="")
            sys.stdout.flush()
        else:
            if self.previous is not None and not self.tty:
                print(f"Updated at {time.strftime('%H:%M:%S')}")
            print(text, flush=True)
        self.lines = len(text.splitlines()) if fits else 0


def discovery_names(messenger, args):
    try:
        names = messenger.discover(timeout=min(0.5, args.request_timeout), group="orcas-workers")
    except NETWORK_ERRORS as error:
        raise ConnectionFailure(network_message(args, error)) from error
    if (not isinstance(names, (tuple, list)) or any(not isinstance(name, str) or not name
            or not name.isprintable() for name in names)):
        raise RemoteError("Discovery returned invalid worker names")
    return sorted({checked_worker(name) for name in names})


def bytes_text(value):
    return f"{value / (1024 ** 3):.1f} GiB" if type(value) is int and value >= 0 else "-"


def workers_text(cache):
    if not cache:
        return "No ORCAS workers replied to discovery."
    rows = [("WORKER", "HOST", "CPUS", "RAM AVAIL/TOTAL", "LOAD 1M", "RUNNING", "QUEUED", "PAUSED", "HELD", "RETAINED", "STATUS")]
    for name, info in sorted(cache.items()):
        ready, jobs = info.get("ready", {}), info.get("jobs", [])
        hardware = ready.get("hardware", {})
        counts = ready.get("job_counts", {})
        if not isinstance(hardware, dict) or not isinstance(counts, dict):
            raise RemoteError("Worker returned invalid hardware or queue metadata")
        hostname = hardware.get("hostname")
        if hostname is not None and (not isinstance(hostname, str) or not hostname.isprintable()):
            raise RemoteError("Worker returned an invalid hostname")
        for key in ("logical_cpus", "memory_available_bytes", "memory_total_bytes"):
            value = hardware.get(key)
            if value is not None and (type(value) is not int or value < (1 if key == "logical_cpus" else 0)):
                raise RemoteError("Worker returned invalid hardware metadata")
        load = hardware.get("load_1m")
        if load is not None and (type(load) not in {int, float} or not 0 <= load <= sys.float_info.max):
            raise RemoteError("Worker returned invalid load metadata")
        for key in ("running", "queued", "paused", "held"):
            if key in counts and (type(counts[key]) is not int or counts[key] < 0):
                raise RemoteError("Worker returned invalid queue counts")
        rows.append((name, hostname or "-", number_text(hardware.get("logical_cpus")),
                     bytes_text(hardware.get("memory_available_bytes")) + "/" + bytes_text(hardware.get("memory_total_bytes")),
                     number_text(load), number_text(counts.get("running")), number_text(counts.get("queued")),
                     number_text(counts.get("paused")), number_text(counts.get("held")),
                     f"{len(jobs)}/{ready['max_jobs']}" if "max_jobs" in ready else "-",
                     "stale / unavailable" if info.get("stale") else "available"))
    widths = [max(len(row[index]) for row in rows) for index in range(len(rows[0]))]
    return "\n".join("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip()
                     for row in rows)


def discovered_queues_text(cache):
    if not cache:
        return "No ORCAS workers replied to discovery."
    parts = []
    for name, info in sorted(cache.items()):
        label = f"Worker: {name}"
        if info.get("stale"):
            label += " (last-known queue is stale; worker unavailable)"
        parts.append(label + "\n" + (list_text(info["jobs"]) if "jobs" in info else "Queue unavailable."))
    return "\n\n".join(parts)


def discovery_comparison(cache, workers=False):
    if workers:
        return workers_text(cache)
    return {name: {"stale": info.get("stale"), "instance": info.get("ready", {}).get("instance"),
                   "jobs": [{key: value for key, value in job.items()
                             if key not in {"active_seconds", "elapsed_seconds", "seconds_since_improvement"}}
                            for job in info.get("jobs", [])]}
            for name, info in cache.items()}


def run_discovery(messenger, args):
    """Observe grouped workers; missed replies never imply that their jobs vanished."""
    print(f"Broker: {display_server(args.server)}", flush=True)
    cache = {}
    display = QueueDisplay()
    lost = False
    reconnect = False
    with contextlib.ExitStack() as connections:
        while True:
            try:
                if reconnect:
                    connections.close()
                    messenger, _ = connections.enter_context(connection(args))
                names = discovery_names(messenger, args)
                if lost:
                    print(f"Connection restored: broker {display_server(args.server)}.", flush=True)
                    display.lines = 0
                    lost = False
                reconnect = False
                for name in set(cache) - set(names):
                    cache[name]["stale"] = True
                for name in names:
                    target = argparse.Namespace(**{**vars(args), "worker": name})
                    previous = cache.get(name, {})
                    try:
                        ready = request(messenger, target, {"op": "ping"})
                        reply = request(messenger, target, {"op": "list", "instance": ready["instance"]})
                    except RemoteError as error:
                        if not previous.get("stale"):
                            print(f"Worker unavailable: {name}: {error}. Last-known queue is stale.",
                                  file=sys.stderr, flush=True)
                            display.lines = 0
                        cache[name] = {**previous, "stale": True}
                        continue
                    if previous.get("stale"):
                        print(f"Connection restored: {name} via {display_server(args.server)}.", flush=True)
                        display.lines = 0
                    if previous.get("ready", {}).get("instance", ready["instance"]) != ready["instance"]:
                        print(f"{name}: worker restarted; displaying its new session.", flush=True)
                        display.lines = 0
                    cache[name] = {"ready": ready, "jobs": reply["jobs"], "stale": False}
                text = workers_text(cache) if args.command == "workers" else discovered_queues_text(cache)
                if not args.live:
                    print(text, flush=True)
                    return 0
                display.render(text, discovery_comparison(cache, args.command == "workers"))
            except ConnectionFailure as error:
                if not args.live:
                    raise
                if not lost:
                    print(f"Connection lost: {error}. Last-known queues are stale; retrying. "
                          "Ctrl-C detaches.", file=sys.stderr, flush=True)
                    lost = True
                    display.lines = 0
                for info in cache.values():
                    info["stale"] = True
                reconnect = True
            time.sleep(1.0)


def show_control(command, reply):
    job = reply["job"]
    name = job["name"]
    if command == "pause":
        print(f"Paused {name}." if job["state"] == "paused" else f"Pause requested for {name}.")
    elif command == "resume":
        if job["state"] == "running" and not job["held"]:
            print(f"{name} is running (priority {job['priority']}).")
        else:
            print(f"{name} is eligible to run (priority {job['priority']}); "
                  f"current state: {state_label(job)}. Waiting for the worker to schedule it.")
    elif command == "priority":
        print(f"{name}: priority {job['priority']}.")
    elif command == "cancel":
        if job["state"] == "cancelling":
            print(f"Cancellation requested for {name}.")
        else:
            print(f"{name}: {job['state']}.")
    elif command == "stop":
        if job["state"] in TERMINAL:
            print(f"{name}: {job['state']}.")
        else:
            print(f"Stop requested for {name}. The worker will keep the best feasible schedule it has.")


def result_kind(reply):
    job = reply["job"]
    has_result = "problem_json" in reply
    kind = reply.get("result_kind")
    if not has_result:
        if "result_kind" in reply:
            raise RemoteError("Worker returned a result kind without the solved problem")
        if job["primary_available"]:
            raise RemoteError("Worker omitted the solved problem")
        return None
    if (not isinstance(reply["problem_json"], str)
            or kind not in ("primary", "final")
            or not job["primary_available"]
            or kind == "final" and job["state"] != "succeeded"
            or kind == "primary" and (
                job["state"] == "succeeded"
                or not job.get("settings", {}).get("uniqueness", False)
                or job["outcome"] != "optimal")):
        raise RemoteError("Worker returned an invalid result kind for the requested stage")
    return kind


def finish(reply, output, require_uniqueness=False, progress=None):
    (progress or Progress()).show(reply)
    job = reply["job"]
    state = job["state"]
    show_failure(job)
    kind = result_kind(reply)
    if kind is not None:
        text = reply["problem_json"]
        result = parse_problem_json(text)
        solution = result.get("solution", {}) if isinstance(result, dict) else {}
        if (not isinstance(solution, dict)
                or solution.get("status") not in {"optimal", "feasible"}
                or type(solution.get("objective")) is not int
                or solution["objective"] != job["objective"]
                or solution["status"] != job["outcome"]):
            raise RemoteError("Worker returned invalid solution metadata")
        bound = saved_upper_bound(solution)
        if "best_bound" in job and bound != job["best_bound"]:
            raise RemoteError("Saved upper bound differs from the worker's reported bound")
        uniqueness = solution.get("uniqueness")
        if ("uniqueness" in solution or "uniqueness" in job
                or kind == "final" and (require_uniqueness or job.get("settings", {}).get("uniqueness", False))):
            if (not isinstance(uniqueness, dict) or not isinstance(uniqueness.get("status"), str)
                    or uniqueness["status"] not in UNIQUENESS
                    or "uniqueness" in job and uniqueness["status"] != job["uniqueness"]):
                raise RemoteError("Worker returned invalid or missing uniqueness metadata")
        output.save(text)
        print(f"{solution['status']}: utility {solution['objective']}")
        if uniqueness is not None:
            print(f"Uniqueness: {uniqueness['status']}")
        elif kind == "primary":
            if job["phase"] == "uniqueness":
                print("Uniqueness: pending")
            elif state in {"cancelled", "failed"} and job.get("settings", {}).get("uniqueness", False):
                print("Uniqueness: unfinished")
        show_timing(job)
        print(f"Saved: {output.path}", flush=True)
        return 1 if state in {"failed", "cancelled"} else 0
    show_timing(job)
    if state not in TERMINAL:
        raise RemoteError("Worker did not return the completed answer it reported available")
    return 1


def acknowledge(messenger, args, instance, job_id):
    # Saving and reporting happen first. Retrying this terminal-only operation
    # is safe even if the first reply was lost after the worker removed the job.
    payload = {"op": "ack", "instance": instance, "job_id": job_id}
    error = None
    for attempt in range(2):
        try:
            request(messenger, args, payload)
            return
        except KeyboardInterrupt:
            error = "interrupted"
            break
        except Exception as failure:
            error = str(failure)
            if isinstance(failure, WorkerError):
                break
    print(f"Final outcome delivered, but worker cleanup was not confirmed: {error}. "
          "Use orcas-remote list to check the worker.", file=sys.stderr)


def wait_for_result(messenger, args, instance, job_id, output, progress, initial=None):
    with AttachedRequests(messenger, args, instance) as monitor:
        return collect_result(monitor, args, instance, job_id, output, progress, initial)


def collect_result(monitor, args, instance, job_id, output, progress, initial=None):
    payload = {"op": "status", "instance": instance, "job_id": job_id}
    reply = initial
    answer_saved = False
    while True:
        if reply is None:
            reply = monitor.read(payload)
        progress.show(reply)
        job = reply["job"]
        if job["state"] in TERMINAL or job["primary_available"] and not answer_saved:
            saved = monitor.read({**payload, "op": "result"})
            if job["state"] in TERMINAL and saved["job"]["state"] != job["state"]:
                raise RemoteError("Worker returned a changed state for a completed job")
            code = finish(saved, output, require_uniqueness=getattr(args, "uniqueness", False),
                          progress=progress)
            answer_saved = saved["job"]["primary_available"]
            if saved["job"]["state"] in TERMINAL:
                sys.stdout.flush()
                sys.stderr.flush()
                acknowledge(monitor.messenger, args, instance, job_id)
                return code
        time.sleep(0.25)
        reply = None


def watch_status(monitor, reply):
    progress = Progress()
    payload = {"op": "status", "instance": reply["instance"], "job_id": reply["job"]["job_id"]}
    while True:
        progress.show(reply)
        if reply["job"]["state"] in TERMINAL:
            show_timing(reply["job"])
            show_failure(reply["job"])
            return 0 if reply["job"]["state"] == "succeeded" else 1
        time.sleep(1.0)
        reply = monitor.read(payload)


def get_snapshot(monitor, args, reply, output):
    payload = {"op": "snapshot", "instance": reply["instance"],
               "job_id": reply["job"]["job_id"], "request_id": uuid.uuid4().hex}
    while True:
        saved = monitor.read(payload)
        if saved.get("request_id") != payload["request_id"]:
            raise RemoteError("Worker returned a different snapshot request")
        state = saved.get("snapshot_state")
        if state == "pending" and "problem_json" not in saved:
            time.sleep(0.25)
            continue
        if state != "ready" or not isinstance(saved.get("problem_json"), str):
            raise RemoteError("Worker returned invalid snapshot metadata")
        text = saved["problem_json"]
        problem = parse_problem_json(text)
        solution = problem.get("solution") if isinstance(problem, dict) else None
        if (not isinstance(solution, dict) or solution.get("status") not in {"feasible", "optimal"}
                or type(solution.get("objective")) is not int
                or not -(1 << 63) <= solution["objective"] < (1 << 63)):
            raise RemoteError("Worker returned invalid snapshot solution metadata")
        # The solve can improve after making this copy. Validate the copy's
        # own bound, rather than comparing it with a newer observed job score.
        saved_upper_bound(solution)
        output.save(text)
        print(f"Snapshot: {reply['job']['name']}; {solution['status']}: utility {solution['objective']}")
        print(f"Saved: {output.path}", flush=True)
        print("This copy did not stop or deliver the job.")
        return 0


def run_client(args):
    invocation_directory = Path.cwd()
    selector = getattr(args, "job", None)
    if selector is not None:
        validate_selector(selector)
    if args.command == "run" and not valid_filename(args.input.name):
        raise RemoteError("Input filename must be a printable basename of at most 255 UTF-8 bytes")
    output = OutputFile(args.output) if getattr(args, "output", None) is not None else None
    # Read/compile before connecting; the client input is never written by submission.
    problem = read_problem(args.input) if args.command == "run" else None
    pending_submission = False
    accepted_name = None
    try:
        with connection(args) as (messenger, _transport):
            if args.command == "workers" or args.command == "list" and args.all:
                return run_discovery(messenger, args)
            ready = request(messenger, args, {"op": "ping"})
            instance = ready["instance"]
            if args.command == "stop" and ready.get("keep_best") is not True:
                raise RemoteError("This worker does not support stopping with its best schedule. The job is unchanged.")
            if args.command == "get" and ready.get("snapshot") is not True:
                raise RemoteError("This worker does not support getting a live result copy. The job is unchanged.")
            if args.command == "list":
                payload = {"op": "list", "instance": instance}
                if not args.live:
                    reply = request(messenger, args, payload)
                    print(f"Worker: {destination_label(args)}.", flush=True)
                    show_list(reply["jobs"])
                    return 0
                print(f"Worker: {destination_label(args)}. Ctrl-C detaches.", flush=True)
                display = QueueDisplay()
                with AttachedRequests(messenger, args, instance) as monitor:
                    recoveries = 0
                    while True:
                        reply = monitor.read(payload)
                        if monitor.recoveries != recoveries:
                            display.lines = 0
                            recoveries = monitor.recoveries
                        display.show(reply["jobs"])
                        time.sleep(1.0)
            if args.command == "run":
                job_id = uuid.uuid4().hex
                settings = {"backend": args.backend, "time_limit": 0}
                if args.threads is not None:
                    settings["threads"] = args.threads
                if args.seed is not None:
                    settings["seed"] = args.seed
                if args.uniqueness:
                    settings["uniqueness"] = True
                payload = {"op": "submit", "instance": instance, "job_id": job_id,
                           "filename": args.input.name, "problem_json": problem,
                           "settings": settings, "priority": args.priority}
                pending_submission = True
                try:
                    accepted = request(messenger, args, payload)
                except WorkerError as error:
                    # A reply-size error happens after the operation; acceptance
                    # still needs checking when the normal acknowledgement is lost.
                    pending_submission = error.code == "reply_too_large"
                    raise
                pending_submission = False
                accepted_name = accepted["job"]["name"]
                if output is None:
                    output = AutomaticOutput(invocation_directory, accepted_name)
                progress = Progress()
                progress.show(accepted)
                print(f"Accepted by {destination_label(args)}.", flush=True)
                print(f"Output (planned): {output.path}", flush=True)
                return wait_for_result(messenger, args, instance, job_id, output, progress, initial=accepted)
            payload = {"op": "status" if args.command in {"result", "get"} else args.command,
                       "instance": instance, "job": selector}
            if args.command == "priority":
                payload["priority"] = args.priority
            reply = request(messenger, args, payload)
            if args.command == "get":
                accepted_name = reply["job"]["name"]
                if output is None:
                    output = AutomaticOutput(invocation_directory, accepted_name)
                print(f"Worker: {destination_label(args)}.", flush=True)
                print(f"Output (planned): {output.path}", flush=True)
                with AttachedRequests(messenger, args, instance) as monitor:
                    return get_snapshot(monitor, args, reply, output)
            if args.command == "result" or args.command == "stop" and output is not None:
                accepted_name = reply["job"]["name"]
                if output is None:
                    output = AutomaticOutput(invocation_directory, accepted_name)
                print(f"Output (planned): {output.path}", flush=True)
                # Resolve the public selector once, then keep every poll and the
                # eventual answer bound to this exact job and worker instance.
                return wait_for_result(messenger, args, instance, reply["job"]["job_id"],
                                       output, Progress(), initial=reply)
            if args.command == "status":
                if args.live:
                    accepted_name = reply["job"]["name"]
                    print(f"Worker: {destination_label(args)}. Ctrl-C detaches.", flush=True)
                    with AttachedRequests(messenger, args, instance) as monitor:
                        return watch_status(monitor, reply)
                show_job(reply, details=True)
            else:
                show_control(args.command, reply)
            return 0
    except KeyboardInterrupt:
        if pending_submission:
            print("Stopped waiting for acceptance. Run orcas-remote list before submitting again.", file=sys.stderr)
        elif accepted_name is not None and args.command == "stop":
            print(f"Stopped waiting. Use orcas-remote result {accepted_name} to retrieve the outcome.",
                  file=sys.stderr)
        elif accepted_name is not None:
            print(f"Stopped waiting. {accepted_name} was not cancelled.", file=sys.stderr)
        else:
            print("Stopped waiting. Use orcas-remote list to check the worker.", file=sys.stderr)
        return 130
    except (RemoteError, OSError, ValueError, TypeError, RecursionError):
        if pending_submission:
            print("Submission acceptance is uncertain. Run orcas-remote list before submitting again.", file=sys.stderr)
        raise


def positive(value):
    try:
        number = float(value)
        if not math.isfinite(number) or number <= 0:
            raise ValueError
        return number
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive finite number") from None


def nonnegative(value):
    try:
        number = int(value)
        if not 0 <= number <= 2147483647:
            raise ValueError
        return number
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer from 0 to 2147483647") from None


def positive_integer(value):
    number = nonnegative(value)
    if number == 0:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def parser():
    result = argparse.ArgumentParser(prog="orcas-remote", description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    descriptions = {
        "worker": "Start a worker with its own solver queue.",
        "list": "Show jobs and progress; --all includes other workers, --live refreshes.",
        "pause": "Hold a job until explicitly resumed.",
        "resume": "Release a manual hold; priority determines when the job runs.",
        "priority": "Change a job's priority without releasing its hold.",
        "cancel": "Cancel remaining work without saving the live search incumbent.",
        "run": "Start a solve and stay attached through all requested work.",
        "status": "Inspect a job; --live monitors without saving or delivering its result.",
        "result": "Reattach to a job, saving its answer and waiting for requested uniqueness.",
        "get": "Save a copy of the best available schedule without stopping or delivering the job.",
        "stop": "Ask CP-SAT to finish with its best feasible schedule. Use -o to wait and save it.",
        "config": "Show or save default broker and client worker settings.",
        "workers": "Discover available ORCAS workers on this broker."
    }
    for command in ("worker", "run", "list", "status", "result", "get", "workers", "config",
                    "pause", "resume", "priority", "cancel", "stop"):
        part = commands.add_parser(command, help=descriptions.get(command),
                                   description=descriptions.get(command))
        part.add_argument("--server", help="NATS URL (overrides environment and saved defaults)")
        if command == "config":
            part.add_argument("--worker", help="save this default client worker name")
            continue
        part.add_argument("--request-timeout", type=positive, default=5.0,
                          help="seconds per network request; does not limit the solve")
        if command == "worker":
            part.add_argument("--name", default="orcas-dibbles", help="worker Messenger name")
            part.add_argument("--executable", type=Path, default=ROOT / "bin/orcas")
            part.add_argument("--max-jobs", type=positive_integer, default=16,
                              help="maximum retained jobs, including queued, paused and completed jobs")
        else:
            part.add_argument("--worker", help="worker Messenger name (overrides environment and saved defaults)")
        if command == "list":
            part.add_argument("--live", action="store_true", help="keep monitoring the queue until Ctrl-C")
            part.add_argument("--all", action="store_true", help="show queues from all discovered ORCAS workers")
        if command == "workers":
            part.add_argument("--live", action="store_true", help="keep discovering and observing workers until Ctrl-C")
        if command == "run":
            part.add_argument("input", type=Path, help="problem JSON or Echo source")
            part.add_argument("--backend", choices=("cp_sat", "cbc", "highs", "glpk", "scip"), default="cp_sat")
            part.add_argument("--priority", type=nonnegative, default=0,
                              help="higher values run first; equal priorities use submission order")
            part.add_argument("--threads", type=nonnegative,
                              help="solver threads (omit or use 0 for automatic selection; "
                                   "positive counts supported by CP-SAT, HiGHS and SCIP)")
            part.add_argument("--seed", type=nonnegative)
            part.add_argument("--uniqueness", action="store_true",
                              help="check whether the optimal event schedule is unique (unlimited analysis)")
        elif command in {"status", "result", "get", "pause", "resume", "priority", "cancel", "stop"}:
            part.add_argument("job", help="job name or number shown by list, such as camera-00001 or 1")
            if command == "priority":
                part.add_argument("priority", type=nonnegative, help="new priority; higher values run first")
            elif command == "status":
                part.add_argument("--live", action="store_true", help="monitor until the job finishes; Ctrl-C detaches")
        if command in {"run", "result", "get", "stop"}:
            part.add_argument("-o", "--output", type=Path,
                              help="save here (run/result/get otherwise create a unique JOB.result.json in the current directory)")
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "config":
            if args.server is not None or args.worker is not None:
                path = save_remote(server=args.server, worker=args.worker)
                print(f"Saved configuration: {path}")
            server, worker = resolve_remote(server=args.server, worker=args.worker)
            print(f"Server: {display_server(server)}\nWorker: {worker}\nConfig: {config_path()}")
            return 0
        args.server, args.worker = resolve_remote(server=args.server, worker=getattr(args, "worker", None))
        if args.command == "worker":
            args.name = checked_worker(args.name)
        return run_worker(args) if args.command == "worker" else run_client(args)
    except (RemoteError, OSError, ValueError, TypeError, RecursionError) as error:
        print(f"orcas-remote: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
