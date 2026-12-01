"""The experimental group interface does not change ordinary remote runs."""

import argparse
import contextlib
import io
import unittest

import completion
import remote


class CooperativeCliTests(unittest.TestCase):
    def test_parse_workers_and_default_strategy(self):
        args = remote.parser().parse_args(["run", "model.json", "--workers", "worker-a,worker-b"])
        self.assertEqual(args.workers, ["worker-a", "worker-b"])
        self.assertEqual(args.cooperative_strategy, "partition")

    def test_explicit_coordinator_and_strategy(self):
        args = remote.parser().parse_args([
            "run", "model.json", "--worker", "coordinator",
            "--workers", "worker-a,worker-b", "--cooperative-strategy", "neighborhood"
        ])
        self.assertEqual(args.worker, "coordinator")
        self.assertEqual(args.cooperative_strategy, "neighborhood")

    def test_normal_run_remains_single_worker(self):
        self.assertIsNone(remote.parser().parse_args(["run", "model.json"]).workers)

    def test_reject_duplicate_or_empty_or_single_worker(self):
        for names in ("worker-a", "worker-a,worker-a", "worker-a,", ",worker-b", "worker a,worker-b"):
            with self.subTest(names=names), self.assertRaises(argparse.ArgumentTypeError):
                remote.worker_names(names)

    def test_option_requires_value(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            remote.parser().parse_args(["run", "model.json", "--workers"])


if __name__ == "__main__":
    unittest.main()
