"""Cooperative solves through two real workers and an isolated NATS broker.

Missing prerequisites skip unless REQUIRE_NATS_SERVER=1. NATS_SERVER_BIN can
point to a downloaded broker; no existing broker or worker is changed.
"""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid


ROOT = Path(__file__).resolve().parents[1]
REMOTE = ROOT / "remote.py"
WASHER = ROOT / "problems/washer_problem/problem_statement.echo"


class CooperativeIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        missing = [name for name in ("agent_messenger", "nats_transport", "nats")
                   if importlib.util.find_spec(name) is None]
        broker = os.environ.get("NATS_SERVER_BIN") or shutil.which("nats-server")
        if not broker or not os.access(broker, os.X_OK):
            missing.append("nats-server (or NATS_SERVER_BIN)")
        for name in ("orcas", "echo"):
            if not os.access(ROOT / "bin" / name, os.X_OK):
                missing.append("bin/" + name)
        if missing:
            message = "Cooperative integration prerequisites missing: " + ", ".join(missing)
            if os.environ.get("REQUIRE_NATS_SERVER") == "1":
                raise RuntimeError(message)
            raise unittest.SkipTest(message)

        from agent_messenger import AgentMessenger, AgentMessengerError
        from nats_transport import NatsTransport

        cls.directory = tempfile.TemporaryDirectory(prefix="orcas-cooperative-network-")
        cls.addClassCleanup(cls.directory.cleanup)
        cls.folder = Path(cls.directory.name)
        cls.environment = dict(os.environ)
        for name in ("NATS_TOKEN", "NATS_CREDS", "ORCAS_NATS_SERVER", "ORCAS_WORKER"):
            cls.environment.pop(name, None)
        cls.environment["XDG_CONFIG_HOME"] = str(cls.folder / "config")
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        cls.server = f"nats://127.0.0.1:{port}"
        configuration = cls.folder / "broker.conf"
        configuration.write_text(f'host: "127.0.0.1"\nport: {port}\n')
        broker_process, broker_log = cls.start_process("broker", [broker, "-c", str(configuration)])
        deadline = time.monotonic() + 10
        while True:
            if broker_process.poll() is not None:
                raise RuntimeError("Private broker exited:\n" + broker_log.read_text())
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Private broker did not start")
                time.sleep(0.02)

        transport = NatsTransport(cls.server, connect_timeout=2, operation_timeout=2,
                                  close_timeout=2)
        cls.client = AgentMessenger("cooperative-test-" + uuid.uuid4().hex,
                                    transport, prefix="agents")
        cls.addClassCleanup(cls.client.close)
        cls.worker_logs = []
        for name in ("coop-test-a", "coop-test-b"):
            process, log = cls.start_process(name, [sys.executable, str(REMOTE), "worker",
                                                  "--name", name, "--server", cls.server,
                                                  "--request-timeout", "2"])
            cls.worker_logs.append(log)
            deadline = time.monotonic() + 15
            while True:
                if process.poll() is not None:
                    raise RuntimeError("Worker exited:\n" + log.read_text())
                try:
                    reply = json.loads(cls.client.request(name, json.dumps({"op": "ping"}), timeout=0.3))
                    if reply.get("ok") and reply.get("cooperative"):
                        break
                except AgentMessengerError:
                    pass
                if time.monotonic() >= deadline:
                    raise RuntimeError("Cooperative worker did not start:\n" + log.read_text())
                time.sleep(0.03)

    @classmethod
    def start_process(cls, name, command):
        path = cls.folder / (name + ".log")
        log = path.open("wb")
        cls.addClassCleanup(log.close)
        process = subprocess.Popen(command, cwd=ROOT, env=cls.environment,
                                   stdout=log, stderr=log, start_new_session=True)
        cls.addClassCleanup(cls.stop_process, process)
        return process, path

    @staticmethod
    def stop_process(process):
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGINT)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        # Also remove any descendants left by an interrupted worker.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=5)

    def solve_shared_washer(self, strategy):
        target = self.folder / ("washer-" + strategy + ".result.json")
        command = [sys.executable, str(REMOTE), "run", str(WASHER),
                   "--workers", "coop-test-a", "coop-test-b",
                   "--cooperative-strategy", strategy, "--threads", "1",
                   "--time-limit", "20", "--server", self.server,
                   "--request-timeout", "2", "-o", str(target)]
        result = subprocess.run(command, cwd=ROOT, env=self.environment,
                                capture_output=True, text=True, timeout=35)
        detail = result.stdout + result.stderr + "\n" + "\n".join(
            log.read_text(errors="replace") for log in self.worker_logs)
        self.assertEqual(result.returncode, 0, detail)
        self.assertTrue(target.is_file(), detail)
        solution = json.loads(target.read_text())["solution"]
        self.assertEqual(solution["status"], "optimal", detail)
        self.assertEqual(solution["objective"], 200, detail)
        self.assertEqual(solution["best_bound"], 200, detail)
        self.assertEqual(solution["cooperative"]["strategy"], strategy)
        self.assertEqual(solution["cooperative"]["worker_count"], 2)
        self.assertTrue(solution["cooperative"]["complete_proof"])

    def test_partition_washer_optimum(self):
        self.solve_shared_washer("partition")

    def test_neighborhood_washer_optimum(self):
        self.solve_shared_washer("neighborhood")

    def test_shared_washer_optimum(self):
        self.solve_shared_washer("shared")

    def test_portfolio_washer_optimum(self):
        self.solve_shared_washer("portfolio")

    def test_solutions_washer_optimum(self):
        self.solve_shared_washer("solutions")

    def test_bounds_washer_optimum(self):
        self.solve_shared_washer("bounds")

    def test_trial_strategies_preserve_the_known_washer_optimum(self):
        from trial_modes import SCREEN_MODES

        for mode in SCREEN_MODES:
            if mode in {"portfolio", "solutions", "bounds"}:
                continue  # Already exercised individually above.
            with self.subTest(mode=mode):
                self.solve_shared_washer(mode)

    def test_continuous_searches_report_live_exchange_and_control(self):
        from benchmarks.models import production

        model, witness = production()
        # This is a transport/correctness test, not a speed benchmark. A small
        # validated starting schedule makes early graceful-stop checks stable.
        model["solution"] = {"event_timeline": witness}
        source = self.folder / "production.json"
        source.write_text(json.dumps(model), encoding="utf-8")
        for strategy in ("shared", "solutions", "bounds", "portfolio"):
            with self.subTest(strategy=strategy):
                target = self.folder / ("production-" + strategy + ".result.json")
                command = [sys.executable, str(REMOTE), "run", str(source),
                           "--workers", "coop-test-a", "coop-test-b",
                           "--cooperative-strategy", strategy, "--threads", "2", "--seed", "1",
                           "--time-limit", "12", "--server", self.server,
                           "--request-timeout", "3", "-o", str(target)]
                result = subprocess.run(command, cwd=ROOT, env=self.environment,
                                        capture_output=True, text=True, timeout=35)
                detail = result.stdout + result.stderr + "\n" + "\n".join(
                    log.read_text(errors="replace") for log in self.worker_logs)
                self.assertEqual(result.returncode, 0, detail)
                saved = json.loads(target.read_text())["solution"]
                self.assertGreaterEqual(saved["objective"], 80, detail)
                metrics = saved["cooperative"]
                self.assertEqual(set(metrics["participants"]), {"coop-test-a", "coop-test-b"})
                self.assertTrue(all(peer["active_seconds"] > 0 for peer in metrics["participants"].values()), detail)
                counters = metrics["sharing"]
                self.assertEqual(counters.get("rejected", 0), 0, detail)
                self.assertEqual(counters.get("rejected_envelopes", 0), 0, detail)
                if strategy in {"shared", "bounds"}:
                    self.assertGreater(counters.get("received_envelopes", 0), 0, detail)
                if strategy == "solutions":
                    self.assertEqual(counters.get("imported_bounds", 0), 0, detail)
                if strategy in {"bounds", "portfolio"}:
                    self.assertEqual(counters.get("imported_solutions", 0), 0, detail)
                    self.assertEqual(counters.get("imported_cutoffs", 0), 0, detail)
                if strategy == "portfolio":
                    self.assertEqual(counters.get("received_envelopes", 0), 0, detail)
                    self.assertEqual(counters.get("imported_bounds", 0), 0, detail)
                for peer in metrics["participants"].values():
                    imports = peer.get("sharing", {})
                    if strategy in {"bounds", "portfolio"}:
                        self.assertEqual(imports.get("imported_solutions", 0), 0, detail)
                        self.assertEqual(imports.get("imported_cutoffs", 0), 0, detail)
                    if strategy in {"solutions", "portfolio"}:
                        self.assertEqual(imports.get("imported_bounds", 0), 0, detail)


if __name__ == "__main__":
    unittest.main()
