"""Worker startup and reconnects preserve one queue and truthful readiness."""

import argparse
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import queue
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

import cooperative_worker
import remote


class WorkerConnectionTests(unittest.TestCase):
    def scenario(self, *, failures=(), steps=(), stop_waiting=False):
        stopping = threading.Event()
        transport = argparse.Namespace(max_payload=1024, is_connected=True, is_closed=False)
        state = {"attempts": 0, "constructed": 0, "closed": 0, "requests": [],
                 "replies": [], "waits": [], "signals": {}, "exits": 0}
        work = iter(steps)
        output, errors = io.StringIO(), io.StringIO()

        class Events:
            def __init__(self, **options):
                pass

            def qsize(self):
                return 0

            def get(self, **options):
                step = next(work, "stop")
                if step == "stop":
                    stopping.set()
                elif step == "disconnect":
                    transport.is_connected = False
                elif step == "reconnect":
                    transport.is_connected = True
                elif step == "close":
                    transport.is_closed = True
                    transport.is_connected = False
                elif isinstance(step, dict):
                    return {"request_id": str(len(state["requests"])),
                            "payload": json.dumps(step), "queued_at": time.monotonic(),
                            "deadline": time.monotonic() + 60}
                raise queue.Empty

        class Worker:
            instance = "a" * 32

            def __init__(self, *args, **options):
                state["constructed"] += 1
                self.jobs = []

            def handle(self, request):
                state["requests"].append(request)
                if request["op"] == "submit":
                    self.jobs.append("same-job")
                return {"ok": True, "instance": self.instance, "jobs": list(self.jobs)}

            def close(self):
                state["closed"] += 1

        class Messenger:
            name = "orcas-test"

            def respond(self, request_id, payload):
                state["replies"].append(json.loads(payload))

        @contextlib.contextmanager
        def connection(args, incoming):
            index = state["attempts"]
            state["attempts"] += 1
            if index < len(failures):
                raise remote.ConnectionFailure(failures[index])
            try:
                yield Messenger(), transport
            finally:
                state["exits"] += 1

        def wait(seconds):
            state["waits"].append(seconds)
            if stop_waiting:
                state["signals"][signal.SIGTERM](signal.SIGTERM, None)
            return stopping.is_set()

        def set_signal(number, handler):
            state["signals"][number] = handler
            return signal.SIG_DFL

        args = argparse.Namespace(executable="unused", max_jobs=16,
                                  server="nats://127.0.0.1:4222", request_timeout=5)
        with patch.object(remote, "connection", connection), \
                patch.object(remote, "SolveWorker", Worker), \
                patch.object(cooperative_worker, "CooperativeWorker", side_effect=lambda base, *args: base), \
                patch.object(remote.queue, "Queue", Events), \
                patch.object(remote.threading, "Event", return_value=stopping), \
                patch.object(stopping, "wait", side_effect=wait), \
                patch.object(remote.signal, "signal", side_effect=set_signal), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            try:
                state["result"] = remote.run_worker(args)
            except remote.RemoteError as error:
                state["error"] = str(error)
        state["output"], state["errors"] = output.getvalue(), errors.getvalue()
        return state

    def test_broker_can_appear_later_without_worker_restarts_or_early_ready(self):
        state = self.scenario(failures=["broker unavailable"] * 3)
        self.assertEqual(state["result"], 0)
        self.assertEqual(state["attempts"], 4)
        self.assertEqual(state["constructed"], 1)
        self.assertEqual(state["closed"], 1)
        self.assertEqual(state["waits"], [5, 5, 5])
        self.assertEqual(state["errors"].count("Waiting for broker:"), 1)
        self.assertIn("no jobs have been accepted", state["errors"])
        self.assertEqual(state["output"].count("ready;"), 1)
        self.assertIn("broker nats://127.0.0.1:4222", state["output"])

    def test_changed_startup_failure_is_reported_without_waiting_a_minute(self):
        state = self.scenario(failures=["name lookup timed out", "connection refused"])
        self.assertEqual(state["errors"].count("Waiting for broker:"), 2)
        self.assertIn("name lookup timed out", state["errors"])
        self.assertIn("connection refused", state["errors"])

    def test_sigterm_interrupts_initial_wait_without_accepting_jobs(self):
        state = self.scenario(failures=["broker unavailable"], stop_waiting=True)
        self.assertEqual(state["result"], 0)
        self.assertEqual(state["attempts"], 1)
        self.assertEqual(state["constructed"], 0)
        self.assertEqual(state["closed"], 0)
        self.assertNotIn("ready;", state["output"])
        self.assertEqual(state["signals"][signal.SIGINT], signal.SIG_DFL)
        self.assertEqual(state["signals"][signal.SIGTERM], signal.SIG_DFL)

    def test_reconnect_keeps_same_worker_session_and_does_not_resubmit(self):
        state = self.scenario(steps=[{"op": "submit"}, "disconnect", "disconnect", "reconnect",
                                     {"op": "status"}])
        self.assertEqual(state["result"], 0)
        self.assertEqual(state["attempts"], 1)
        self.assertEqual(state["constructed"], 1)
        self.assertEqual(state["requests"], [{"op": "submit"}, {"op": "status"}])
        self.assertEqual(state["replies"][0]["jobs"], ["same-job"])
        self.assertEqual(state["replies"][1]["jobs"], ["same-job"])
        self.assertEqual(state["replies"][0]["instance"], state["replies"][1]["instance"])
        self.assertEqual(state["errors"].count("Broker connection lost:"), 1)
        self.assertEqual(state["output"].count("Broker connection restored:"), 1)
        self.assertIn("kept the same worker session", state["output"])
        self.assertEqual(state["closed"], 1)

    def test_permanently_closed_transport_does_not_leave_a_false_ready_worker(self):
        state = self.scenario(steps=["close"])
        self.assertIn("closed permanently", state["error"])
        self.assertIn("in-memory queue does not survive", state["error"])
        self.assertEqual(state["constructed"], 1)
        self.assertEqual(state["closed"], 1)
        self.assertEqual(state["exits"], 1)
        self.assertEqual(state["attempts"], 1)


class WorkerConnectionIntegrationTests(unittest.TestCase):
    """Exercise a private broker; no real solver installation is required."""

    @classmethod
    def setUpClass(cls):
        missing = [name for name in ("agent_messenger", "nats_transport", "nats")
                   if importlib.util.find_spec(name) is None]
        cls.broker = os.environ.get("NATS_SERVER_BIN") or shutil.which("nats-server")
        if not cls.broker or not os.access(cls.broker, os.X_OK):
            missing.append("nats-server (or NATS_SERVER_BIN)")
        if missing:
            message = "Worker reconnect prerequisites missing: " + ", ".join(missing)
            if os.environ.get("REQUIRE_NATS_SERVER") == "1":
                raise RuntimeError(message)
            raise unittest.SkipTest(message)

    def test_worker_waits_for_broker_and_preserves_session_and_job_across_outage(self):
        from agent_messenger import AgentMessenger, AgentMessengerError
        from nats_transport import NatsTransport

        temporary = tempfile.TemporaryDirectory(prefix="orcas-worker-connection-")
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        root = Path(remote.__file__).resolve().parent
        environment = dict(os.environ)
        for key in ("ORCAS_NATS_SERVER", "ORCAS_WORKER", "NATS_TOKEN", "NATS_CREDS"):
            environment.pop(key, None)
        environment["XDG_CONFIG_HOME"] = str(folder / "config")
        environment["XDG_RUNTIME_DIR"] = str(folder / "runtime")
        Path(environment["XDG_RUNTIME_DIR"]).mkdir(mode=0o700)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        server = f"nats://127.0.0.1:{port}"
        name = "orcas-connection-" + uuid.uuid4().hex[:10]
        solver = folder / "waiting-solver"
        solver.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(120)\n")
        solver.chmod(0o755)
        log_path = folder / "worker.log"
        log = log_path.open("w")
        self.addCleanup(log.close)

        def stop(process):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

        worker = subprocess.Popen(
            [sys.executable, str(root / "remote.py"), "worker", "--name", name,
             "--server", server, "--executable", str(solver), "--request-timeout", "0.5"],
            env=environment, stdout=log, stderr=log)
        self.addCleanup(stop, worker)

        def wait_for(check, description, timeout=15):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                self.assertIsNone(worker.poll(), log_path.read_text())
                value = check()
                if value:
                    return value
                time.sleep(0.03)
            self.fail(description + "\n" + log_path.read_text())

        wait_for(lambda: "Waiting for broker:" in log_path.read_text(), "worker did not wait for broker")
        self.assertNotIn("ready;", log_path.read_text())
        worker_pid = worker.pid
        broker_log = (folder / "broker.log").open("w")
        self.addCleanup(broker_log.close)

        def start_broker():
            process = subprocess.Popen([self.broker, "-a", "127.0.0.1", "-p", str(port)],
                                       stdout=broker_log, stderr=broker_log)
            self.addCleanup(stop, process)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                self.assertIsNone(process.poll())
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        return process
                except OSError:
                    time.sleep(0.03)
            self.fail("private broker did not start")

        broker = start_broker()
        client = AgentMessenger("connection-observer-" + uuid.uuid4().hex,
                                NatsTransport(server, max_reconnect_attempts=-1), prefix="agents")
        self.addCleanup(client.close)

        def request(body):
            return json.loads(client.request(name, json.dumps(body), timeout=0.5))

        def ping():
            try:
                response = request({"op": "ping"})
                return response if response.get("ok") else None
            except AgentMessengerError:
                return None

        first = wait_for(ping, "worker did not become ready")
        job_id = uuid.uuid4().hex
        submitted = request({"op": "submit", "instance": first["instance"], "job_id": job_id,
                             "filename": "waiting.json", "problem_json": '{"simulation_duration":2}',
                             "settings": {"backend": "cp_sat", "time_limit": 0}, "priority": 0})
        self.assertTrue(submitted.get("ok"), submitted)

        def status():
            return request({"op": "status", "instance": first["instance"], "job_id": job_id})

        running = wait_for(lambda: (result if (result := status())["job"]["state"] == "running" else None),
                           "fake solve did not start")
        with self.assertLogs("nats_transport", level="WARNING"):
            stop(broker)
            wait_for(lambda: "Broker connection lost:" in log_path.read_text(), "outage was not reported")
            self.assertEqual(worker.pid, worker_pid)
            start_broker()
            restored = wait_for(ping, "worker did not reconnect")
            wait_for(lambda: "Broker connection restored:" in log_path.read_text(), "recovery was not reported")
            current = status()
            self.assertEqual(restored["instance"], first["instance"])
            self.assertEqual(worker.pid, worker_pid)
            self.assertEqual(current["job"]["pid"], running["job"]["pid"])
            self.assertEqual(current["job"]["job_id"], job_id)
            self.assertEqual(current["job"]["state"], "running")
            jobs = request({"op": "list", "instance": first["instance"]})
            self.assertEqual([job["job_id"] for job in jobs["jobs"]], [job_id])
            client.close()
        stop(worker)
        self.assertEqual(worker.returncode, 0, log_path.read_text())


if __name__ == "__main__":
    unittest.main()
