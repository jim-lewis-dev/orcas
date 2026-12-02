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

    def test_candidate_coordinates_do_not_outlive_their_original_assignment(self):
        self.exchange(1, objective=-10, values=[1], presolved_id="layout-A", presolved_values=[2])
        self.exchange(2, upper_bound=0)
        self.assertEqual(self.inbox()["presolved_values"], [2])
        self.exchange(3, objective=-8, values=[3])
        self.assertNotIn("presolved_values", self.inbox())
        self.assertNotIn("presolved_id", self.inbox())
        self.exchange(4, objective=-8, values=[3], presolved_id="layout-C", presolved_values=[5])
        self.assertEqual(self.inbox()["presolved_values"], [5])
        self.exchange(5, objective=-8, values=[99], presolved_id="layout-D", presolved_values=[9])
        self.assertEqual(self.inbox()["presolved_id"], "layout-C")
        for fields in ({"presolved_id": "A"}, {"presolved_values": [1]},
                       {"presolved_id": "A", "presolved_values": [True]}):
            with self.subTest(fields=fields), self.assertRaisesRegex(_RequestError, "presolved"):
                self.exchange(6, objective=-5, values=[4], **fields)

    def test_channels_enforced_at_participant(self):
        self.job.cooperative_task.update(strategy="cutoff")
        self.exchange(1, objective=5, values=[1])
        with self.assertRaisesRegex(_RequestError, "Proof-bound"):
            self.exchange(2, upper_bound=15)
        self.job.cooperative_task.update(strategy="shared", accept_candidate=False)
        with self.assertRaisesRegex(_RequestError, "Candidate"):
            self.exchange(2, objective=6, values=[1])
        self.exchange(2, upper_bound=15)

    def test_facts_survive_coalescing_and_respect_channels(self):
        identity = "original-v1-1234567890abcdef"
        def facts(bounds=None, clauses=None):
            return {"identity": identity, "bounds": bounds or [], "clauses": clauses or []}
        with self.assertRaisesRegex(_RequestError, "disabled"):
            self.exchange(1, facts=facts([[0, 0, 9]]))
        self.job.cooperative_task.update(share_variable_bounds=True, share_clauses=True)
        self.exchange(1, facts=facts([[0, 0, 9]], [[0, -2]]))
        self.exchange(2, facts=facts([[0, 2, 8], [3, -1, 1]], [[0, -2], [3, -5]]))
        self.exchange(3, upper_bound=7)
        self.assertEqual(self.inbox()["facts"], facts([[0, 2, 8], [3, -1, 1]], [[0, -2], [3, -5]]))
        for invalid in (facts([[0, 2, 1]]), facts([[False, 1, 2]]), facts(clauses=[[1]]),
                        facts([[i, 0, 1] for i in range(257)])):
            with self.subTest(invalid=invalid), self.assertRaises(_RequestError):
                self.exchange(4, facts=invalid)

    def test_conditional_suggestions_remain_separate_after_coalescing(self):
        packet = {"identity": "original-v1-1234567890abcdef", "bounds": [], "clauses": [],
                  "suggestions": [[1, 6, 9]]}
        with self.assertRaisesRegex(_RequestError, "disabled"):
            self.exchange(1, facts=packet)
        self.job.cooperative_task["share_variable_bounds"] = True
        self.exchange(1, facts=packet)
        self.exchange(2, facts={**packet, "bounds": [[1, 0, 12]], "suggestions": [[1, 7, 10]]})
        merged = self.inbox()["facts"]
        self.assertEqual(merged["bounds"], [[1, 0, 12]])
        self.assertEqual(merged["suggestions"], [[1, 7, 9]])
        with self.assertRaises(_RequestError):
            self.exchange(3, facts={**packet, "suggestions": None})

    def test_suggestion_capacity_keeps_last_new_signals_and_preserves_proved_facts(self):
        original = [[n, 0, 5] for n in range(256)]
        self.job.cooperative_task["share_variable_bounds"] = True
        packet = {"identity": "original-v1-1234567890abcdef", "bounds": original,
                  "clauses": [], "suggestions": original}
        self.exchange(1, facts=packet)
        self.exchange(2, facts={**packet, "suggestions": [[0, 2, 5], [1, 0, 5], [256, 0, 4]]})
        stored = self.inbox()["facts"]
        self.assertEqual(stored["bounds"], original)
        self.assertEqual(stored["suggestions"], original[2:] + [[0, 2, 5], [256, 0, 4]])

    def test_presolve_seed_is_independent_from_participant_search_seed(self):
        task = {"version": 1, "task_id": "child", "strategy": "portfolio", "bounds": [],
                "settings": {"backend": "cp_sat", "seed": 142}, "presolve_seed": 9}
        validated = _cooperative_task(task, None)
        self.assertEqual((validated["settings"]["seed"], validated["presolve_seed"]), (142, 9))
        for seed in (-1, 1 << 31, True, None, "9"):
            with self.subTest(seed=seed), self.assertRaisesRegex(_RequestError, "presolve_seed"):
                _cooperative_task({**task, "presolve_seed": seed}, None)

    def test_only_restricted_region_tasks_export_a_trail(self):
        task = {"version": 1, "task_id": "child", "strategy": "region", "bounds": [[1, 3, 3]],
                "cutoff": 5, "settings": {"backend": "cp_sat"}, "export_trail": True}
        self.assertTrue(_cooperative_task(task, None)["export_trail"])
        with self.assertRaisesRegex(_RequestError, "Only region"):
            _cooperative_task({**task, "strategy": "shared"}, None)
        result = {"version": 1, "task_id": "child", "status": "unknown", "trail_bounds": [[1, 3, 3]]}
        with self.assertRaisesRegex(ValueError, "Unexpected trail"):
            self.worker._check_cooperative_output(self.job, result)
        self.job.cooperative_task = task
        self.assertEqual(self.worker._check_cooperative_output(self.job, result), result)

    def test_per_peer_receipts_preserve_signed_scores_across_attempts(self):
        from cooperative_worker import CooperativeWorker
        peer = {"previous_sharing": {"candidate_receipts": [[2, "inserted_native"]],
                                     "imported_solutions": 1, "last_candidate_score": 2},
                "sharing": {"candidate_receipts": [[-10, "already_known"]], "imported_solutions": 3,
                            "last_candidate_score": -10, "last_candidate_action": "already_known"}}
        supervisor = CooperativeWorker.__new__(CooperativeWorker)
        result = supervisor._peer_sharing(peer)
        self.assertEqual(result["imported_solutions"], 4)
        self.assertEqual(result["last_candidate_score"], -10)
        self.assertEqual(result["candidate_receipts"], [[2, "inserted_native"], [-10, "already_known"]])
        group = type("Group", (), {"ledger": None, "participants": {"worker": peer}})
        self.assertNotIn("last_candidate_score", supervisor._sharing(group))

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
