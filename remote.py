#!/usr/bin/env python3
"""Submit and manage remote ORCAS solves through Agent Messenger."""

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

from remote_worker import SolveWorker


ROOT = Path(__file__).resolve().parent
TERMINAL = {"succeeded", "failed", "cancelled"}
STATES = TERMINAL | {"queued", "running", "paused", "cancelling"}


class RemoteError(Exception):
    pass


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
        def publish(self, topic, data, *, timeout=None):
            # The reviewed, pinned transport owns this nats-py connection.
            # Inspect its negotiated limit, including Messenger's encoded envelope.
            limit = self._nc.max_payload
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
        owner = AgentMessenger(args.name or "orcas-client-" + uuid.uuid4().hex[:12],
                               owner, prefix=args.prefix, on_event=on_event)
        yield owner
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

    worker = SolveWorker(args.executable, max_jobs=args.max_jobs,
                         max_document_bytes=args.max_document_bytes)
    previous = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        previous[sig] = signal.signal(sig, lambda signum, frame: stopping.set())
    try:
        with connection(args, incoming) as messenger:
            print(f"{messenger.name} ready; instance {worker.instance}; "
                  "priority queue, one running solve.", flush=True)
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
        worker.close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return 0


def validate_job(job):
    if (not isinstance(job, dict)
            or not isinstance(job.get("job_id"), str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", job["job_id"])
            or not isinstance(job.get("state"), str) or job["state"] not in STATES
            or type(job.get("priority")) is not int or not 0 <= job["priority"] <= 2147483647
            or type(job.get("held")) is not bool or "pid" not in job
            or (job["pid"] is not None and (type(job["pid"]) is not int or job["pid"] <= 0))):
        raise RemoteError("Worker returned an invalid job")


def request(messenger, args, payload):
    reply = decode(messenger.request(args.worker, encode(payload), timeout=args.request_timeout))
    if not isinstance(reply, dict) or type(reply.get("ok")) is not bool:
        raise RemoteError("Worker returned an invalid reply")
    if not reply["ok"]:
        raise RemoteError(f"{reply.get('error', 'error')}: {reply.get('message', '')}")
    instance = reply.get("instance")
    if not isinstance(instance, str) or not re.fullmatch(r"[0-9a-f]{32}", instance):
        raise RemoteError("Worker returned an invalid instance identity")
    if "instance" in payload and instance != payload["instance"]:
        raise RemoteError("Worker reply belongs to a different instance")
    if payload["op"] == "forget":
        if reply.get("forgotten") != payload["job_id"]:
            raise RemoteError("Worker reply belongs to a different job")
    elif payload["op"] == "list":
        jobs = reply.get("jobs")
        if not isinstance(jobs, list):
            raise RemoteError("Worker returned an invalid job list")
        seen = set()
        for job in jobs:
            validate_job(job)
            if job["job_id"] in seen:
                raise RemoteError("Worker returned duplicate jobs")
            seen.add(job["job_id"])
    elif payload["op"] != "ping":
        job = reply.get("job")
        validate_job(job)
        if job["job_id"] != payload["job_id"]:
            raise RemoteError("Worker reply belongs to a different job")
    return reply


def handle_parts(handle):
    parts = handle.split("/")
    if (len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{32}", parts[0])
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", parts[1])):
        raise RemoteError("Job handle must be INSTANCE/JOB_ID, as printed on submission")
    return parts


def job_request(op, handle):
    instance, job_id = handle_parts(handle)
    return {"op": op, "instance": instance, "job_id": job_id}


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
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix=".remote-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(text.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            if self.read_current() != self.before:
                raise RemoteError("Output changed while saving; retrieve the retained result to another path")
            if self.path.exists():
                temporary.chmod(stat.S_IMODE(self.path.stat().st_mode))
            os.replace(temporary, self.path)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def show_job(reply):
    job = reply.get("job")
    if not isinstance(job, dict):
        raise RemoteError("Worker returned an invalid job")
    print(f"State: {job.get('state', 'unknown')}", flush=True)
    if job.get("outcome"):
        print(f"Solver outcome: {job['outcome']}", flush=True)
    if job.get("state") == "failed":
        print(str(job.get("message") or "Solve failed").strip(), file=sys.stderr)
        diagnostics = job.get("stderr") or job.get("stdout")
        if diagnostics:
            print(str(diagnostics).strip(), file=sys.stderr)


def finish(reply, output):
    show_job(reply)
    state = reply.get("job", {}).get("state")
    if state == "succeeded":
        text = reply.get("problem_json")
        if not isinstance(text, str):
            raise RemoteError("Worker omitted the solved problem")
        result = decode(text)
        solution = result.get("solution", {}) if isinstance(result, dict) else {}
        if (not isinstance(solution, dict)
                or solution.get("status") not in {"optimal", "feasible"}
                or type(solution.get("objective")) is not int):
            raise RemoteError("Worker returned invalid solution metadata")
        output.save(text)
        print(f"{solution['status']}: utility {solution['objective']}")
        print(f"Saved: {output.path}")
        return 0
    return 1 if state in TERMINAL else 2


def run_client(args):
    handle = getattr(args, "handle", None)
    output = OutputFile(args.output) if getattr(args, "output", None) is not None else None
    # Read/compile before connecting; the client input is never written by submission.
    problem = read_problem(args.input) if args.command in {"solve", "submit"} else None
    if handle is not None:
        handle_parts(handle)
    try:
        with connection(args) as messenger:
            if args.command == "ping":
                print(json.dumps(request(messenger, args, {"op": "ping"}), indent=2))
                return 0
            if args.command == "list":
                ready = request(messenger, args, {"op": "ping"})
                reply = request(messenger, args, {"op": "list", "instance": ready["instance"]})
                print(json.dumps(reply, indent=2))
                return 0
            if args.command in {"solve", "submit"}:
                ready = request(messenger, args, {"op": "ping"})
                instance = ready.get("instance")
                handle = f"{instance}/{uuid.uuid4().hex}"
                settings = {"backend": args.backend, "time_limit": args.time_limit}
                if args.threads is not None:
                    settings["threads"] = args.threads
                if args.seed is not None:
                    settings["seed"] = args.seed
                payload = job_request("submit", handle)
                payload.update(problem_json=problem, settings=settings, priority=args.priority)
                # Print before sending so a lost acceptance reply remains recoverable.
                print(f"Job: {handle}", flush=True)
                accepted = request(messenger, args, payload)
                print(f"Accepted by {args.worker}.", flush=True)
                show_job(accepted)
                if args.command == "submit":
                    return 0
                while True:
                    reply = request(messenger, args, job_request("result", handle))
                    if reply.get("job", {}).get("state") in TERMINAL:
                        return finish(reply, output)
                    time.sleep(0.25)
            payload = job_request(args.command, handle)
            if args.command == "priority":
                payload["priority"] = args.priority
            reply = request(messenger, args, payload)
            if args.command == "result":
                return finish(reply, output)
            print(json.dumps(reply, indent=2))
            return 0
    except KeyboardInterrupt:
        if handle is not None:
            print(f"Stopped waiting. The remote job was not cancelled: {handle}", file=sys.stderr)
        return 130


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


def unlimited(value):
    number = nonnegative(value)
    if number != 0:
        raise argparse.ArgumentTypeError(
            "must be 0: remote pause/resume requires unlimited solver time; cancel jobs explicitly")
    return number


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    for command in ("worker", "solve", "submit", "ping", "list", "status", "result",
                    "pause", "resume", "priority", "cancel", "forget"):
        part = commands.add_parser(command)
        part.add_argument("--server", default=os.environ.get("ORCAS_NATS_SERVER", "nats://127.0.0.1:4222"),
                          help="NATS URL (default: ORCAS_NATS_SERVER or localhost:4222)")
        part.add_argument("--prefix", default="agents", help="Agent Messenger subject prefix")
        part.add_argument("--name", default="orcas-dibbles" if command == "worker" else None,
                          help="unique Messenger peer name (clients default to a random name)")
        part.add_argument("--request-timeout", type=positive, default=5.0,
                          help="seconds per network request; does not limit the solve")
        if command == "worker":
            part.add_argument("--executable", type=Path, default=ROOT / "bin/orcas")
            part.add_argument("--max-jobs", type=positive_integer, default=16,
                              help="maximum retained jobs, including queued, paused and completed jobs")
            part.add_argument("--max-document-bytes", type=positive_integer, default=1024 * 1024)
        else:
            part.add_argument("--worker", default="orcas-dibbles", help="worker Messenger name")
        if command in {"solve", "submit"}:
            part.add_argument("input", type=Path, help="problem JSON or Echo source")
            part.add_argument("--backend", choices=("cp_sat", "cbc", "highs", "glpk", "scip"), default="cp_sat")
            part.add_argument("--priority", type=nonnegative, default=0,
                              help="higher values run first; equal priorities use submission order")
            part.add_argument("--time-limit", type=unlimited, default=0,
                              help="must be 0 (unlimited) while remote pause/resume is enabled")
            part.add_argument("--threads", type=nonnegative)
            part.add_argument("--seed", type=nonnegative)
        elif command in {"status", "result", "pause", "resume", "priority", "cancel", "forget"}:
            part.add_argument("handle", help="INSTANCE/JOB_ID from submission")
            if command == "priority":
                part.add_argument("priority", type=nonnegative, help="new priority; higher values run first")
        if command in {"solve", "result"}:
            part.add_argument("-o", "--output", type=Path, required=True, help="save the solved problem here")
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
