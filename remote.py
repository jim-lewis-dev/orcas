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
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from remote_worker import SolveWorker, parse_problem_json, saved_upper_bound


ROOT = Path(__file__).resolve().parent
TERMINAL = {"succeeded", "failed", "cancelled"}
STATES = TERMINAL | {"queued", "running", "paused", "cancelling"}
UNIQUENESS = {"unique", "multiple", "undetermined", "not_checked", "error"}


class RemoteError(Exception):
    pass


class WorkerError(RemoteError):
    """An error explicitly reported by the worker."""

    def __init__(self, code, message):
        self.code = code
        super().__init__(f"{code}: {message}")


class MessageTooLarge(RemoteError):
    pass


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
    try:
        from agent_messenger import AgentMessenger, AgentMessengerError
        from nats_transport import NatsTransport, NatsTransportError
    except ImportError as error:
        raise RemoteError("Install remote dependencies first: "
                          ".venv/bin/python -m pip install -r requirements-remote.txt") from error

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
        owner = AgentMessenger(name, transport, prefix="agents", on_event=on_event)
        yield owner, transport
    except errors as error:
        raise RemoteError(str(error)) from error
    finally:
        if owner is not None:
            try:
                owner.close()
            except errors as error:
                print(f"Messenger shutdown: {error}", file=sys.stderr)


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


def validate_job(job, allow_legacy_status=False):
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
    # Older workers omitted both fields. Read-only inspection needs neither.
    # Saving or acknowledging a result still requires the complete protocol.
    if allow_legacy_status and "phase" not in job and "primary_available" not in job:
        return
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
    reply = decode(messenger.request(args.worker, encode(payload), timeout=args.request_timeout))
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
            validate_job(job, allow_legacy_status=True)
            if job["job_id"] in seen or job["number"] in numbers or job["name"] in names:
                raise RemoteError("Worker returned duplicate jobs")
            seen.add(job["job_id"])
            numbers.add(job["number"])
            names.add(job["name"])
    elif payload["op"] != "ping":
        job = reply.get("job")
        validate_job(job, allow_legacy_status=args.command == "status" and payload["op"] == "status")
        if ("job_id" in payload and job["job_id"] != payload["job_id"]
                or "job" in payload and not matches_selector(job, payload["job"])):
            raise RemoteError("Worker reply belongs to a different job")
        if payload["op"] == "submit" and job["filename"] != payload["filename"]:
            raise RemoteError("Worker reply belongs to a different input file")
    return reply


def validate_selector(value):
    if (not value or not value.isprintable() or "/" in value or "\\" in value
            or re.fullmatch(r"[0-9]+", value) and int(value) == 0):
        raise RemoteError("Use the job name or positive number shown by remote.py list")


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
        if self.read_current() != self.before:
            raise RemoteError("Output changed while waiting; retrieve the retained result to another path")
        data = text.encode("utf-8")
        if data == self.before:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix=".remote-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if self.read_current() != self.before:
                raise RemoteError("Output changed while saving; retrieve the retained result to another path")
            if self.path.exists():
                temporary.chmod(stat.S_IMODE(self.path.stat().st_mode))
            os.replace(temporary, self.path)
            temporary = None
            self.before = data
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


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
        score, bound = job.get("best_score"), job.get("best_bound")
        if score is None and bound is not None and job.get("primary_available"):
            score = job["objective"]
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


def show_list(jobs):
    if not jobs:
        print("No jobs.")
        return
    rows = [("ID", "JOB", "STATE", "PRIORITY", "ANSWER", "UTILITY", "UNIQUENESS")]
    rows += [(f"{job['number']:05d}", job["name"],
              state_label(job) + (f" / {job['phase']}" if job.get("phase") else ""),
              str(job["priority"]), "yes" if job.get("primary_available") else "-",
              str(job.get("objective", "-")), job.get("uniqueness", "-")) for job in jobs]
    widths = [max(len(row[index]) for row in rows) for index in range(len(rows[0]))]
    for row in rows:
        print("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip())


def show_control(command, reply):
    job = reply["job"]
    name = job["name"]
    if command == "pause":
        print(f"Paused {name}." if job["state"] == "paused" else f"Pause requested for {name}.")
    elif command == "resume":
        print(f"Resume requested for {name} (priority {job['priority']}).")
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
          "Use remote.py list to check the worker.", file=sys.stderr)


def wait_for_result(messenger, args, instance, job_id, output, progress, initial=None):
    payload = {"op": "status", "instance": instance, "job_id": job_id}
    reply = initial
    answer_saved = False
    while True:
        if reply is None:
            reply = request(messenger, args, payload)
        progress.show(reply)
        job = reply["job"]
        if job["state"] in TERMINAL or job["primary_available"] and not answer_saved:
            saved = request(messenger, args, {**payload, "op": "result"})
            if job["state"] in TERMINAL and saved["job"]["state"] != job["state"]:
                raise RemoteError("Worker returned a changed state for a completed job")
            code = finish(saved, output, require_uniqueness=getattr(args, "uniqueness", False),
                          progress=progress)
            answer_saved = saved["job"]["primary_available"]
            if saved["job"]["state"] in TERMINAL:
                sys.stdout.flush()
                sys.stderr.flush()
                acknowledge(messenger, args, instance, job_id)
                return code
        time.sleep(0.25)
        reply = None


def run_client(args):
    selector = getattr(args, "job", None)
    if selector is not None:
        validate_selector(selector)
    if args.command == "solve" and not valid_filename(args.input.name):
        raise RemoteError("Input filename must be a printable basename of at most 255 UTF-8 bytes")
    output = OutputFile(args.output) if getattr(args, "output", None) is not None else None
    # Read/compile before connecting; the client input is never written by submission.
    problem = read_problem(args.input) if args.command == "solve" else None
    pending_submission = False
    accepted_name = None
    try:
        with connection(args) as (messenger, _transport):
            ready = request(messenger, args, {"op": "ping"})
            instance = ready["instance"]
            if args.command == "stop" and ready.get("keep_best") is not True:
                raise RemoteError("This worker does not support stop --keep-best. The job is unchanged.")
            if args.command == "list":
                reply = request(messenger, args, {"op": "list", "instance": instance})
                show_list(reply["jobs"])
                return 0
            if args.command == "solve":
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
                progress = Progress()
                progress.show(accepted)
                print(f"Accepted by {args.worker}.", flush=True)
                return wait_for_result(messenger, args, instance, job_id, output, progress, initial=accepted)
            payload = {"op": "status" if args.command == "result" else args.command,
                       "instance": instance, "job": selector}
            if args.command == "priority":
                payload["priority"] = args.priority
            reply = request(messenger, args, payload)
            if args.command == "result" or args.command == "stop" and output is not None:
                accepted_name = reply["job"]["name"]
                # Resolve the public selector once, then keep every poll and the
                # eventual answer bound to this exact job and worker instance.
                return wait_for_result(messenger, args, instance, reply["job"]["job_id"],
                                       output, Progress(), initial=reply)
            if args.command == "status":
                show_job(reply, details=True)
            else:
                show_control(args.command, reply)
            return 0
    except KeyboardInterrupt:
        if pending_submission:
            print("Stopped waiting for acceptance. Run remote.py list before submitting again.", file=sys.stderr)
        elif accepted_name is not None and args.command == "stop":
            print(f"Stopped waiting. Use remote.py result {accepted_name} -o FILE to retrieve the outcome.",
                  file=sys.stderr)
        elif accepted_name is not None:
            print(f"Stopped waiting. {accepted_name} was not cancelled.", file=sys.stderr)
        else:
            print("Stopped waiting. Use remote.py list to check the worker.", file=sys.stderr)
        return 130
    except (RemoteError, OSError, ValueError, TypeError, RecursionError):
        if pending_submission:
            print("Submission acceptance is uncertain. Run remote.py list before submitting again.", file=sys.stderr)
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
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    descriptions = {
        "solve": "Start a solve and stay attached through all requested work.",
        "status": "Inspect an existing job without waiting.",
        "result": "Reattach to a job, saving its answer and waiting for requested uniqueness.",
        "stop": "Ask CP-SAT to finish with its best feasible schedule. Use -o to wait and save it."
    }
    for command in ("worker", "solve", "list", "status", "result",
                    "pause", "resume", "priority", "cancel", "stop"):
        part = commands.add_parser(command, help=descriptions.get(command),
                                   description=descriptions.get(command))
        part.add_argument("--server", default=os.environ.get("ORCAS_NATS_SERVER", "nats://127.0.0.1:4222"),
                          help="NATS URL (default: ORCAS_NATS_SERVER or localhost:4222)")
        part.add_argument("--request-timeout", type=positive, default=5.0,
                          help="seconds per network request; does not limit the solve")
        if command == "worker":
            part.add_argument("--name", default="orcas-dibbles", help="worker Messenger name")
            part.add_argument("--executable", type=Path, default=ROOT / "bin/orcas")
            part.add_argument("--max-jobs", type=positive_integer, default=16,
                              help="maximum retained jobs, including queued, paused and completed jobs")
        else:
            part.add_argument("--worker", default="orcas-dibbles", help="worker Messenger name")
        if command == "solve":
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
        elif command in {"status", "result", "pause", "resume", "priority", "cancel", "stop"}:
            part.add_argument("job", help="job name or number shown by list, such as camera-00001 or 1")
            if command == "priority":
                part.add_argument("priority", type=nonnegative, help="new priority; higher values run first")
            elif command == "stop":
                part.add_argument("--keep-best", action="store_true", required=True,
                                  help="finish with the best validated schedule found so far")
        if command in {"solve", "result", "stop"}:
            part.add_argument("-o", "--output", type=Path, required=command != "stop",
                              help="save the solved problem here")
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        return run_worker(args) if args.command == "worker" else run_client(args)
    except (RemoteError, OSError, ValueError, TypeError, RecursionError) as error:
        print(f"remote.py: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
