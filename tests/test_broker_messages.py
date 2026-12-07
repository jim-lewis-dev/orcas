"""Connection diagnostics identify the failing layer without leaking credentials."""

import argparse
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import remote


class BrokerMessageTests(unittest.TestCase):
    def arguments(self, command="workers"):
        return argparse.Namespace(command=command, server="nats://broker.example:4222",
                                  worker="default-worker", request_timeout=5)

    def test_stale_transport_reports_the_install_fix_before_registration_or_client_requests(self):
        modules = {
            "agent_messenger": SimpleNamespace(AgentMessenger=object, AgentMessengerError=OSError,
                                              RequestTimeout=TimeoutError),
            "nats_file_transfer": SimpleNamespace(NatsFileTransfer=object),
            "nats_transport": SimpleNamespace(NatsTransport=object, NatsTransportError=OSError)
        }
        with patch.dict(sys.modules, modules), patch.object(remote, "NETWORK_ERRORS"), \
                patch.object(remote, "worker_identity_lock") as lock:
            with self.assertRaisesRegex(remote.RemoteError, r"\./install\.py --remote-only"):
                with remote.connection(self.arguments("worker")):
                    self.fail("stale worker registered")
            lock.assert_not_called()
            with self.assertRaisesRegex(remote.RemoteError, r"\./install\.py --remote-only"):
                with remote.connection(self.arguments()):
                    self.fail("stale client connected")

    def test_initial_failure_does_not_blame_the_default_worker(self):
        args = self.arguments()
        error = OSError("name lookup failed")
        with patch.object(remote, "messaging", return_value=(None, None, (OSError,), OSError)), \
                patch.object(remote, "NETWORK_ERRORS", (OSError,)), \
                patch.object(remote, "worker_identity_lock"):
            # A real constructor failure, before any Messenger exists.
            with patch.object(remote, "messaging", return_value=(None, lambda *a, **k: self.fail_connect(error),
                                                                 (OSError,), OSError)):
                with self.assertRaises(remote.ConnectionFailure) as raised:
                    with remote.connection(args):
                        self.fail("unexpected connection")
        message = str(raised.exception)
        self.assertIn("Broker connection failed", message)
        self.assertIn(args.server, message)
        self.assertNotIn(args.worker, message)
        self.assertNotIn("reply", message)

    @staticmethod
    def fail_connect(error):
        raise error

    def test_transport_location_is_not_duplicated(self):
        args = self.arguments()
        message = remote.network_message(args, TimeoutError(f"connect exceeded 5s for {args.server}"), phase="connect")
        self.assertEqual(message.count(args.server), 1)

    def test_transport_error_punctuation_does_not_corrupt_the_broker_url(self):
        args = self.arguments()
        for suffix in (":", ")", ","):
            with self.subTest(suffix=suffix):
                message = remote.network_message(args, OSError(
                    f"Broker TCP connection failed for {args.server}{suffix} ConnectionRefusedError"),
                    phase="connect")
                self.assertNotIn("invalid broker URL", message)
                self.assertEqual(message.count("Broker "), 1)
                self.assertEqual(message.count(args.server), 1)
                self.assertIn(args.server + suffix, message)

    def test_messaging_setup_failure_closes_the_connected_transport(self):
        args = self.arguments()
        closed = []

        class Transport:
            def __init__(self, *args, **kwargs):
                pass

            def close(self):
                closed.append(True)

        def messenger(*args, **kwargs):
            raise OSError("subscription failed")

        with patch.object(remote, "messaging", return_value=(messenger, Transport, (OSError,), OSError)), \
                patch.object(remote, "NETWORK_ERRORS", (OSError,)):
            with self.assertRaisesRegex(remote.ConnectionFailure, "Messaging setup failed"):
                with remote.connection(args):
                    self.fail("unexpected registration")
        self.assertEqual(closed, [True])

    def test_discovery_failure_is_not_a_default_worker_failure(self):
        class Messenger:
            def discover(self, **kwargs):
                raise OSError("connection lost")

        with self.assertRaises(remote.ConnectionFailure) as raised:
            remote.discovery_names(Messenger(), self.arguments())
        self.assertIn("Worker discovery failed", str(raised.exception))
        self.assertNotIn("default-worker", str(raised.exception))

    def test_worker_request_failure_names_the_target(self):
        class Messenger:
            def request(self, *args, **kwargs):
                raise TimeoutError("no reply")

        with self.assertRaises(remote.ConnectionFailure) as raised:
            remote.request(Messenger(), self.arguments("status"), {"op": "status"})
        self.assertIn("Request to worker default-worker", str(raised.exception))
        self.assertIn("reply limit 5 s", str(raised.exception))
        self.assertNotIn("Broker connection failed", str(raised.exception))

    def test_credentials_are_hidden_in_every_error_phase(self):
        args = self.arguments()
        args.server = "nats://name:secret@broker.example:4222"
        with patch.dict(os.environ, {"NATS_TOKEN": "private-token", "NATS_CREDS": "/private/credentials"}):
            for phase in ("connect", "setup", "discovery", "request", "shutdown"):
                with self.subTest(phase=phase):
                    text = remote.network_message(args, OSError(
                        args.server + " private-token /private/credentials"), phase=phase)
                    for secret in ("name:secret", "private-token", "/private/credentials"):
                        self.assertNotIn(secret, text)


class ConfigNoticeTests(unittest.TestCase):
    def test_saved_broker_reports_environment_shadow_and_legacy_service(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict(os.environ, {"XDG_CONFIG_HOME": folder, "ORCAS_NATS_SERVER": "nats://old:4222"}):
            unit = Path(folder) / "systemd/user/orcas-worker-example.service"
            unit.parent.mkdir(parents=True)
            original = "# Generated by ORCAS install.py\n[Service]\nExecStart=python remote.py worker --server nats://old:4222\n"
            unit.write_text(original)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(remote.main(["config", "--server", "nats://new:4222"]), 0)
            self.assertIn("ORCAS_NATS_SERVER", output.getvalue())
            self.assertIn("still pins its broker address", output.getvalue())
            self.assertEqual(unit.read_text(), original)

    def test_shared_config_service_notice_does_not_restart_worker(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict(os.environ, {"XDG_CONFIG_HOME": folder, "ORCAS_NATS_SERVER": "nats://new:4222"}):
            unit = Path(folder) / "systemd/user/orcas-worker-example.service"
            unit.parent.mkdir(parents=True)
            original = "# Generated by ORCAS install.py\n[Service]\nExecStart=python remote.py worker --name example\n"
            unit.write_text(original)
            output = io.StringIO()
            with contextlib.redirect_stdout(output), patch.object(remote.subprocess, "run") as run:
                self.assertEqual(remote.main(["config", "--server", "nats://new:4222"]), 0)
            self.assertIn("reads the saved broker when it starts", output.getvalue())
            self.assertIn("running worker keeps its current connection", output.getvalue())
            self.assertNotIn("This shell still", output.getvalue())
            self.assertEqual(unit.read_text(), original)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
