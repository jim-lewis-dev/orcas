"""The experimental group interface does not change ordinary remote runs."""

import argparse
import contextlib
import io
import os
import unittest
from unittest.mock import patch

import completion
import remote


class CooperativeCliTests(unittest.TestCase):
    def test_parse_workers_and_default_strategy(self):
        args = remote.parser().parse_args(["run", "model.json", "--workers", "worker-a", "worker-b"])
        self.assertEqual(args.workers, ["worker-a", "worker-b"])
        self.assertEqual(args.cooperative_strategy, "partition")

    def test_explicit_supervisor_and_strategy(self):
        args = remote.parser().parse_args([
            "run", "model.json", "--supervisor", "coordinator",
            "--workers", "worker-a", "worker-b", "--cooperative-strategy", "neighborhood"
        ])
        self.assertEqual(args.supervisor, "coordinator")
        self.assertEqual(args.cooperative_strategy, "neighborhood")

    def resolved_args(self, argv):
        # Test the actual CLI destination resolution without making a connection
        # or requiring the input model to exist.
        with patch("remote_config.read_config", return_value={"worker": "saved-worker"}), \
                patch.dict(os.environ, {"ORCAS_WORKER": "environment-worker"}), \
                patch.object(remote, "run_client", return_value=0) as client:
            self.assertEqual(remote.main(argv), 0)
        return client.call_args.args[0]

    def test_shared_run_first_worker_overrides_ordinary_saved_default(self):
        args = self.resolved_args(["run", "model.json", "--workers", "worker-b", "worker-a"])
        self.assertEqual(args.worker, "worker-b")
        self.assertEqual(args.supervisor, "worker-b")

    def test_shared_run_explicit_supervisor_can_be_outside_solver_list(self):
        args = self.resolved_args(["run", "model.json", "--workers", "worker-a", "worker-b",
                                   "--supervisor", "supervisor-only"])
        self.assertEqual(args.worker, "supervisor-only")
        self.assertEqual(args.supervisor, "supervisor-only")

    def test_single_worker_selection_and_defaults_are_unchanged(self):
        args = self.resolved_args(["run", "model.json", "--worker", "worker-a"])
        self.assertEqual(args.worker, "worker-a")
        self.assertIsNone(args.supervisor)
        args = self.resolved_args(["run", "model.json"])
        self.assertEqual(args.worker, "environment-worker")
        self.assertIsNone(args.supervisor)

    def test_old_cooperative_worker_syntax_is_rejected_before_client_work(self):
        for argv, message in (
            (["run", "model.json", "--workers", "worker-a", "worker-b", "--worker", "worker-a"], "Use --workers"),
            (["run", "model.json", "--supervisor", "worker-a"], "--supervisor requires --workers")
        ):
            with self.subTest(argv=argv), patch.object(remote, "run_client") as client, \
                    contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(remote.main(argv), 1)
                self.assertIn(message, errors.getvalue())
                client.assert_not_called()

    def test_supervisor_routes_all_parent_controls_and_list(self):
        for command in ("list", "status", "result", "get", "pause", "resume", "priority", "cancel", "stop"):
            argv = [command] + ([] if command == "list" else ["1"])
            if command == "priority":
                argv.append("10")
            with self.subTest(command=command):
                args = self.resolved_args(argv + ["--supervisor", "supervisor-only"])
                self.assertEqual(args.worker, "supervisor-only")
                self.assertEqual(remote.destination_role(args), "Supervisor")
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    remote.parser().parse_args(argv + ["--worker", "a", "--supervisor", "b"])

    def test_config_has_no_supervisor_setting(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            remote.parser().parse_args(["config", "--supervisor", "worker-a"])

    def test_normal_run_remains_single_worker(self):
        self.assertIsNone(remote.parser().parse_args(["run", "model.json"]).workers)

    def test_reject_duplicate_or_empty_or_single_worker(self):
        for names in (["worker-a"], ["worker-a", "worker-a"], ["worker-a", ""], ["worker a", "worker-b"], ["worker-a,worker-b"]):
            with self.subTest(names=names), self.assertRaises(argparse.ArgumentTypeError):
                remote.worker_names(names)

    def test_option_requires_value(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            remote.parser().parse_args(["run", "model.json", "--workers"])

    def test_worker_list_ends_at_following_option(self):
        args = remote.parser().parse_args(["run", "model.json", "--workers", "worker-a", "worker-b",
                                           "--threads", "8", "--supervisor", "supervisor-only"])
        self.assertEqual(args.workers, ["worker-a", "worker-b"])
        self.assertEqual(args.threads, 8)
        self.assertEqual(args.supervisor, "supervisor-only")

    def test_comma_form_is_not_supported(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            remote.parser().parse_args(["run", "model.json", "--workers", "worker-a,worker-b"])


if __name__ == "__main__":
    unittest.main()
