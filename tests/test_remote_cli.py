"""Client-side safety checks without optional messaging packages or a broker."""

import contextlib
from concurrent.futures import Future
import io
import json
import os
import re
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import remote


INSTANCE = "a" * 32
JOB_ID = "d" * 32
JOB = "source-00001"
PROGRAM = Path(remote.__file__)


class FakeMessenger:
    def __init__(self, respond):
        self.respond = respond
        self.requests = []
        self.recipients = []
        self.closed = False

    def request(self, recipient, payload, timeout):
        self.recipients.append(recipient)
        request = json.loads(payload)
        self.requests.append(request)
        return remote.encode(self.respond(request))

    def discover(self, *, timeout, group):
        return ()

    def close(self):
        self.closed = True


class WorkerIdentityConnectionTests(unittest.TestCase):
    class NetworkError(Exception):
        pass

    class RequestTimeout(NetworkError):
        pass

    @contextlib.contextmanager
    def probe_context(self, request_error="timeout", reply="{}", discovered=(), discovery_error=None,
                      close_error=None, timeout=5, connect_seconds=0):
        events, transports, messengers = [], [], []
        case = self
        args = remote.argparse.Namespace(command="worker", name="solver-one", worker="solver-one",
                                         server="nats://broker.example:4222", request_timeout=timeout)

        @contextlib.contextmanager
        def lock(server, name):
            events.append("lock acquired")
            try:
                yield
            finally:
                events.append("lock released")

        class Transport:
            def __init__(self, server, **options):
                if connect_seconds > options["connect_timeout"]:
                    raise case.NetworkError("broker connection exceeded its allowance")
                self.number = len(transports)
                self.options = options
                transports.append(self)
                events.append(f"transport {self.number} opened")

            def close(self):
                events.append(f"transport {self.number} closed")

        class Messenger:
            def __init__(self, name, transport, **options):
                self.name, self.transport, self.options = name, transport, options
                self.role = "worker" if name == args.name else "probe"
                messengers.append(self)
                events.append(f"{self.role} registered")

            def request(self, recipient, payload, *, timeout):
                events.append("probe ping")
                case.assertEqual(recipient, args.name)
                case.assertEqual(remote.decode(payload), {"op": "ping"})
                case.assertEqual(timeout, min(args.request_timeout, 0.5))
                if request_error == "timeout":
                    raise case.RequestTimeout("no reply")
                if request_error is not None:
                    raise request_error
                return reply

            def discover(self, *, timeout, group):
                events.append("probe discovery")
                case.assertEqual(group, "orcas-workers")
                case.assertEqual(timeout, min(args.request_timeout, 0.5))
                if discovery_error is not None:
                    raise discovery_error
                return discovered

            def close(self):
                events.append(f"{self.role} closed")
                self.transport.close()
                if self.role == "probe" and close_error is not None:
                    raise close_error

        with patch.object(remote, "worker_identity_lock", lock), \
                patch.object(remote, "messaging", return_value=(Messenger, Transport, (self.NetworkError,), self.RequestTimeout)), \
                patch.object(remote, "NETWORK_ERRORS", (OSError, TimeoutError, self.NetworkError)):
            yield args, events, transports, messengers

    def test_worker_probes_under_lock_before_registration_and_closes_before_unlock(self):
        for timeout in (5, 0.05):
            with self.subTest(timeout=timeout), self.probe_context(timeout=timeout) as (args, events, transports, messengers):
                with remote.connection(args) as (worker, transport):
                    self.assertEqual(worker.name, args.name)
                    self.assertIs(transport, transports[1])
                    self.assertEqual(messengers[0].options["discovery_groups"], ())
                    self.assertEqual(messengers[1].options["discovery_groups"], ("orcas-workers",))
                    self.assertEqual(transports[0].options["connect_timeout"], timeout)
                    events.append("worker body")
                self.assertEqual(events, ["lock acquired", "transport 0 opened", "probe registered", "probe ping",
                                          "probe discovery", "probe closed", "transport 0 closed",
                                          "transport 1 opened", "worker registered", "worker body", "worker closed",
                                          "transport 1 closed", "lock released"])

    def test_worker_can_start_when_broker_connection_exceeds_name_probe_budget(self):
        # A one-second connection is valid under the configured five-second
        # allowance. Only waiting for a duplicate name uses the shorter budget.
        with self.probe_context(connect_seconds=1) as (args, events, transports, _):
            with remote.connection(args) as (worker, _transport):
                self.assertEqual(worker.name, args.name)
            self.assertEqual(len(transports), 2)
            self.assertIn("probe ping", events)
            self.assertIn("probe discovery", events)
            self.assertIn("worker registered", events)

    def test_worker_connection_still_obeys_explicit_short_timeout(self):
        with self.probe_context(timeout=0.1, connect_seconds=1) as (args, events, _, _):
            with self.assertRaisesRegex(remote.ConnectionFailure, "connection exceeded"):
                with remote.connection(args):
                    self.fail("worker started after its connection timeout")
            self.assertNotIn("worker registered", events)

    def test_any_ping_reply_rejects_duplicate_even_if_malformed(self):
        for reply in ("{}", "not JSON", ""):
            with self.subTest(reply=reply), self.probe_context(request_error=None, reply=reply) as (args, events, transports, _):
                with self.assertRaisesRegex(remote.RemoteError, "already in use.*distinct --name"):
                    with remote.connection(args):
                        self.fail("duplicate worker was registered")
                self.assertEqual(len(transports), 1)
                self.assertNotIn("probe discovery", events)
                self.assertNotIn("worker registered", events)
                self.assertEqual(events[-2:], ["transport 0 closed", "lock released"])

    def test_discovery_rejects_registered_worker_when_application_ping_times_out(self):
        with self.probe_context(discovered=("solver-one", "other-worker")) as (args, events, transports, _):
            with self.assertRaisesRegex(remote.RemoteError, "already in use"):
                with remote.connection(args):
                    self.fail("duplicate worker was registered")
            self.assertEqual(len(transports), 1)
            self.assertNotIn("worker registered", events)
            self.assertEqual(events[-1], "lock released")

    def test_transport_errors_and_generic_timeouts_do_not_mean_worker_absence(self):
        wrapped_timeout = self.RequestTimeout("publish exceeded deadline")
        wrapped_timeout.__cause__ = OSError("transport disconnected")
        for error in (OSError("disconnected"), TimeoutError("transport timed out"),
                      self.NetworkError("publish failed"), wrapped_timeout):
            with self.subTest(error=type(error).__name__), self.probe_context(request_error=error) as (args, events, transports, _):
                with self.assertRaises(remote.ConnectionFailure):
                    with remote.connection(args):
                        self.fail("worker started after failed probe")
                self.assertEqual(len(transports), 1)
                self.assertNotIn("worker registered", events)
                self.assertEqual(events[-1], "lock released")

    def test_discovery_errors_and_invalid_names_abort_worker_startup(self):
        cases = [{"discovery_error": OSError("disconnected")}, {"discovered": None}, {"discovered": ("bad/name",)}]
        for options in cases:
            with self.subTest(options=options), self.probe_context(**options) as (args, events, transports, _):
                with self.assertRaises((remote.RemoteError, ValueError)):
                    with remote.connection(args):
                        self.fail("worker started after failed discovery")
                self.assertEqual(len(transports), 1)
                self.assertNotIn("worker registered", events)
                self.assertEqual(events[-1], "lock released")

    def test_probe_shutdown_failure_aborts_before_worker_registration(self):
        with self.probe_context(close_error=self.NetworkError("shutdown failed")) as (args, events, transports, _):
            with self.assertRaises(remote.ConnectionFailure):
                with remote.connection(args):
                    self.fail("worker started after failed probe shutdown")
            self.assertEqual(len(transports), 1)
            self.assertNotIn("worker registered", events)
            self.assertEqual(events[-1], "lock released")

    def test_client_connections_do_not_take_worker_locks_or_probe(self):
        with self.probe_context() as (args, events, transports, _):
            args.command = "status"
            with remote.connection(args):
                pass
            self.assertEqual(len(transports), 1)
            self.assertNotIn("lock acquired", events)
            self.assertNotIn("probe ping", events)


class RemoteClientTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="orcas-remote-cli-")
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        # Client tests own their settings, regardless of the user's installation.
        environment = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.folder / "config")})
        environment.start()
        self.addCleanup(environment.stop)
        for setting in ("NATS_TOKEN", "NATS_CREDS", "ORCAS_NATS_SERVER", "ORCAS_WORKER"):
            os.environ.pop(setting, None)
        self.source = self.folder / "source.json"
        self.source.write_text('{"simulation_duration":2}\n', encoding="utf-8")
        self.output = self.folder / "answer.json"
        self.output.write_bytes(b"previous answer\n")
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()
        self.connections = []

    @staticmethod
    def reply(request, state="succeeded", text=None):
        reply = {"ok": True, "instance": INSTANCE}
        if request["op"] == "snapshot":
            reply["request_id"] = request["request_id"]
        if request["op"] != "ping":
            filename = request.get("filename", "source.json")
            reply["job"] = {"job_id": request.get("job_id", JOB_ID), "state": state, "backend": "cp_sat",
                            "name": f"{Path(filename).stem}-00001", "number": 1, "filename": filename,
                            "priority": request.get("priority", 0), "held": False, "pid": None,
                            "phase": "solving" if state in {"running", "paused", "cancelling"} else None,
                            "primary_available": state == "succeeded",
                            "active_seconds": 0.125, "elapsed_seconds": 0.5}
            if state == "succeeded":
                reply["job"].update(outcome="optimal", objective=26)
        else:
            reply.update(retained_jobs=1, max_jobs=16, active_job=JOB_ID)
        if text is not None:
            reply["problem_json"] = text
            reply["result_kind"] = "final" if state == "succeeded" else "primary"
        return reply

    @staticmethod
    def solved():
        return '{"simulation_duration":2,"solution":{"status":"optimal","objective":26}}\n'

    @classmethod
    def primary_reply(cls, request, state="running", text=None, include_result=True):
        reply = cls.reply(request, state, text=(text or cls.solved()) if include_result else None)
        reply["job"].update(primary_available=True, phase=None if state in remote.TERMINAL else "uniqueness",
                            settings={"uniqueness": True}, outcome="optimal", objective=26)
        return reply

    def run_client(self, args, respond, auto_ping=True, auto_ack=True):
        def responder(request):
            if request["op"] == "ping" and auto_ping:
                return self.reply(request)
            if request["op"] == "ack" and auto_ack:
                return {"ok": True, "instance": INSTANCE, "acknowledged": request["job_id"]}
            return respond(request)

        messenger = FakeMessenger(responder)

        @contextlib.contextmanager
        def connection(arguments, on_event=None):
            self.connections.append(arguments)
            try:
                yield messenger, None
            finally:
                messenger.closed = True

        with patch.object(remote, "connection", connection), \
                contextlib.redirect_stdout(self.stdout), contextlib.redirect_stderr(self.stderr):
            code = remote.main(args)
        self.assertTrue(messenger.closed)
        return code, messenger

    def test_original_json_tokens_and_duplicate_keys_reach_submission_unchanged(self):
        original = '{"value":1.000000000000000000000001,"tiny":1e-900,"x":1,"x":2}\n'
        self.source.write_text(original, encoding="utf-8")
        code, messenger = self.run_client(
            ["run", str(self.source), "-o", str(self.output)],
            lambda request: self.reply(request, text=self.solved()))
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual([r["op"] for r in messenger.requests], ["ping", "submit", "result", "ack"])
        self.assertEqual(messenger.requests[1]["problem_json"], original)
        self.assertEqual(messenger.requests[1]["priority"], 0)
        self.assertEqual(messenger.requests[1]["filename"], "source.json")
        self.assertIn("Job: source-00001", self.stdout.getvalue())
        self.assertNotIn(INSTANCE, self.stdout.getvalue())
        self.assertNotIn(messenger.requests[1]["job_id"], self.stdout.getvalue())
        self.assertEqual(self.source.read_text(), original)

    def test_priority_submission_preserves_settings_and_reports_queued_acceptance(self):
        code, messenger = self.run_client(
            ["run", str(self.source), "-o", str(self.output), "--priority", "10", "--seed", "7",
             "--presolve-seed", "3"],
            lambda request: self.reply(request, state="queued" if request["op"] == "submit" else "succeeded",
                                       text=self.solved() if request["op"] == "result" else None))
        self.assertEqual(code, 0, self.stderr.getvalue())
        submitted = messenger.requests[1]
        self.assertEqual(submitted["priority"], 10)
        self.assertEqual(submitted["settings"], {"backend": "cp_sat", "time_limit": 0, "seed": 7,
                                                  "presolve_seed": 3})
        self.assertIn("Accepted by", self.stdout.getvalue())
        self.assertIn("State: queued", self.stdout.getvalue())

    def test_worker_with_explicit_destination_ignores_unrelated_client_defaults(self):
        path = remote.config_path()
        path.parent.mkdir(parents=True)
        path.write_text("not JSON")
        with patch.dict(os.environ, {"ORCAS_WORKER": "invalid client/name", "ORCAS_NATS_SERVER": "invalid server"}), \
                patch.object(remote, "run_worker", return_value=0) as worker, \
                contextlib.redirect_stderr(self.stderr):
            code = remote.main(["worker", "--server", "nats://broker.example:4222", "--name", "solver-one"])
        self.assertEqual(code, 0, self.stderr.getvalue())
        args = worker.call_args.args[0]
        self.assertEqual((args.server, args.name), ("nats://broker.example:4222", "solver-one"))

    def test_worker_still_validates_its_explicit_destination(self):
        for options in (["--server", "bad URL"], ["--name", "bad/name"]):
            with self.subTest(options=options), patch.object(remote, "run_worker") as worker, \
                    contextlib.redirect_stderr(self.stderr):
                self.assertEqual(remote.main(["worker", *options]), 1)
                worker.assert_not_called()

    def test_worker_without_explicit_server_uses_server_defaults(self):
        with patch.dict(os.environ, {"ORCAS_NATS_SERVER": "nats://configured.example:4222"}), \
                patch.object(remote, "run_worker", return_value=0) as worker:
            self.assertEqual(remote.main(["worker", "--name", "solver-two"]), 0)
        args = worker.call_args.args[0]
        self.assertEqual((args.server, args.name), ("nats://configured.example:4222", "solver-two"))

    def test_whole_job_time_limit_is_submitted_for_every_backend(self):
        for backend in ("cp_sat", "cbc", "highs", "glpk", "scip"):
            with self.subTest(backend=backend):
                code, messenger = self.run_client(
                    ["run", str(self.source), "--backend", backend, "--time-limit", "15", "-o", str(self.output)],
                    lambda request: self.reply(request, text=self.solved()))
                self.assertEqual(code, 0, self.stderr.getvalue())
                self.assertEqual(messenger.requests[1]["settings"], {"backend": backend, "time_limit": 15})
        self.assertEqual(remote.parser().parse_args(["run", str(self.source)]).time_limit, 0)
        self.assertEqual(remote.parser().parse_args(["run", str(self.source), "--time-limit", "0"]).time_limit, 0)

    def test_time_budget_and_expiry_are_shown_without_changing_terminal_outcome(self):
        reply = self.reply({"op": "result"}, text=self.solved())
        reply["job"].update(settings={"time_limit": 15}, stop_reason="time_limit", keep_best_requested=True)
        code, messenger = self.run_client(["result", "1", "-o", str(self.output)], lambda _: reply)
        self.assertEqual(code, 0, self.stderr.getvalue())
        output = self.stdout.getvalue()
        self.assertIn("Time limit: 15 s active (whole job)", output)
        self.assertEqual(output.count("Time limit reached (15 s active)."), 1)
        self.assertIn("optimal: utility 26", output)
        self.assertEqual(self.output.read_text(), self.solved())
        self.assertEqual(messenger.requests[-1]["op"], "ack")
        self.assertIn("15s expired", remote.list_text([reply["job"]]))
        running = dict(reply["job"], state="running", phase="solving", primary_available=False)
        self.assertEqual(remote.state_label(running), "stopping (time limit)")

    def test_invalid_time_budget_and_stop_metadata_are_rejected(self):
        invalid = [{"settings": {"time_limit": limit}} for limit in (-1, True, 0.1, "5", 2147483648)]
        invalid += [{"stop_reason": "timeout"}, {"stop_reason": "time_limit"},
                    {"settings": {"time_limit": 0}, "stop_reason": "time_limit", "keep_best_requested": True},
                    {"settings": {"time_limit": 5}, "stop_reason": "time_limit", "keep_best_requested": False}]
        for metadata in invalid:
            with self.subTest(metadata=metadata):
                job = self.reply({"op": "status"}, "running")["job"]
                job.update(metadata)
                with self.assertRaises(remote.RemoteError):
                    remote.validate_job(job)

    def test_color_is_terminal_only_and_respects_no_color_with_aligned_columns(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True
        jobs = [self.reply({"op": "status"}, state)["job"] for state in ("running", "paused", "succeeded")]
        jobs[0]["settings"] = {"time_limit": 3}
        jobs[1]["settings"] = {"time_limit": 0}
        jobs[2].update(settings={"time_limit": 3}, keep_best_requested=True, stop_reason="time_limit")
        with contextlib.redirect_stdout(io.StringIO()):
            plain = remote.list_text(jobs)
        terminal = Terminal()
        with contextlib.redirect_stdout(terminal), patch.dict(os.environ):
            os.environ.pop("NO_COLOR", None)
            colored = remote.list_text(jobs)
            remote.Progress().show({"job": jobs[0]})
            self.assertIn("\x1b[36m", colored)
            self.assertIn("\x1b[36m", terminal.getvalue())
            self.assertEqual(re.sub(r"\x1b\[[0-9;]*m", "", colored), plain)
            os.environ["NO_COLOR"] = ""
            self.assertEqual(remote.list_text(jobs), plain)
            quiet = Terminal()
            with contextlib.redirect_stdout(quiet):
                remote.Progress().show({"job": jobs[0]})
            self.assertNotIn("\x1b", quiet.getvalue())
        self.assertNotIn("\x1b", plain)
        self.assertIn("unlimited", plain)

    def test_colored_live_table_uses_visible_width_and_clears_previous_rows(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True
        job = self.reply({"op": "status"}, "running")["job"]
        with contextlib.redirect_stdout(io.StringIO()):
            width = max(map(len, remote.list_text([job]).splitlines())) + 3
        stream = Terminal()
        with contextlib.redirect_stdout(stream), patch.dict(os.environ), \
                patch.object(remote.shutil, "get_terminal_size", return_value=os.terminal_size((width, 24))):
            os.environ.pop("NO_COLOR", None)
            display = remote.QueueDisplay()
            display.show([job])
            job["active_seconds"] = 1.5
            display.show([job])
        rendered = stream.getvalue()
        self.assertIn("\x1b[36m", rendered)
        self.assertIn("\x1b[2A", rendered)
        self.assertIn("\x1b[2K", rendered)
        self.assertIn("1.5s", rendered)

    def test_input_filename_is_preserved_in_the_public_job_name(self):
        source = self.folder / "Camera mission α.json"
        source.write_text(self.source.read_text())
        code, messenger = self.run_client(
            ["run", str(source), "-o", str(self.output)],
            lambda request: self.reply({**request, "filename": source.name}, text=self.solved()))
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(messenger.requests[1]["filename"], source.name)
        self.assertIn("Job: Camera mission α-00001", self.stdout.getvalue())
        self.assertNotIn(str(self.folder), self.stdout.getvalue().splitlines()[0])

    def test_invalid_names_and_old_handles_fail_before_connecting(self):
        bad_file = self.folder / "bad\nfile.json"
        bad_file.write_text(self.source.read_text())
        arguments = [["run", str(bad_file), "-o", str(self.output)]]
        arguments += [["pause", value] for value in ("0", "00000", "", "bad\nname", INSTANCE + "/" + JOB_ID)]
        for args in arguments:
            with self.subTest(args=args), patch.object(remote, "connection") as connection, \
                    contextlib.redirect_stderr(self.stderr):
                self.assertEqual(remote.main(args), 1)
                connection.assert_not_called()

    def test_status_shows_readable_details_without_protocol_ids(self):
        def respond(request):
            reply = self.reply(request, "paused")
            reply["job"].update(held=True, pid=1234)
            return reply

        code, _ = self.run_client(["status", "00001"], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        output = self.stdout.getvalue()
        for expected in ("Job: source-00001", "Number: 00001", "State: paused (held)",
                         "Priority: 0", "Backend: cp_sat", "Active: 0.125 s", "PID: 1234"):
            self.assertIn(expected, output)
        self.assertNotIn(INSTANCE, self.stdout.getvalue())
        self.assertNotIn(JOB_ID, self.stdout.getvalue())

    def test_control_messages_distinguish_pending_and_completed_actions(self):
        def respond(request):
            reply = self.reply(request, "running")
            reply["job"]["held"] = True
            return reply

        code, _ = self.run_client(["pause", "1"], respond)
        self.assertEqual(code, 0)
        self.assertIn("Pause requested for source-00001.", self.stdout.getvalue())
        self.assertNotIn("Paused source-00001.", self.stdout.getvalue())
        code, _ = self.run_client(["cancel", JOB], lambda request: self.reply(request, "succeeded"))
        self.assertEqual(code, 0)
        self.assertIn("source-00001: succeeded.", self.stdout.getvalue())
        self.assertNotIn("Cancellation requested", self.stdout.getvalue())

    def test_empty_list_is_clear(self):
        code, _ = self.run_client(["list"], lambda request: {"ok": True, "instance": INSTANCE, "jobs": []})
        self.assertEqual(code, 0)
        self.assertIn("Worker: orcas-worker via nats://127.0.0.1:4222.", self.stdout.getvalue())
        self.assertTrue(self.stdout.getvalue().endswith("No jobs.\n"))

    def test_list_is_a_readable_table_without_protocol_identifiers(self):
        jobs = [self.reply({"op": "status", "job_id": JOB_ID}, "succeeded")["job"],
                self.reply({"op": "status", "job_id": "e" * 32}, "paused")["job"]]
        jobs[0].update(objective=26, uniqueness="multiple")
        jobs[1].update(number=2, name="source-00002", held=True)

        def respond(request):
            if request["op"] == "ping":
                return self.reply(request)
            return {"ok": True, "instance": INSTANCE, "jobs": jobs}

        code, messenger = self.run_client(["list"], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(messenger.requests, [{"op": "ping"}, {"op": "list", "instance": INSTANCE}])
        output = self.stdout.getvalue()
        self.assertRegex(output, r"ID\s+JOB\s+STATE\s+PRIORITY\s+BEST\s+UPPER\s+GAP\s+ACTIVE")
        self.assertRegex(output, r"00001\s+source-00001\s+succeeded\s+0\s+26\s+-\s+-\s+0.1s")
        self.assertIn("paused (held)", output)
        self.assertNotIn(INSTANCE, output)
        self.assertNotIn(JOB_ID, output)
        self.assertNotIn("e" * 32, output)
        self.assertNotIn("{", output)

    def test_list_rejects_malformed_jobs_duplicates_and_restarted_worker(self):
        valid = self.reply({"op": "status", "job_id": JOB_ID})["job"]
        malformed = [None, {}, [None], [dict(valid, state="invented")],
                     [dict(valid, priority=True)], [dict(valid, held=1)],
                     [dict(valid, pid=False)], [dict(valid, pid=-1)],
                     [dict(valid, job_id="bad/job")], [valid, valid],
                     [dict(valid, name="unsafe\n-00001")], [dict(valid, filename="bad/path.json")],
                     [dict(valid, name="wrong-00001")], [dict(valid, number=True)],
                     [dict(valid, active_seconds=-1)], [dict(valid, active_seconds="1")],
                     [dict(valid, elapsed_seconds=10**1000)], [dict(valid, backend=[])],
                     [dict(valid, uniqueness="invented")], [dict(valid, objective=True)]]
        replies = [{"ok": True, "instance": INSTANCE, "jobs": jobs} for jobs in malformed]
        replies.append({"ok": True, "instance": "b" * 32, "jobs": [valid]})
        for reply in replies:
            with self.subTest(reply=reply):
                code, messenger = self.run_client(
                    ["list"], lambda request: self.reply(request) if request["op"] == "ping" else reply)
                self.assertEqual(code, 1)
                self.assertEqual([request["op"] for request in messenger.requests], ["ping", "list"])
                self.assertNotIn("Traceback", self.stderr.getvalue())

    def test_controls_accept_names_and_short_numbers(self):
        for selector in (JOB, "1", "00001"):
            for command, state in (("pause", "paused"), ("resume", "queued"), ("priority", "running")):
                args = [command, selector] + (["20"] if command == "priority" else [])
                with self.subTest(command=command, selector=selector):
                    code, messenger = self.run_client(args, lambda request: self.reply(request, state))
                    self.assertEqual(code, 0, self.stderr.getvalue())
                    expected = {"op": command, "instance": INSTANCE, "job": selector}
                    if command == "priority":
                        expected["priority"] = 20
                    self.assertEqual(messenger.requests, [{"op": "ping"}, expected])
                    self.assertNotIn(INSTANCE, self.stdout.getvalue())
                    self.assertNotIn(JOB_ID, self.stdout.getvalue())

    def test_solve_waits_through_queue_and_pause_without_resubmission(self):
        states = iter(("queued", "paused", "running", "succeeded"))

        def respond(request):
            if request["op"] == "result":
                return self.reply(request, text=self.solved())
            return self.reply(request, state="queued" if request["op"] == "submit" else next(states))

        with patch.object(remote.time, "sleep"):
            code, messenger = self.run_client(
                ["run", str(self.source), "--priority", "3", "-o", str(self.output)], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual([request["op"] for request in messenger.requests],
                         ["ping", "submit", "status", "status", "status", "status", "result", "ack"])
        self.assertEqual(self.output.read_text(), self.solved())
        self.assertIn("State: queued", self.stdout.getvalue())

    def test_progress_shows_only_observed_state_held_and_phase_changes(self):
        stages = iter((
            ("queued", False, False), ("running", False, False), ("running", False, False),
            ("running", True, False), ("running", True, False),
            ("paused", True, False), ("paused", True, False),
            ("paused", False, False), ("running", False, False),
            ("running", False, True), ("running", False, True),
            ("paused", True, True), ("running", False, True), ("succeeded", False, True)))
        saved = json.loads(self.solved())
        saved["solution"]["uniqueness"] = {"status": "multiple"}

        current = None

        def respond(request):
            nonlocal current
            if request["op"] == "submit":
                return self.reply(request, "queued")
            if request["op"] == "result":
                state, held, primary = current
                return self.primary_reply(request, state, json.dumps(saved) if state == "succeeded" else None)
            current = next(stages)
            state, held, primary = current
            reply = (self.primary_reply(request, state, include_result=state == "succeeded",
                                        text=json.dumps(saved)) if primary else self.reply(request, state))
            reply["job"]["held"] = held
            return reply

        with patch.object(remote.time, "sleep"):
            code, _ = self.run_client(["run", str(self.source), "--uniqueness", "-o", str(self.output)], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        lines = self.stdout.getvalue().splitlines()
        self.assertEqual(lines.count("Job: source-00001"), 1)
        self.assertEqual([line for line in lines if line.startswith("State:")], [
            "State: queued", "State: running", "State: pausing", "State: paused (held)",
            "State: paused", "State: running", "State: paused (held)", "State: running", "State: succeeded"])
        self.assertEqual([line for line in lines if line.startswith("Phase:")],
                         ["Phase: Solving", "Phase: Checking uniqueness"])
        self.assertIn("Active: 0.125 s; Elapsed: 0.500 s", lines)

    def test_status_displays_large_incumbent_upper_bound_gap_and_age(self):
        reply = self.reply({"op": "status"}, "running")
        reply["job"].update(best_score=76120831046, best_bound=76120831105, seconds_since_improvement=12.5)
        code, _ = self.run_client(["status", JOB], lambda _: reply)
        self.assertEqual(code, 0, self.stderr.getvalue())
        text = self.stdout.getvalue().replace(",", "")
        self.assertIn("Best score: 76120831046", text)
        self.assertIn("Upper bound: 76120831105", text)
        self.assertIn("Gap: 59", text)
        self.assertRegex(text, r"Last improvement: 12\.5\d* s ago")

    def test_status_requires_current_worker_progress_metadata(self):
        reply = self.reply({"op": "status"}, "running")
        for key in ("phase", "primary_available"):
            del reply["job"][key]
        code, _ = self.run_client(["status", JOB], lambda _: reply)
        self.assertEqual(code, 1)
        self.assertIn("invalid progress metadata", self.stderr.getvalue())
        self.assertNotIn("Best score:", self.stdout.getvalue())
        self.assertNotIn("Checking uniqueness", self.stdout.getvalue())

    def test_attached_progress_does_not_repeat_unchanged_numbers_when_age_increases(self):
        progress = remote.Progress()
        with contextlib.redirect_stdout(self.stdout):
            for bound, age in ((35, 0), (35, 5), (30, 10)):
                reply = self.reply({"op": "status"}, "running")
                reply["job"].update(best_score=21, best_bound=bound, seconds_since_improvement=age)
                progress.show(reply)
        text = self.stdout.getvalue().lower()
        self.assertEqual(text.count("35"), 1)
        self.assertEqual(text.count("30"), 1)

    def test_stop_with_output_retrieves_the_feasible_schedule_before_ack(self):
        text = self.solved().replace('"optimal"', '"feasible"')

        def respond(request):
            if request["op"] == "ping":
                return {**self.reply(request), "keep_best": True}
            if request["op"] == "stop":
                reply = self.reply(request, "running")
                reply["job"]["keep_best_requested"] = True
                return reply
            if request["op"] == "ack":
                self.assertEqual(self.output.read_text(), text)
                return {"ok": True, "instance": INSTANCE, "acknowledged": request["job_id"]}
            reply = self.reply(request, "succeeded", text if request["op"] == "result" else None)
            reply["job"]["outcome"] = "feasible"
            return reply

        with patch.object(remote.time, "sleep"):
            code, messenger = self.run_client(["stop", "1", "-o", str(self.output)],
                                              respond, auto_ping=False, auto_ack=False)
        self.assertEqual(code, 0, self.stderr.getvalue())
        operations = [request["op"] for request in messenger.requests]
        self.assertEqual(operations.count("stop"), 1)
        self.assertLess(operations.index("stop"), operations.index("result"))
        self.assertEqual(operations[-1], "ack")
        self.assertNotIn("cancel", operations)
        self.assertEqual(self.output.read_text(), text)

    def test_missing_keep_best_capability_is_rejected_before_changing_job(self):
        code, messenger = self.run_client(["stop", "1", "-o", str(self.output)],
                                          lambda _: self.fail("Do not stop without the advertised capability"))
        self.assertNotEqual(code, 0)
        self.assertEqual([r["op"] for r in messenger.requests], ["ping"])
        self.assertEqual(self.output.read_text(), "previous answer\n")

    def test_fast_solve_does_not_invent_running_or_uniqueness_progress(self):
        code, _ = self.run_client(
            ["run", str(self.source), "-o", str(self.output)],
            lambda request: self.reply(request, "queued" if request["op"] == "submit" else "succeeded",
                                       self.solved() if request["op"] == "result" else None))
        self.assertEqual(code, 0, self.stderr.getvalue())
        lines = self.stdout.getvalue().splitlines()
        self.assertEqual(lines.count("Job: source-00001"), 1)
        self.assertEqual([line for line in lines if line.startswith("State:")],
                         ["State: queued", "State: succeeded"])
        self.assertNotIn("Phase:", self.stdout.getvalue())

    def test_result_resolves_selector_once_and_binds_internal_identity(self):
        states = iter(("queued", "running", "succeeded"))

        def respond(request):
            if request["op"] == "result":
                return self.reply(request, text=self.solved())
            return self.reply(request, next(states))

        with patch.object(remote.time, "sleep"):
            code, messenger = self.run_client(["result", "00001", "-o", str(self.output)], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(messenger.requests, [{"op": "ping"},
            {"op": "status", "instance": INSTANCE, "job": "00001"},
            {"op": "status", "instance": INSTANCE, "job_id": JOB_ID},
            {"op": "status", "instance": INSTANCE, "job_id": JOB_ID},
            {"op": "result", "instance": INSTANCE, "job_id": JOB_ID},
            {"op": "ack", "instance": INSTANCE, "job_id": JOB_ID}])
        self.assertEqual(self.stdout.getvalue().count("Job: source-00001"), 1)
        self.assertEqual(self.output.read_text(), self.solved())

    def test_result_already_finished_fetches_the_answer_once(self):
        code, messenger = self.run_client(
            ["result", JOB, "-o", str(self.output)],
            lambda request: self.reply(request, text=self.solved()))
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual([request["op"] for request in messenger.requests], ["ping", "status", "result", "ack"])

    def test_solve_and_result_save_primary_then_wait_save_report_and_ack(self):
        saved = json.loads(self.solved())
        saved["solution"]["uniqueness"] = {"status": "multiple"}
        for command in ("result", "run"):
            stage = "solving"
            result_count = 0

            def respond(request):
                nonlocal stage, result_count
                if request["op"] == "submit":
                    return self.reply(request, "queued")
                if request["op"] == "result":
                    result_count += 1
                    if stage == "uniqueness":
                        return self.primary_reply(request)
                    self.assertEqual(self.output.read_text(), self.solved())
                    return self.primary_reply(request, "succeeded", json.dumps(saved))
                if stage == "solving":
                    stage = "uniqueness"
                    return self.primary_reply(request, include_result=False)
                self.assertEqual(self.output.read_text(), self.solved())
                stage = "final"
                return self.primary_reply(request, "succeeded", include_result=False)

            self.stdout.seek(0)
            self.stdout.truncate()
            self.output.write_text("previous answer\n")
            args = (["result", "1"] if command == "result" else
                    ["run", str(self.source), "--uniqueness"])
            with self.subTest(command=command), patch.object(remote.time, "sleep"):
                code, messenger = self.run_client(args + ["-o", str(self.output)], respond)
                self.assertEqual(code, 0, self.stderr.getvalue())
                self.assertEqual(result_count, 2)
                self.assertEqual(messenger.requests[-1]["op"], "ack")
                self.assertEqual(sum(r["op"] == "ack" for r in messenger.requests), 1)
                self.assertTrue(all("primary" not in r for r in messenger.requests))
                self.assertIn("Uniqueness: pending", self.stdout.getvalue())
                self.assertIn("Uniqueness: multiple", self.stdout.getvalue())
                self.assertEqual(json.loads(self.output.read_text()), saved)

    def test_detaching_after_primary_save_preserves_raw_json_without_ack(self):
        text = self.solved().replace('"simulation_duration":2', '"simulation_duration":2,"exact":1.00000000000000000001')
        for state in ("running", "paused", "cancelling"):
            self.stdout.seek(0)
            self.stdout.truncate()
            with self.subTest(state=state), patch.object(remote.time, "sleep", side_effect=KeyboardInterrupt):
                code, messenger = self.run_client(
                    ["result", "1", "-o", str(self.output)],
                    lambda request: self.primary_reply(request, state, text))
                self.assertEqual(code, 130, self.stderr.getvalue())
                self.assertEqual(self.output.read_text(), text)
                self.assertIn(f"State: {state}", self.stdout.getvalue())
                self.assertIn("Uniqueness: pending", self.stdout.getvalue())
                self.assertNotIn("State: succeeded", self.stdout.getvalue())
                self.assertFalse(any(r["op"] == "ack" for r in messenger.requests))

    def test_primary_survives_cancelled_or_failed_analysis_without_claiming_completion(self):
        for state in ("cancelled", "failed"):
            self.stdout.seek(0)
            self.stdout.truncate()
            with self.subTest(state=state):
                code, _ = self.run_client(
                    ["result", JOB, "-o", str(self.output)],
                    lambda request: self.primary_reply(request, state))
                self.assertEqual(code, 1, self.stderr.getvalue())
                self.assertEqual(self.output.read_text(), self.solved())
                self.assertIn(f"State: {state}", self.stdout.getvalue())
                self.assertIn("Uniqueness: unfinished", self.stdout.getvalue())
                self.assertNotIn("pending", self.stdout.getvalue())
                self.assertNotIn("State: succeeded", self.stdout.getvalue())

    def test_solve_failure_saves_completed_answer_then_acknowledges_outcome(self):
        for state in ("cancelled", "failed"):
            self.stdout.seek(0)
            self.stdout.truncate()
            with self.subTest(state=state):
                code, messenger = self.run_client(
                    ["run", str(self.source), "--uniqueness", "-o", str(self.output)],
                    lambda request: self.reply(request, "queued") if request["op"] == "submit" else
                    self.primary_reply(request, state, include_result=request["op"] == "result"))
                self.assertEqual(code, 1)
                self.assertEqual(self.output.read_text(), self.solved())
                self.assertIn("Uniqueness: unfinished", self.stdout.getvalue())
                self.assertIn(f"State: {state}", self.stdout.getvalue())
                self.assertEqual([r["op"] for r in messenger.requests],
                                 ["ping", "submit", "status", "result", "ack"])

    def test_result_saves_available_report_but_waits_for_process_exit_before_ack(self):
        saved = json.loads(self.solved())
        saved["solution"]["uniqueness"] = {"status": "unique"}
        terminal = False
        fetches = 0

        def respond(request):
            nonlocal terminal, fetches
            if request["op"] == "result":
                fetches += 1
            elif "job_id" in request:
                self.assertEqual(json.loads(self.output.read_text()), saved)
                terminal = True
            reply = self.primary_reply(request, "succeeded" if terminal else "running", json.dumps(saved))
            reply["job"]["uniqueness"] = "unique"
            return reply

        with patch.object(remote.time, "sleep"), patch.object(remote.os, "replace", wraps=remote.os.replace) as replace:
            code, messenger = self.run_client(["result", JOB, "-o", str(self.output)], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(fetches, 2)
        self.assertEqual(replace.call_count, 1)
        self.assertEqual(messenger.requests[-1]["op"], "ack")
        self.assertIn("Uniqueness: unique", self.stdout.getvalue())
        self.assertNotIn("pending", self.stdout.getvalue())
        self.assertIn("Phase: Uniqueness report ready", self.stdout.getvalue())

    def test_solve_reports_completed_analysis_when_publication_precedes_process_exit(self):
        report = json.loads(self.solved())
        report["solution"]["uniqueness"] = {"status": "multiple"}
        states = iter(("pending", "ready", "ready", "succeeded"))

        state = None

        def respond(request):
            nonlocal state
            if request["op"] == "submit":
                return self.reply(request, "queued")
            if request["op"] == "result":
                return self.primary_reply(request, "succeeded" if state == "succeeded" else "running",
                                          json.dumps(report) if state != "pending" else None)
            state = next(states)
            reply = self.primary_reply(request, "succeeded" if state == "succeeded" else "running",
                                       include_result=False)
            if state != "pending":
                reply["job"]["uniqueness"] = "multiple"
            return reply

        with patch.object(remote.time, "sleep"):
            code, _ = self.run_client(["run", str(self.source), "--uniqueness", "-o", str(self.output)], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual([line for line in self.stdout.getvalue().splitlines() if line.startswith("Phase:")],
                         ["Phase: Checking uniqueness", "Phase: Uniqueness report ready"])

    def test_missing_or_wrong_result_stage_and_metadata_preserve_output(self):
        request = {"op": "result"}
        invalid = []
        for changes in ({"result_kind": None}, {"result_kind": "invented"}, {"result_kind": "final"},
                        {"problem_json": None}):
            invalid.append(dict(self.primary_reply(request), **changes))
        missing = self.primary_reply(request)
        del missing["result_kind"]
        invalid.append(missing)
        missing = self.primary_reply(request, include_result=False)
        invalid.append(missing)
        invalid.append(dict(missing, result_kind="primary"))
        invalid.append(dict(self.reply(request, text=self.solved()), result_kind="primary"))
        invalid.append(self.reply(request))
        for metadata in ({"objective": 27}, {"outcome": "feasible"}, {"settings": {}}, {"uniqueness": "multiple"}):
            reply = self.primary_reply(request)
            reply["job"].update(metadata)
            invalid.append(reply)
        for reply in invalid:
            with self.subTest(reply=reply):
                code, _ = self.run_client(["result", JOB, "-o", str(self.output)], lambda _: reply)
                self.assertEqual(code, 1)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")
                self.assertNotIn("Traceback", self.stderr.getvalue())
        for command in ("run", "result"):
            def regress(request):
                if request["op"] == "submit":
                    return self.reply(request, "queued")
                if request["op"] == "status":
                    return self.reply(request, "succeeded")
                return (self.primary_reply(request) if command == "run" else
                        self.reply(request, "running"))

            args = ["run", str(self.source), "--uniqueness"] if command == "run" else ["result", JOB]
            with self.subTest(command=command), patch.object(remote.time, "sleep"):
                code, _ = self.run_client(args + ["-o", str(self.output)], regress)
                self.assertEqual(code, 1)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")

    def test_result_after_success_still_requires_requested_uniqueness_report(self):
        code, _ = self.run_client(
            ["result", JOB, "-o", str(self.output)],
            lambda request: self.primary_reply(request, "succeeded"))
        self.assertEqual(code, 1)
        self.assertIn("missing uniqueness metadata", self.stderr.getvalue())
        self.assertEqual(self.output.read_bytes(), b"previous answer\n")

    def test_final_feasible_answer_is_still_a_valid_completed_result(self):
        text = self.solved().replace('"optimal"', '"feasible"')

        def respond(request):
            reply = self.reply(request, text=text)
            reply["job"]["outcome"] = "feasible"
            return reply

        code, _ = self.run_client(["result", JOB, "-o", str(self.output)], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(self.output.read_text(), text)
        self.assertIn("feasible: utility 26", self.stdout.getvalue())
        self.assertNotIn("Result: completed primary answer", self.stdout.getvalue())

    def test_result_rejects_invalid_or_mismatched_saved_bounds_before_ack(self):
        for raw_bound, advertised in (("25", None), ("25.999999999999999999", 26),
                                      ("1e500", None), ("true", None), ("null", 30), ("30", 31)):
            with self.subTest(bound=raw_bound, advertised=advertised):
                text = self.solved().replace('"objective":26', f'"objective":26,"best_bound":{raw_bound}')

                def respond(request):
                    reply = self.reply(request, text=text)
                    if advertised is not None:
                        reply["job"]["best_bound"] = advertised
                    return reply

                code, messenger = self.run_client(["result", JOB, "-o", str(self.output)], respond)
                self.assertEqual(code, 1)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")
                self.assertNotIn("ack", [req["op"] for req in messenger.requests])

    def test_result_accepts_valid_fractional_and_legacy_unreported_bounds(self):
        source = self.solved().replace('"optimal"', '"feasible"')
        text = source.replace('"objective":26', '"objective":26,"best_bound":26.5')
        for advertised in (True, False):
            with self.subTest(advertised=advertised):
                def respond(request):
                    reply = self.reply(request, text=text)
                    reply["job"]["outcome"] = "feasible"
                    if advertised:
                        reply["job"]["best_bound"] = 26.5
                    return reply

                code, _ = self.run_client(["result", JOB, "-o", str(self.output)], respond)
                self.assertEqual(code, 0, self.stderr.getvalue())
                self.assertEqual(self.output.read_text(), text)

    def test_status_and_list_identify_pending_primary_and_phase(self):
        reply = self.primary_reply({"op": "status"}, "paused", include_result=False)
        reply["job"]["held"] = True
        code, _ = self.run_client(["status", JOB], lambda _: reply)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertIn("Phase: Checking uniqueness", self.stdout.getvalue())
        self.assertIn("Answer: available", self.stdout.getvalue())
        self.assertIn("Utility: 26", self.stdout.getvalue())
        code, _ = self.run_client(["list"], lambda _: {"ok": True, "instance": INSTANCE, "jobs": [reply["job"]]})
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertRegex(self.stdout.getvalue(), r"paused \(held\) / uniqueness\s+0\s+26")

    def test_missing_or_inconsistent_progress_metadata_is_a_clean_error(self):
        valid = self.primary_reply({"op": "status"}, include_result=False)
        invalid = []
        for field in ("phase", "primary_available"):
            reply = {**valid, "job": dict(valid["job"])}
            del reply["job"][field]
            invalid.append(reply)
        for changes in ({"phase": []}, {"phase": "invented"}, {"primary_available": 1},
                        {"primary_available": False}, {"objective": True}, {"outcome": "feasible"},
                        {"settings": {"uniqueness": False}}, {"state": "cancelled"}):
            invalid.append({**valid, "job": {**valid["job"], **changes}})
        for reply in invalid:
            with self.subTest(reply=reply):
                code, _ = self.run_client(["status", JOB], lambda _: reply)
                self.assertEqual(code, 1)
                self.assertNotIn("Traceback", self.stderr.getvalue())

    def test_wait_rejects_restarted_or_replaced_job_without_saving(self):
        for field in ("instance", "job_id"):
            calls = 0

            def respond(request):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return self.reply(request, "running")
                reply = self.reply(request, text=self.solved())
                if field == "instance":
                    reply["instance"] = "b" * 32
                else:
                    reply["job"]["job_id"] = "e" * 32
                return reply

            with self.subTest(field=field), patch.object(remote.time, "sleep"):
                code, messenger = self.run_client(["result", "1", "-o", str(self.output)], respond)
                self.assertEqual(code, 1)
                self.assertEqual(messenger.requests[-1]["job_id"], JOB_ID)
                self.assertEqual(messenger.requests[-1]["instance"], INSTANCE)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")

    def test_interrupting_reattached_wait_keeps_job_and_prints_known_name(self):
        with patch.object(remote.time, "sleep", side_effect=KeyboardInterrupt):
            code, messenger = self.run_client(
                ["result", "1", "-o", str(self.output)],
                lambda request: self.reply(request, "running"))
        self.assertEqual(code, 130)
        self.assertIn("source-00001 was not cancelled", self.stderr.getvalue())
        self.assertEqual([request["op"] for request in messenger.requests], ["ping", "status"])
        self.assertEqual(self.output.read_bytes(), b"previous answer\n")

    def test_uniqueness_is_requested_saved_and_displayed_plainly(self):
        saved = json.loads(self.solved())
        saved["solution"]["uniqueness"] = {"status": "multiple", "elapsed_seconds": 0.1}

        def respond(request):
            reply = self.reply(request, "queued" if request["op"] == "submit" else "succeeded",
                               text=json.dumps(saved) if request["op"] == "result" else None)
            if request["op"] == "result":
                reply["job"]["uniqueness"] = "multiple"
            return reply

        code, messenger = self.run_client(
            ["run", str(self.source), "--uniqueness", "-o", str(self.output)], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertIs(messenger.requests[1]["settings"]["uniqueness"], True)
        self.assertEqual(json.loads(self.output.read_text()), saved)
        self.assertIn("optimal: utility 26", self.stdout.getvalue())
        self.assertIn("Uniqueness: multiple", self.stdout.getvalue())
        self.assertNotIn(INSTANCE, self.stdout.getvalue())
        self.assertNotIn(messenger.requests[1]["job_id"], self.stdout.getvalue())

    def test_missing_or_invalid_requested_uniqueness_preserves_existing_output(self):
        for report in (None, {}, {"status": "invented"}, {"status": True}):
            saved = json.loads(self.solved())
            if report is not None:
                saved["solution"]["uniqueness"] = report

            def respond(request):
                return self.reply(request, "queued" if request["op"] == "submit" else "succeeded",
                                  text=json.dumps(saved) if request["op"] == "result" else None)

            with self.subTest(report=report):
                code, _ = self.run_client(
                    ["run", str(self.source), "--uniqueness", "-o", str(self.output)], respond)
                self.assertEqual(code, 1)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")

    def test_failed_result_cannot_overwrite_output_with_inherited_solution(self):
        def respond(request):
            result = self.reply(request, state="failed", text=self.solved())
            result["job"].update(exit_code=1, outcome="invalid_model", stderr="Bad current requirements")
            return result

        code, messenger = self.run_client(["result", JOB, "-o", str(self.output)], respond)
        self.assertEqual(code, 1)
        self.assertEqual(self.output.read_bytes(), b"previous answer\n")
        self.assertIn("Bad current requirements", self.stderr.getvalue())
        self.assertEqual([r["op"] for r in messenger.requests], ["ping", "status", "result"])

    def test_unfinished_result_waits_and_interrupt_preserves_existing_output(self):
        for state in ("queued", "running", "paused", "cancelling"):
            with self.subTest(state=state), patch.object(remote.time, "sleep", side_effect=KeyboardInterrupt):
                code, messenger = self.run_client(
                    ["result", JOB, "-o", str(self.output)],
                    lambda request: self.reply(request, state=state))
                self.assertEqual(code, 130)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")
                self.assertEqual([r["op"] for r in messenger.requests], ["ping", "status"])
        for state in ("cancelled", "failed"):
            with self.subTest(state=state):
                code, messenger = self.run_client(
                    ["result", JOB, "-o", str(self.output)],
                    lambda request: self.reply(request, state=state))
                self.assertEqual(code, 1)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")
                self.assertEqual([r["op"] for r in messenger.requests], ["ping", "status", "result", "ack"])

    def test_malformed_job_or_solution_is_a_clean_error_without_output_change(self):
        malformed = [
            {"ok": True, "instance": INSTANCE, "job": None},
            {"ok": True, "instance": INSTANCE, "job": []},
            {"ok": True, "instance": INSTANCE, "job": {"job_id": JOB_ID, "state": "succeeded"}},
        ]
        for solution in (None, [], {"status": "optimal", "objective": True},
                         {"status": "unknown", "objective": 26}):
            malformed.append(self.reply({"op": "result", "job_id": JOB_ID},
                                        text=json.dumps({"solution": solution})))
        for value in malformed:
            with self.subTest(reply=value):
                code, _ = self.run_client(["result", JOB, "-o", str(self.output)], lambda _: value)
                self.assertEqual(code, 1)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")
                self.assertNotIn("Traceback", self.stderr.getvalue())

    def test_wrong_instance_or_job_reply_is_rejected_without_saving(self):
        for field in ("instance", "name", "number"):
            def respond(request):
                result = self.reply(request, text=self.solved())
                if field == "instance":
                    result["instance"] = "b" * 32
                elif field == "name":
                    result["job"].update(name="other-00001", filename="other.json")
                else:
                    result["job"].update(number=2, name="source-00002")
                return result

            with self.subTest(field=field):
                code, _ = self.run_client(["result", JOB, "-o", str(self.output)], respond)
                self.assertEqual(code, 1)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")

    def test_two_clients_can_save_identical_result_to_the_same_path(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "answer.json"
            path.write_text("previous answer\n")
            first = remote.OutputFile(path)
            second = remote.OutputFile(path)
            first.save('{"solution": "same checked answer"}\n')
            second.save('{"solution": "same checked answer"}\n')
            self.assertEqual(first.before, second.before)
            path.write_text("a different user edit\n")
            with self.assertRaises(remote.RemoteError):
                second.save('{"solution": "same checked answer"}\n')
            self.assertEqual(path.read_text(), "a different user edit\n")

    def test_concurrent_user_edit_wins_over_arriving_remote_result(self):
        def respond(request):
            self.output.write_bytes(b"user edit while solving\n")
            return self.reply(request, text=self.solved())

        code, messenger = self.run_client(["result", JOB, "-o", str(self.output)], respond)
        self.assertEqual(code, 1)
        self.assertEqual(self.output.read_bytes(), b"user edit while solving\n")
        self.assertIn("Output changed", self.stderr.getvalue())
        self.assertFalse(any(r["op"] in {"cancel", "ack"} for r in messenger.requests))
        self.assertFalse(list(self.folder.glob(".remote-*")))

    def test_success_atomically_replaces_output_and_keeps_permissions(self):
        self.output.chmod(0o640)
        inode = self.output.stat().st_ino
        code, _ = self.run_client(
            ["result", JOB, "-o", str(self.output)],
            lambda request: self.reply(request, text=self.solved()))
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(self.output.read_text(), self.solved())
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o640)
        self.assertNotEqual(inode, self.output.stat().st_ino)
        self.assertFalse(list(self.folder.glob(".remote-*")))

    def test_filesystem_save_failure_preserves_output_and_removes_temporary_file(self):
        with patch.object(remote.os, "replace", side_effect=OSError("replacement failed")):
            code, messenger = self.run_client(
                ["result", JOB, "-o", str(self.output)],
                lambda request: self.reply(request, text=self.solved()))
        self.assertEqual(code, 1)
        self.assertEqual(self.output.read_bytes(), b"previous answer\n")
        self.assertFalse(list(self.folder.glob(".remote-*")))
        self.assertFalse(any(r["op"] == "ack" for r in messenger.requests))

    def test_lost_acceptance_reply_directs_user_to_list_without_exposing_internal_ids(self):
        def respond(request):
            if request["op"] == "submit":
                raise remote.RemoteError("acceptance reply timed out")
            return self.reply(request)

        code, messenger = self.run_client(["run", str(self.source), "-o", str(self.output)], respond)
        self.assertEqual(code, 1)
        submit = messenger.requests[-1]
        self.assertNotIn(INSTANCE, self.stdout.getvalue() + self.stderr.getvalue())
        self.assertNotIn(submit["job_id"], self.stdout.getvalue() + self.stderr.getvalue())
        self.assertIn("acceptance is uncertain", self.stderr.getvalue())
        self.assertIn("orcas-remote list", self.stderr.getvalue())
        self.assertNotIn("Job:", self.stdout.getvalue())
        self.assertNotIn("Accepted by", self.stdout.getvalue())
        self.assertEqual([r["op"] for r in messenger.requests], ["ping", "submit"])

    def test_explicit_submission_rejection_is_distinct_from_lost_acknowledgement(self):
        code, _ = self.run_client(["run", str(self.source), "-o", str(self.output)], lambda request: {
            "ok": False, "instance": INSTANCE, "error": "capacity", "message": "Worker is full"})
        self.assertEqual(code, 1)
        self.assertIn("capacity: Worker is full", self.stderr.getvalue())
        self.assertNotIn("uncertain", self.stderr.getvalue())
        self.assertNotIn("Accepted", self.stdout.getvalue())

    def test_oversized_acceptance_reply_still_requires_checking_the_job_list(self):
        code, _ = self.run_client(["run", str(self.source), "-o", str(self.output)], lambda request: {
            "ok": False, "instance": INSTANCE, "error": "reply_too_large", "message": "The reply is too large"})
        self.assertEqual(code, 1)
        self.assertIn("acceptance is uncertain", self.stderr.getvalue())
        self.assertIn("orcas-remote list", self.stderr.getvalue())

    def test_interrupt_before_acceptance_points_to_list_without_a_fake_job_name(self):
        def respond(request):
            raise KeyboardInterrupt

        code, messenger = self.run_client(["run", str(self.source), "-o", str(self.output)], respond)
        self.assertEqual(code, 130)
        self.assertIn("orcas-remote list", self.stderr.getvalue())
        self.assertNotIn("Job:", self.stdout.getvalue())
        self.assertNotIn(messenger.requests[-1]["job_id"], self.stderr.getvalue())

    def test_unreachable_worker_does_not_send_a_submission(self):
        def respond(request):
            raise remote.RemoteError("Worker did not reply")

        code, messenger = self.run_client(["run", str(self.source), "-o", str(self.output)], respond, auto_ping=False)
        self.assertEqual(code, 1)
        self.assertEqual(messenger.requests, [{"op": "ping"}])
        self.assertNotIn("uncertain", self.stderr.getvalue())
        self.assertNotIn("Job:", self.stdout.getvalue())

    def test_interrupting_client_wait_never_sends_remote_cancellation(self):
        def respond(request):
            if request["op"] == "status":
                raise KeyboardInterrupt
            return self.reply(request, state="running")

        code, messenger = self.run_client(["run", str(self.source), "-o", str(self.output)], respond)
        self.assertEqual(code, 130)
        self.assertIn("not cancelled", self.stderr.getvalue())
        self.assertEqual(self.output.read_bytes(), b"previous answer\n")
        self.assertEqual([r["op"] for r in messenger.requests], ["ping", "submit", "status"])

    def test_cli_help_and_dependency_error_work_without_optional_packages(self):
        result = subprocess.run([sys.executable, "-S", str(PROGRAM), "--help"],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        for command in ("worker", "list", "pause", "resume", "priority"):
            self.assertIn(command, result.stdout)
        with patch.dict(sys.modules, {"agent_messenger": None}), \
                contextlib.redirect_stderr(self.stderr):
            self.assertEqual(remote.main(["list"]), 1)
        self.assertIn("./install.py --remote-only", self.stderr.getvalue())
        self.assertNotIn("Traceback", self.stderr.getvalue())

    def test_removed_commands_and_switches_are_rejected_before_connecting(self):
        arguments = [[command] for command in ("submit", "ping", "forget", "solve", "configure", "snapshot", "switch")]
        arguments += [["stop", "1", "--keep-best"], ["status", "1", "--watch"], ["list", "--watch"]]
        arguments += [["result", "1", option, "-o", str(self.output)] for option in ("--wait", "--primary")]
        arguments += [["run", str(self.source), "-o", str(self.output), option, value]
                      for option, value in (("--prefix", "custom"), ("--name", "client"))]
        arguments += [["worker", "--max-document-bytes", "1000"], ["worker", "--prefix", "custom"]]
        for args in arguments:
            with self.subTest(args=args), patch.object(remote, "connection") as connection, \
                    contextlib.redirect_stderr(self.stderr):
                with self.assertRaises(SystemExit) as error:
                    remote.main(args)
                self.assertEqual(error.exception.code, 2)
                connection.assert_not_called()
        self.assertEqual(remote.parser().parse_args(["worker", "--name", "other"]).name, "other")

    def test_cleanup_occurs_only_after_saved_answer_and_reported_outcome(self):
        def respond(request):
            if request["op"] == "ack":
                self.assertEqual(self.output.read_text(), self.solved())
                self.assertIn(f"Saved: {self.output}", self.stdout.getvalue())
                return {"ok": True, "instance": INSTANCE, "acknowledged": request["job_id"]}
            return self.reply(request, text=self.solved())

        code, messenger = self.run_client(["result", "1", "-o", str(self.output)], respond, auto_ack=False)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(messenger.requests[-1], {"op": "ack", "instance": INSTANCE, "job_id": JOB_ID})

    def test_failed_output_reporting_does_not_acknowledge_delivery(self):
        class BrokenOutput(io.StringIO):
            def flush(self):
                if "Active:" in self.getvalue():
                    raise BrokenPipeError("output reader disconnected")

        for state in ("succeeded", "failed"):
            self.stdout = BrokenOutput()
            with self.subTest(state=state):
                code, messenger = self.run_client(
                    ["result", "1", "-o", str(self.output)],
                    lambda request: self.reply(request, state,
                                               self.solved() if state == "succeeded" else None))
                self.assertEqual(code, 1)
                self.assertFalse(any(r["op"] == "ack" for r in messenger.requests))
                self.assertIn("output reader disconnected", self.stderr.getvalue())

    def test_lost_cleanup_reply_retries_same_identity_without_resubmission(self):
        attempts = 0

        def respond(request):
            nonlocal attempts
            if request["op"] == "ack":
                attempts += 1
                self.assertEqual(self.output.read_text(), self.solved())
                if attempts == 1:
                    raise remote.RemoteError("reply lost after deletion")
                return {"ok": True, "instance": INSTANCE, "acknowledged": request["job_id"]}
            return self.reply(request, text=self.solved())

        code, messenger = self.run_client(["result", "1", "-o", str(self.output)], respond, auto_ack=False)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(attempts, 2)
        self.assertEqual(messenger.requests[-1], messenger.requests[-2])
        self.assertNotIn("not confirmed", self.stderr.getvalue())
        self.assertFalse(any(r["op"] == "submit" for r in messenger.requests))

    def test_unconfirmed_cleanup_does_not_invalidate_saved_answer(self):
        for fault in (remote.RemoteError("disconnected"), KeyboardInterrupt(),
                      {"ok": True, "instance": "b" * 32, "acknowledged": JOB_ID},
                      {"ok": True, "instance": INSTANCE, "acknowledged": "e" * 32}):
            def respond(request):
                if request["op"] == "ack":
                    if isinstance(fault, BaseException):
                        raise fault
                    return fault
                return self.reply(request, text=self.solved())

            with self.subTest(fault=fault):
                code, messenger = self.run_client(["result", "1", "-o", str(self.output)], respond, auto_ack=False)
                self.assertEqual(code, 0)
                self.assertEqual(self.output.read_text(), self.solved())
                self.assertIn("cleanup was not confirmed", self.stderr.getvalue())
                self.assertLessEqual(sum(r["op"] == "ack" for r in messenger.requests), 2)
                self.assertTrue(all(r.get("instance", INSTANCE) == INSTANCE for r in messenger.requests))

    def test_external_edit_between_primary_and_final_prevents_save_and_cleanup(self):
        final = json.loads(self.solved())
        final["solution"]["uniqueness"] = {"status": "multiple"}
        terminal = False

        def respond(request):
            nonlocal terminal
            if request["op"] == "status" and "job_id" in request:
                self.assertEqual(self.output.read_text(), self.solved())
                self.output.write_text("user edit after completed answer\n")
                terminal = True
            return self.primary_reply(request, "succeeded" if terminal else "running",
                                      json.dumps(final) if terminal else None)

        with patch.object(remote.time, "sleep"):
            code, messenger = self.run_client(["result", "1", "-o", str(self.output)], respond)
        self.assertEqual(code, 1)
        self.assertEqual(self.output.read_text(), "user edit after completed answer\n")
        self.assertIn("Output changed", self.stderr.getvalue())
        self.assertFalse(any(r["op"] == "ack" for r in messenger.requests))

    def test_failed_final_save_keeps_completed_primary_and_does_not_ack(self):
        final = json.loads(self.solved())
        final["solution"]["uniqueness"] = {"status": "multiple"}
        terminal = False
        replace = remote.os.replace
        saves = 0

        def save(source, destination):
            nonlocal saves
            saves += 1
            if saves == 2:
                raise OSError("final write failed")
            return replace(source, destination)

        def respond(request):
            nonlocal terminal
            if request["op"] == "status" and "job_id" in request:
                terminal = True
            return self.primary_reply(request, "succeeded" if terminal else "running",
                                      json.dumps(final) if terminal else None)

        with patch.object(remote.time, "sleep"), patch.object(remote.os, "replace", side_effect=save):
            code, messenger = self.run_client(["result", "1", "-o", str(self.output)], respond)
        self.assertEqual(code, 1)
        self.assertEqual(self.output.read_text(), self.solved())
        self.assertFalse(any(r["op"] == "ack" for r in messenger.requests))
        self.assertFalse(list(self.folder.glob(".remote-*")))

    def test_terminal_result_arriving_during_primary_fetch_is_saved_and_acknowledged_once(self):
        final = json.loads(self.solved())
        final["solution"]["uniqueness"] = {"status": "unique"}

        def respond(request):
            return self.primary_reply(request, "succeeded" if request["op"] == "result" else "running",
                                      json.dumps(final))

        with patch.object(remote.os, "replace", wraps=remote.os.replace) as replace:
            code, messenger = self.run_client(["result", "1", "-o", str(self.output)], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(replace.call_count, 1)
        self.assertEqual([r["op"] for r in messenger.requests], ["ping", "status", "result", "ack"])
        self.assertEqual(json.loads(self.output.read_text()), final)

    def test_invalid_numeric_options_fail_before_connecting(self):
        for option, values in (("--request-timeout", ["0", "-1", "nan", "inf"]),
                               ("--time-limit", ["-1", "nan", "inf", "1.5", "2147483648"]),
                               ("--priority", ["-1", "1.5", "2147483648"]),
                               ("--threads", ["-1", "1.5", "2147483648"])):
            for value in values:
                with self.subTest(option=option, value=value), \
                        patch.object(remote, "connection") as connection, \
                        contextlib.redirect_stderr(self.stderr):
                    with self.assertRaises(SystemExit) as error:
                        remote.main(["run", str(self.source), "-o", str(self.output), option, value])
                    self.assertEqual(error.exception.code, 2)
                    connection.assert_not_called()

    def test_priority_change_rejects_invalid_values_before_connecting(self):
        for value in ("-1", "1.5", "2147483648"):
            with self.subTest(value=value), patch.object(remote, "connection") as connection, \
                    contextlib.redirect_stderr(self.stderr):
                with self.assertRaises(SystemExit) as error:
                    remote.main(["priority", JOB, value])
                self.assertEqual(error.exception.code, 2)
                connection.assert_not_called()

    def test_queue_uses_live_scores_and_preserves_zero_negative_and_missing_values(self):
        jobs = []
        for number, progress in enumerate(({"best_score": 0, "best_bound": 0},
                                            {"best_score": -34, "best_bound": -32},
                                            {"best_bound": 0}), 1):
            job = self.reply({"op": "status", "job_id": str(number) * 32}, "running")["job"]
            job.update(number=number, name=f"source-{number:05d}", **progress)
            jobs.append(job)
        code, _ = self.run_client(["list"], lambda _: {"ok": True, "instance": INSTANCE, "jobs": jobs})
        self.assertEqual(code, 0, self.stderr.getvalue())
        lines = self.stdout.getvalue()
        self.assertRegex(lines, r"source-00001\s+running / solving\s+0\s+0\s+0\s+0\s+0.1s")
        self.assertRegex(lines, r"source-00002\s+running / solving\s+0\s+-34\s+-32\s+2\s+0.1s")
        self.assertRegex(lines, r"source-00003\s+running / solving\s+0\s+-\s+0\s+-\s+0.1s")
        self.assertNotIn("ANSWER", lines)

    def test_default_queue_retains_terminal_jobs_until_delivery(self):
        job = self.reply({"op": "status"})["job"]
        code, _ = self.run_client(["list"], lambda _: {"ok": True, "instance": INSTANCE, "jobs": [job]})
        self.assertEqual(code, 0)
        self.assertIn(JOB, self.stdout.getvalue())

    def test_live_status_only_observes_and_exits_on_terminal_state(self):
        states = iter(("running", "paused", "succeeded"))
        with patch.object(remote.time, "sleep"):
            code, messenger = self.run_client(["status", "1", "--live"],
                                               lambda request: self.reply(request, next(states)))
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual([r["op"] for r in messenger.requests], ["ping", "status", "status", "status"])
        self.assertEqual(messenger.requests[1]["job"], "1")
        self.assertTrue(all(r.get("job_id") == JOB_ID for r in messenger.requests[2:]))
        self.assertEqual(self.output.read_bytes(), b"previous answer\n")
        self.assertNotIn("Saved:", self.stdout.getvalue())

    def test_benchmark_report_preserves_imports_without_a_feasible_answer(self):
        report = self.folder / "measurement.json"

        def respond(request):
            state = "running" if request["op"] == "submit" else "failed"
            reply = self.reply(request, state)
            reply["job"].update(outcome="unknown", best_bound=400,
                                cooperative={"strategy": "bounds", "sharing": {"imported_bounds": 5}})
            return reply

        with patch.object(remote.time, "sleep"):
            code, messenger = self.run_client(["run", str(self.source), "--report-file", str(report),
                                                "-o", str(self.output)], respond)
        self.assertEqual(code, 1)
        evidence = json.loads(report.read_text())
        self.assertEqual(evidence["instance"], INSTANCE)
        self.assertEqual(evidence["job"]["state"], "failed")
        self.assertEqual(evidence["job"]["outcome"], "unknown")
        self.assertEqual(evidence["job"]["cooperative"]["sharing"]["imported_bounds"], 5)
        self.assertEqual(evidence["monitoring"]["interruptions"], 0)
        self.assertEqual(self.output.read_bytes(), b"previous answer\n")
        self.assertEqual(messenger.requests[-1]["op"], "ack")

    def test_benchmark_receipt_survives_detaching_before_first_status(self):
        report = self.folder / "receipt.json"

        def respond(request):
            if request["op"] == "status":
                raise KeyboardInterrupt
            return self.reply(request, "running")

        with patch.object(remote.time, "sleep"):
            code, messenger = self.run_client(["run", str(self.source), "--report-file", str(report),
                                                "-o", str(self.output)], respond)
        self.assertEqual(code, 130)
        evidence = json.loads(report.read_text())
        self.assertEqual(evidence["instance"], INSTANCE)
        self.assertEqual(evidence["job"]["job_id"], messenger.requests[1]["job_id"])
        self.assertEqual(evidence["job"]["state"], "running")
        self.assertFalse(any(item["op"] in {"cancel", "stop", "ack"} for item in messenger.requests))

    def test_benchmark_reattachment_rejects_reused_number_on_new_worker_session(self):
        code, messenger = self.run_client(["result", "1", "--expected-instance", "b" * 32,
                                           "-o", str(self.output)], lambda request: self.reply(request))
        self.assertEqual(code, 1)
        self.assertIn("Worker session changed", self.stderr.getvalue())
        self.assertEqual([item["op"] for item in messenger.requests], ["ping"])
        self.assertEqual(self.output.read_bytes(), b"previous answer\n")

    def test_benchmark_report_counts_monitoring_recovery_without_resubmission(self):
        report = self.folder / "recovered.json"
        polls = 0

        def respond(request):
            nonlocal polls
            if request["op"] == "submit":
                return self.reply(request, "running")
            if request["op"] == "status":
                polls += 1
                if polls == 1:
                    raise TimeoutError("late reply")
            return self.reply(request, text=self.solved() if request["op"] == "result" else None)

        with patch.object(remote.time, "sleep"):
            code, messenger = self.run_client(["run", str(self.source), "--report-file", str(report),
                                                "-o", str(self.output)], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        evidence = json.loads(report.read_text())
        self.assertEqual(evidence["monitoring"]["interruptions"], 1)
        self.assertEqual(evidence["monitoring"]["recoveries"], 1)
        self.assertGreater(evidence["monitoring"]["request_count"], 1)
        self.assertEqual(sum(item["op"] == "submit" for item in messenger.requests), 1)

    def test_benchmark_report_cannot_replace_the_problem(self):
        original = self.source.read_bytes()
        with patch.object(remote, "connection") as connection, contextlib.redirect_stderr(self.stderr):
            code = remote.main(["run", str(self.source), "--report-file", str(self.source)])
        self.assertEqual(code, 1)
        self.assertEqual(self.source.read_bytes(), original)
        connection.assert_not_called()

    def test_benchmark_existing_report_blocks_submission_and_retains_resume_history(self):
        path = self.folder / "report.json"
        args = remote.argparse.Namespace(worker="worker-a")
        reply = self.reply({"op": "status"}, "running")
        remote.RunReport(path).save(args, reply)
        with patch.object(remote, "connection") as connection, contextlib.redirect_stderr(self.stderr):
            self.assertEqual(remote.main(["run", str(self.source), "--report-file", str(path)]), 1)
        connection.assert_not_called()
        for pid in (100, 101):
            attached = remote.RunReport(path, allow_existing=True)
            reply["job"]["pid"] = pid
            attached.save(args, reply)
        saved = json.loads(path.read_text())
        self.assertEqual(len(saved["history"]), 2)
        self.assertEqual(saved["job"]["pid"], 101)
        self.assertEqual(saved["history"][1]["observations"][0]["pid"], 100)

    def test_live_status_reconnects_exact_job_and_worker_without_ack_or_resubmission(self):
        polls = 0

        def respond(request):
            nonlocal polls
            polls += 1
            if polls in (2, 3):
                raise TimeoutError("worker did not reply")
            return self.reply(request, "running" if polls == 1 else "succeeded")

        with patch.object(remote.time, "sleep"):
            code, messenger = self.run_client(["status", "1", "--live"], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual([r["op"] for r in messenger.requests],
                         ["ping", "status", "status", "ping", "status", "ping", "status"])
        self.assertEqual(messenger.requests[2], messenger.requests[4])
        self.assertEqual(messenger.requests[2], messenger.requests[6])
        self.assertEqual(self.stderr.getvalue().count("Monitoring interrupted:"), 1)
        self.assertIn("Last-known state is stale", self.stderr.getvalue())
        self.assertEqual(self.stdout.getvalue().count("Monitoring resumed:"), 1)
        self.assertRegex(self.stderr.getvalue(), r"\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]")
        self.assertIn("same worker session", self.stdout.getvalue())
        self.assertIn("s of retries", self.stdout.getvalue())
        self.assertNotIn("Connection lost", self.stderr.getvalue())

    def test_live_monitor_reconnect_stops_if_worker_restarted(self):
        pings = 0

        def respond(request):
            nonlocal pings
            if request["op"] == "ping":
                pings += 1
                return {**self.reply(request), "instance": INSTANCE if pings == 1 else "b" * 32}
            if "job_id" in request:
                raise TimeoutError("disconnected")
            return self.reply(request, "running")

        with patch.object(remote.time, "sleep"):
            code, messenger = self.run_client(["status", "1", "--live"], respond, auto_ping=False)
        self.assertEqual(code, 1)
        self.assertIn("worker restarted", self.stderr.getvalue())
        self.assertEqual(messenger.requests[-1], {"op": "ping"})
        self.assertFalse(any(r["op"] in {"submit", "ack", "cancel"} for r in messenger.requests))

    def test_live_queue_interrupt_only_detaches(self):
        with patch.object(remote.time, "sleep", side_effect=KeyboardInterrupt):
            code, messenger = self.run_client(["list", "--live"],
                                               lambda _: {"ok": True, "instance": INSTANCE, "jobs": []})
        self.assertEqual(code, 130)
        self.assertEqual([r["op"] for r in messenger.requests], ["ping", "list"])
        self.assertIn("No jobs.", self.stdout.getvalue())

    def test_get_snapshot_does_not_ack_stop_or_compare_a_newer_live_score(self):
        snapshots = 0
        text = '{"solution":{"status":"feasible","objective":25,"best_bound":30}}'

        def respond(request):
            nonlocal snapshots
            if request["op"] == "ping":
                return {**self.reply(request), "snapshot": True}
            reply = self.reply(request, "running")
            reply["job"].update(best_score=26, best_bound=30)
            if request["op"] == "snapshot":
                snapshots += 1
                reply["snapshot_state"] = "pending" if snapshots == 1 else "ready"
                if snapshots > 1:
                    reply["problem_json"] = text
            return reply

        with patch.object(remote.time, "sleep"):
            code, messenger = self.run_client(["get", "1", "-o", str(self.output)], respond, auto_ping=False)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(self.output.read_text(), text)
        self.assertEqual([r["op"] for r in messenger.requests], ["ping", "status", "snapshot", "snapshot"])
        self.assertEqual(messenger.requests[-1], messenger.requests[-2])
        self.assertIn("This copy did not stop or deliver the job", self.stdout.getvalue())

    def test_get_requires_capability_and_preserves_existing_output_on_invalid_copy(self):
        code, messenger = self.run_client(["get", "1", "-o", str(self.output)],
                                           lambda _: self.fail("Must reject before querying the job"))
        self.assertEqual(code, 1)
        self.assertEqual([r["op"] for r in messenger.requests], ["ping"])
        for text in ('{"solution":{"status":"feasible","objective":true}}',
                     '{"solution":{"status":"feasible","objective":10,"best_bound":9}}'):
            def respond(request):
                if request["op"] == "ping":
                    return {**self.reply(request), "snapshot": True}
                reply = self.reply(request, "running")
                if request["op"] == "snapshot":
                    reply.update(snapshot_state="ready", problem_json=text)
                return reply
            with self.subTest(text=text):
                code, messenger = self.run_client(["get", "1", "-o", str(self.output)], respond, auto_ping=False)
                self.assertEqual(code, 1)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")
                self.assertNotIn("ack", [r["op"] for r in messenger.requests])

    def test_automatic_output_uses_invocation_directory_without_overwriting(self):
        first = self.folder / f"{JOB}.result.json"
        first.write_text("keep existing")
        with patch.object(remote.Path, "cwd", return_value=self.folder):
            code, _ = self.run_client(["result", "1"], lambda request: self.reply(request, text=self.solved()))
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(first.read_text(), "keep existing")
        self.assertEqual((self.folder / f"{JOB}.2.result.json").read_text(), self.solved())
        self.assertFalse(list(self.folder.glob(".remote-*")))

    def test_automatic_output_does_not_overwrite_a_filename_claimed_during_save(self):
        target = self.folder / f"{JOB}.result.json"
        original_link = os.link
        claimed = False

        def competing_link(source, destination):
            nonlocal claimed
            if not claimed:
                claimed = True
                target.write_text("another process")
            return original_link(source, destination)

        output = remote.AutomaticOutput(self.folder, JOB)
        with patch.object(remote.os, "link", side_effect=competing_link):
            output.save(self.solved())
        self.assertEqual(target.read_text(), "another process")
        self.assertEqual(output.path.name, f"{JOB}.2.result.json")
        output.path.write_text("user edit")
        with self.assertRaisesRegex(remote.RemoteError, "Output changed"):
            output.save(self.solved())

    def test_timeout_error_names_redacted_destination_and_timeout(self):
        def respond(request):
            raise TimeoutError("timeout at nats://secret:password@broker.example:4222")
        code, _ = self.run_client(["list", "--server", "nats://secret:password@broker.example:4222",
                                   "--worker", "chosen-worker", "--request-timeout", "2"],
                                  respond, auto_ping=False)
        self.assertEqual(code, 1)
        message = self.stderr.getvalue()
        self.assertIn("chosen-worker", message)
        self.assertIn("broker.example:4222", message)
        self.assertIn("reply limit 2 s", message)
        self.assertNotIn("secret", message)
        self.assertNotIn("password", message)

    def test_workers_and_all_queues_discover_without_requiring_default_worker(self):
        def respond(request):
            if request["op"] == "ping":
                return {**self.reply(request), "hardware": {
                    "hostname": "host-one", "logical_cpus": 8,
                    "memory_available_bytes": 8 * 1024 ** 3,
                    "memory_total_bytes": 16 * 1024 ** 3, "load_1m": 0},
                    "job_counts": {"running": 1, "queued": 0, "paused": 0, "held": 0}}
            return {"ok": True, "instance": INSTANCE,
                    "jobs": [self.reply({"op": "status"}, "running")["job"]]}

        for command in (["workers"], ["list", "--all"]):
            self.stdout.seek(0)
            self.stdout.truncate()
            with self.subTest(command=command), patch.object(FakeMessenger, "discover", return_value=("alpha", "beta")) as discover:
                code, messenger = self.run_client(command + ["--worker", "offline-default"], respond, auto_ping=False)
                self.assertEqual(code, 0, self.stderr.getvalue())
                self.assertEqual(messenger.recipients, ["alpha", "alpha", "beta", "beta"])
                self.assertEqual(discover.call_args.kwargs["group"], "orcas-workers")
                self.assertIn("alpha", self.stdout.getvalue())
                self.assertIn("beta", self.stdout.getvalue())
                if command[0] == "workers":
                    self.assertIn("host-one", self.stdout.getvalue())
                    self.assertIn("8.0 GiB", self.stdout.getvalue())
                else:
                    self.assertEqual(self.stdout.getvalue().count(JOB), 2)

    def test_discovery_accepts_a_reply_after_the_former_half_second_window(self):
        arrived = threading.Event()
        reply = threading.Timer(0.65, arrived.set)
        reply.start()
        self.addCleanup(reply.join)

        def discover(*, timeout, group):
            return ("late-worker",) if arrived.wait(timeout) else ()

        with patch.object(FakeMessenger, "discover", side_effect=discover) as discovery:
            code, messenger = self.run_client(["workers"],
                lambda _: {"ok": True, "instance": INSTANCE, "jobs": []})
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertIn("late-worker", self.stdout.getvalue())
        self.assertEqual(discovery.call_args.kwargs["timeout"], 5)
        self.assertEqual(messenger.recipients, ["late-worker", "late-worker"])

    def test_discovery_uses_explicit_allowance_including_short_completion_probes(self):
        messenger = FakeMessenger(lambda _: None)
        for allowance in (0.2, 0.5, 30):
            with self.subTest(allowance=allowance), patch.object(messenger, "discover", return_value=()) as discover:
                args = remote.parser().parse_args(["workers", "--request-timeout", str(allowance)])
                self.assertEqual(remote.discovery_names(messenger, args), [])
                discover.assert_called_once_with(timeout=allowance, group="orcas-workers")

    def test_live_discovery_does_not_block_known_queues_and_shutdown_wakes_scan(self):
        started = threading.Event()
        released = threading.Event()
        scans = 0
        ticks = 0

        def discover(*, timeout, group):
            nonlocal scans
            scans += 1
            if scans == 1:
                return ("alpha",)
            started.set()
            released.wait(timeout)
            return ()

        def pause(_seconds):
            nonlocal ticks
            self.assertTrue(started.wait(1), "Background discovery did not start")
            self.assertFalse(released.is_set())
            ticks += 1
            if ticks == 3:
                raise KeyboardInterrupt

        before = time.monotonic()
        with patch.object(FakeMessenger, "discover", side_effect=discover), \
                patch.object(FakeMessenger, "close", side_effect=released.set), \
                patch.object(remote.time, "sleep", side_effect=pause):
            code, messenger = self.run_client(["list", "--all", "--live", "--request-timeout", "30"],
                lambda _: {"ok": True, "instance": INSTANCE, "jobs": []})
        self.assertEqual(code, 130, self.stderr.getvalue())
        self.assertEqual(messenger.recipients, ["alpha"] * 6)
        self.assertEqual(scans, 2, "Only one background discovery should be outstanding")
        self.assertTrue(released.is_set(), "Closing the monitor must wake discovery before joining")
        self.assertLess(time.monotonic() - before, 2)

    def test_known_worker_is_polled_when_discovery_misses_it_and_new_names_are_merged(self):
        class ImmediateExecutor:
            def __init__(self, **options):
                pass

            def submit(self, operation, *args):
                result = Future()
                result.set_result(operation(*args))
                return result

            def shutdown(self, **options):
                pass

        snapshots = []
        with patch.object(FakeMessenger, "discover", side_effect=[("alpha",), (), ("beta",), ()]), \
                patch.object(remote, "ThreadPoolExecutor", ImmediateExecutor), \
                patch.object(remote.QueueDisplay, "render", side_effect=lambda text, _: snapshots.append(text)), \
                patch.object(remote.time, "sleep", side_effect=[None, None, KeyboardInterrupt]):
            code, messenger = self.run_client(["list", "--all", "--live"],
                lambda _: {"ok": True, "instance": INSTANCE, "jobs": []})
        self.assertEqual(code, 130, self.stderr.getvalue())
        self.assertEqual(messenger.recipients, ["alpha"] * 6 + ["beta"] * 2)
        self.assertIn("Worker: alpha", snapshots[1])
        self.assertNotIn("stale", snapshots[1])
        self.assertIn("Worker: alpha", snapshots[2])
        self.assertIn("Worker: beta", snapshots[2])
        self.assertFalse(any(request["op"] not in {"ping", "list"} for request in messenger.requests))

    def test_saved_defaults_environment_and_flags_have_explicit_precedence(self):
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.folder / "config")}, clear=True):
            with patch.object(remote, "connection") as connection, \
                    contextlib.redirect_stdout(self.stdout):
                self.assertEqual(remote.main(["config", "--server", "nats://saved:4222", "--worker", "saved-worker"]), 0)
                connection.assert_not_called()
            saved = json.loads(remote.config_path().read_text())
            self.assertEqual(saved["server"], "nats://saved:4222")
            self.assertEqual(saved["worker"], "saved-worker")
            cases = [({}, [], "nats://saved:4222", "saved-worker"),
                     ({"ORCAS_NATS_SERVER": "nats://environment:4222", "ORCAS_WORKER": "env-worker"},
                      [], "nats://environment:4222", "env-worker"),
                     ({"ORCAS_NATS_SERVER": "nats://environment:4222", "ORCAS_WORKER": "env-worker"},
                      ["--server", "nats://explicit:4222", "--worker", "explicit-worker"],
                      "nats://explicit:4222", "explicit-worker")]
            for environment, flags, server, worker in cases:
                with self.subTest(server=server), patch.dict(os.environ, environment):
                    code, messenger = self.run_client(["list", *flags],
                        lambda _: {"ok": True, "instance": INSTANCE, "jobs": []})
                    self.assertEqual(code, 0, self.stderr.getvalue())
                    self.assertEqual(self.connections[-1].server, server)
                    self.assertEqual(messenger.recipients, [worker, worker])

    def test_worker_registration_name_is_independent_of_client_default(self):
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.folder / "config"),
                                    "ORCAS_WORKER": "different-client-default"}, clear=True), \
                patch.object(remote, "run_worker", return_value=0) as run:
            self.assertEqual(remote.main(["worker"]), 0)
            self.assertEqual(run.call_args.args[0].name, "orcas-worker")
            self.assertEqual(remote.main(["worker", "--name", "explicit-service-name"]), 0)
            self.assertEqual(run.call_args.args[0].name, "explicit-service-name")

    def test_get_concurrent_output_edit_is_preserved_without_ack(self):
        def respond(request):
            if request["op"] == "ping":
                return {**self.reply(request), "snapshot": True}
            reply = self.reply(request, "running")
            if request["op"] == "snapshot":
                self.output.write_text("user edit")
                reply.update(snapshot_state="ready", problem_json=self.solved())
            return reply
        code, messenger = self.run_client(["get", "1", "-o", str(self.output)], respond, auto_ping=False)
        self.assertEqual(code, 1)
        self.assertEqual(self.output.read_text(), "user edit")
        self.assertIn("Output changed", self.stderr.getvalue())
        self.assertFalse(any(r["op"] in {"ack", "stop", "cancel"} for r in messenger.requests))

    def test_status_live_unknown_job_ends_without_claiming_a_lost_solution(self):
        def respond(request):
            if "job_id" in request:
                return {"ok": False, "instance": INSTANCE, "error": "unknown_job", "message": "Already delivered"}
            return self.reply(request, "running")
        with patch.object(remote.time, "sleep"):
            code, messenger = self.run_client(["status", "1", "--live"], respond)
        self.assertEqual(code, 1)
        self.assertIn("may have delivered its final result", self.stderr.getvalue())
        self.assertNotIn("solution was lost", self.stderr.getvalue())
        self.assertEqual([r["op"] for r in messenger.requests], ["ping", "status", "status"])

    def test_live_table_keeps_long_names_without_cursor_corruption_or_clock_spam(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True
        stream = Terminal()
        job = self.reply({"op": "status"}, "running")["job"]
        job["name"] = "a-very-long-input-name-" * 5 + "00001"
        with contextlib.redirect_stdout(stream), patch.object(remote.shutil, "get_terminal_size", return_value=os.terminal_size((60, 24))):
            display = remote.QueueDisplay()
            display.show([job])
            first = stream.getvalue()
            job["active_seconds"] = 100
            display.show([job])
        self.assertEqual(stream.getvalue(), first)
        self.assertIn(job["name"], first)
        self.assertNotIn("\x1b", re.sub(r"\x1b\[[0-9;]*m", "", first))

    def test_live_all_workers_ignores_clock_only_changes(self):
        job = self.reply({"op": "status"}, "running")["job"]
        before = {"one": {"ready": {"instance": INSTANCE}, "jobs": [dict(job)], "stale": False}}
        after = {"one": {"ready": {"instance": INSTANCE}, "jobs": [dict(job, active_seconds=5, elapsed_seconds=10)], "stale": False}}
        self.assertEqual(remote.discovery_comparison(before), remote.discovery_comparison(after))
        after["one"]["jobs"][0]["best_score"] = 0
        self.assertNotEqual(remote.discovery_comparison(before), remote.discovery_comparison(after))

    def test_live_terminal_resize_starts_fresh_instead_of_rewriting_wrapped_rows(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True
        stream = Terminal()
        job = self.reply({"op": "status"}, "running")["job"]
        with contextlib.redirect_stdout(stream), patch.object(remote.shutil, "get_terminal_size", side_effect=(os.terminal_size((200, 24)), os.terminal_size((40, 24)))):
            display = remote.QueueDisplay()
            display.show([job])
            display.show([job])
        self.assertNotIn("\x1b", re.sub(r"\x1b\[[0-9;]*m", "", stream.getvalue()))
        self.assertEqual(stream.getvalue().count(JOB), 2)

    def test_automatic_output_trims_long_utf8_model_prefix_and_preserves_job_number(self):
        source = self.folder / ("界" * 83 + ".json")
        source.write_text(self.source.read_text())
        job_name = source.stem + "-00001"
        with patch.object(remote.Path, "cwd", return_value=self.folder):
            for attempt in range(2):
                code, _ = self.run_client(["run", str(source)],
                    lambda request: self.reply({**request, "filename": source.name}, text=self.solved()))
                self.assertEqual(code, 0, self.stderr.getvalue())
        outputs = list(self.folder.glob("*.result.json"))
        self.assertEqual(len(outputs), 2)
        for path in outputs:
            self.assertLessEqual(len(path.name.encode("utf-8")), 255)
            self.assertRegex(path.name, r"-00001(?:\.2)?\.result\.json$")
            self.assertEqual(path.read_text(), self.solved())
            self.assertIn(str(path), self.stdout.getvalue())
        self.assertIn(job_name, self.stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
