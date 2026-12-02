"""The live mailbox preserves improvements across retries and pause intervals."""

import json
from pathlib import Path
import tempfile
import time
import unittest

from remote_worker import SolveWorker, _Job, _RequestError, _cooperative_task


class CooperativeExchangeTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.worker = SolveWorker.__new__(SolveWorker)
        self.worker.instance = "test-instance"
        self.worker.max_payload = 100000
        self.worker._observed_versions = {}
        self.job = _Job("child", "fingerprint", {"backend": "cp_sat", "time_limit": 0},
                        "{}", 0, 1, "child.json", "child-00001")
        self.job.folder = self.folder
        self.job.state = "running"
        self.job.cooperative_task = {"strategy": "shared", "task_id": "child"}

    def exchange(self, revision, **fields):
        return self.worker._cooperate(self.job, {"exchange": {"version": 1, "revision": revision, **fields}})

    def inbox(self):
        return json.loads((Path(self.folder.name) / "cooperative_exchange.json").read_text())

    def test_bound_delta_preserves_unread_candidate(self):
        self.exchange(1, objective=12, values=[0, 1, 12])
        self.exchange(2, upper_bound=20)
        self.assertEqual(self.inbox(), {"version": 1, "revision": 2,
                         "objective": 12, "values": [0, 1, 12], "upper_bound": 20})

    def test_retries_and_out_of_order_updates_do_not_regress(self):
        self.exchange(2, objective=12, values=[12], upper_bound=20)
        self.exchange(1, objective=10, values=[10], upper_bound=100)
        self.exchange(2, objective=11, values=[11])
        self.exchange(3, objective=9, values=[9], upper_bound=30)
        self.assertEqual(self.inbox()["objective"], 12)
        self.assertEqual(self.inbox()["upper_bound"], 20)

    def test_conflicting_bound_does_not_replace_inbox(self):
        self.exchange(1, objective=12, values=[12])
        previous = self.inbox()
        with self.assertRaisesRegex(_RequestError, "contradicts"):
            self.exchange(2, upper_bound=11)
        self.assertEqual(self.inbox(), previous)

    def test_portfolio_control_cannot_import(self):
        self.job.cooperative_task["strategy"] = "portfolio"
        with self.assertRaisesRegex(_RequestError, "do not import"):
            self.exchange(1, upper_bound=100)
        self.assertFalse((Path(self.folder.name) / "cooperative_exchange.json").exists())

    def test_filtered_strategies_remain_filtered_in_the_native_mailbox(self):
        from cooperative_search import FullModelLedger
        for strategy in ("solutions", "bounds"):
            with self.subTest(strategy=strategy):
                self.job.cooperative_exchange = None
                ledger = FullModelLedger({"version": 1, "maximize": True,
                    "variables": [[0, 0, 1]], "split_variables": [0], "upper_bound": 20},
                    ["first", "second"], strategy=strategy)
                task = ledger.claim("first")
                ledger.update(task["task_id"], {"version": 1, "task_id": task["task_id"],
                    "status": "feasible", "objective": 5, "values": [1], "upper_bound": 15})
                self.worker._cooperate(self.job, {"exchange": ledger.exchange()})
                ledger.update(task["task_id"], {"version": 1, "task_id": task["task_id"],
                    "status": "feasible", "objective": 6, "values": [1], "upper_bound": 12})
                self.worker._cooperate(self.job, {"exchange": ledger.exchange(5, 15)})
                inbox = self.inbox()
                if strategy == "solutions":
                    self.assertEqual(inbox["objective"], 6)
                    self.assertEqual(inbox["values"], [1])
                    self.assertIsNone(inbox["upper_bound"])
                else:
                    self.assertIsNone(inbox["objective"])
                    self.assertIsNone(inbox["values"])
                    self.assertEqual(inbox["upper_bound"], 12)

    def test_rejects_malformed_or_oversized_updates(self):
        for fields in ({"objective": True, "values": [1]}, {"objective": 3},
                       {"upper_bound": float("nan")}, {"objective": 1, "values": [False]},
                       {"path": "/tmp/unowned"}):
            with self.subTest(fields=fields), self.assertRaises(_RequestError):
                self.exchange(1, **fields)
        self.worker.max_payload = 100
        with self.assertRaisesRegex(_RequestError, "payload"):
            self.exchange(1, objective=1, values=[0] * 1000)

    def test_only_new_candidate_is_transmitted(self):
        self.job.cooperative_live = {"version": 1, "revision": 5, "candidate_revision": 3,
            "task_id": "child", "status": "feasible", "objective": 12, "upper_bound": 20,
            "values": [12], "problem_json": "candidate"}
        new = self.worker._cooperate(self.job, {"after": 2})["cooperative_live"]
        self.assertEqual(new["values"], [12])
        bound_only = self.worker._cooperate(self.job, {"after": 3})["cooperative_live"]
        self.assertIsNone(bound_only["values"])
        self.assertIsNone(bound_only["problem_json"])
        self.assertEqual(bound_only["upper_bound"], 20)
        self.assertEqual(bound_only["status"], "unknown")
        self.assertNotIn("cooperative_live", self.worker._cooperate(self.job, {"after": 5}))
        self.assertEqual(self.job.cooperative_live["values"], [12])

    def test_final_proof_retains_previously_seen_candidate(self):
        self.job.cooperative_live = {"version": 1, "revision": 5, "candidate_revision": 3,
            "task_id": "child", "status": "optimal", "objective": 12, "upper_bound": 12,
            "values": [12], "problem_json": "candidate"}
        proof = self.worker._cooperate(self.job, {"after": 3})["cooperative_live"]
        self.assertEqual(proof["status"], "optimal")
        self.assertEqual(proof["objective"], 12)
        self.assertEqual(proof["values"], [12])

    def test_discovery_age_excludes_acknowledged_pause(self):
        now = time.monotonic()
        self.job.active_seconds = 10
        self.job.active_since = None
        self.job.active_periods = [(now - 100, now - 95, 0), (now - 5, now, 5)]
        self.job.cooperative_live = {"version": 1, "revision": 1, "candidate_revision": 1,
            "task_id": "child", "status": "feasible", "objective": 12, "upper_bound": 20,
            "values": [12], "problem_json": "candidate", "improvement_monotonic": now - 98}
        result = self.worker._cooperate(self.job, {})["cooperative_live"]
        self.assertAlmostEqual(result["seconds_since_improvement"], 8, places=3)

    def test_rejects_restricted_live_search_and_unowned_paths(self):
        base = {"version": 1, "task_id": "child", "strategy": "shared", "bounds": [],
                "settings": {"backend": "cp_sat"}}
        for fields in ({"bounds": [[0, 1, 1]]}, {"cutoff": 10},
                       {"settings": {"backend": "highs"}}, {"exchange_file": "/tmp/unowned"}):
            with self.subTest(fields=fields), self.assertRaises(_RequestError):
                _cooperative_task({**base, **fields}, None)


if __name__ == "__main__":
    unittest.main()
