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
        self.assertEqual(args.cooperative_strategy, "shared")

    def test_continuous_search_rejects_other_backends_before_connecting(self):
        for strategy in ("shared", "solutions", "bounds", "portfolio"):
            with self.subTest(strategy=strategy), patch.object(remote, "run_client") as client, \
                    contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(remote.main(["run", "model.json", "--workers", "a", "b",
                                              "--backend", "scip", "--cooperative-strategy", strategy]), 1)
                self.assertIn("requires --backend cp_sat", errors.getvalue())
                client.assert_not_called()

    def test_no_sharing_control_is_explicit(self):
        args = self.resolved_args(["run", "model.json", "--workers", "a", "b",
                                   "--cooperative-strategy", "portfolio"])
        self.assertEqual(args.cooperative_strategy, "portfolio")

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

    def test_shared_queue_identifies_supervisor_and_participants(self):
        common = {"state": "running", "held": False, "priority": 0,
                  "phase": "solving", "active_seconds": 33.0, "settings": {"time_limit": 120}}
        parent = {**common, "number": 5, "name": "camera-00005", "workers": ["a", "b"]}
        child = {**common, "number": 6, "name": "cooperative-5-a-00006",
                 "settings": {"time_limit": 0},
                 "cooperative_parent": {"name": "camera-00005", "number": 5, "supervisor": "a"}}
        text = remote.list_text([parent, child])
        self.assertIn("ROLE", text)
        self.assertIn("supervisor", text)
        self.assertIn("participant", text)
        self.assertIn("parent budget", text)
        self.assertIn("camera-00005 via supervisor a", text)
        self.assertIn("participant rows do the solving", text)

    def test_detailed_shared_status_distinguishes_worker_time_and_imports(self):
        job = {"cooperative": {"strategy": "shared", "worker_active_seconds": 66,
                               "sharing": {"imported_solutions": 2, "bound_updates": 3}},
               "participants": {"worker-a": {"state": "running", "best_score": 200,
                                               "best_bound": 400, "active_seconds": 33}}}
        with contextlib.redirect_stdout(io.StringIO()) as output:
            remote.show_cooperation(job)
        text = output.getvalue()
        self.assertIn("Worker time: 66.000 s summed across participants", text)
        self.assertIn("imported solutions: 2", text)
        self.assertIn("worker-a: running; best 200; upper 400; active 33.0s", text)

    def test_portfolio_status_is_explicit_that_sharing_is_disabled(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            remote.show_cooperation({"cooperative": {"strategy": "portfolio"}})
        self.assertIn("Sharing: disabled for benchmark comparison", output.getvalue())

    def test_sharing_channels_and_per_worker_imports_are_visible(self):
        for strategy in ("solutions", "bounds"):
            args = self.resolved_args(["run", "model.json", "--workers", "a", "b",
                                       "--cooperative-strategy", strategy])
            self.assertEqual(args.cooperative_strategy, strategy)
        job = {"cooperative": {"strategy": "shared", "sharing": {"rejected": 2}},
               "participants": {"worker-b": {"state": "running", "sharing": {
                   "received": 3, "imported_solutions": 0, "imported_cutoffs": 1,
                   "imported_bounds": 2, "rejected": 0, "rejected_envelopes": 0}}}}
        with contextlib.redirect_stdout(io.StringIO()) as output:
            remote.show_cooperation(job)
        self.assertIn("worker-b: running", output.getvalue())
        self.assertIn("schedules 0; cutoffs 1; bounds 2; rejected 0", output.getvalue())

    def test_live_import_rejections_include_both_validation_layers(self):
        job = {"name": "test", "state": "running", "held": False,
               "cooperative": {"strategy": "shared", "sharing": {
                   "rejected": 2, "rejected_envelopes": 3}}}
        with contextlib.redirect_stdout(io.StringIO()) as output:
            remote.Progress().show({"job": job})
        self.assertIn("Shared imports: rejected 5", output.getvalue())

    def test_empty_task_completion_does_not_relax_ordinary_success_contract(self):
        job = {"job_id": "task-job", "filename": "task.json", "name": "task-00001", "number": 1,
               "state": "succeeded", "priority": 0, "held": False, "pid": None,
               "backend": "cp_sat", "phase": None, "primary_available": False}
        for outcome in ("unknown", "infeasible"):
            with self.subTest(outcome=outcome):
                internal = {**job, "cooperative_task": True, "task_id": "task-1",
                            "task_status": outcome, "outcome": outcome}
                remote.validate_job(internal)
                for invalid in ({**job, "outcome": outcome},
                                {**internal, "task_id": ""},
                                {**internal, "task_status": "error"},
                                {**internal, "objective": 1},
                                {**internal, "cooperative_task": "true"}):
                    with self.assertRaises(remote.RemoteError):
                        remote.validate_job(invalid)


if __name__ == "__main__":
    unittest.main()
