"""Carry real controller recovery evidence through benchmark report ingestion.

The participant transport is simulated; no native performance claim is made.
The coordinator loop, session/lease recovery, receipt retention and benchmark
reader/comparison/summary code are the production implementations.
"""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cooperative_search import FullModelLedger
from cooperative_worker import CooperativeWorker, _Group
from tools import benchmark_cooperative as benchmark


class CooperativeHealthReportingTests(unittest.TestCase):
    def completed_report(self, strategy, failure=None):
        clock = [100.0]
        workers = ("first", "second")
        group = _Group("parent", 1, "model.json", "{}",
                       {"backend": "cp_sat", "threads": 8, "seed": 1, "time_limit": 0},
                       0, workers, "fingerprint", strategy)
        group.submitted = group.last_tick = clock[0]
        group.ledger = FullModelLedger({"version": 1, "maximize": True,
                                       "variables": [[0, 0, 1]],
                                       "split_variables": [0], "upper_bound": 10},
                                      workers, strategy=strategy)
        group.participants = {name: {"state": "queued"} for name in workers}
        tasks, polls, sessions = {}, {}, {name: name + "-session-1" for name in workers}
        counters = dict.fromkeys((*benchmark.IMPORT_KEYS, "rejected", "rejected_envelopes"), 0)

        class ImmediateWait:
            def is_set(self):
                return False

            def wait(self, seconds):
                clock[0] += seconds
                return False

        def envelope(worker, final=False):
            optimal = worker == "second" and final
            return {"version": 1, "task_id": tasks[worker]["task_id"],
                    "status": "optimal" if optimal else "feasible",
                    "objective": 5, "upper_bound": 5 if optimal else 10,
                    "values": [1], "problem_json": "checked protocol fixture",
                    "sharing": dict(counters)}

        def call(worker, request):
            op = request["op"]
            reply = {"ok": True, "instance": sessions[worker]}
            if op == "ping":
                return {**reply, "cooperative": True, "cooperative_live": True}
            if op == "submit":
                tasks[worker] = request["cooperative_task"]
                return {**reply, "job": {"name": worker + "-child"}}
            if op == "cooperate":
                polls[worker] = polls.get(worker, 0) + 1
                count = polls[worker]
                self.assertLess(count, 8, "Fault recovery failed to converge")
                if worker == "second" and count == 2 and failure:
                    if failure == "worker_restart":
                        sessions[worker] = worker + "-session-2"
                        return {"ok": False, "error": "worker_restarted", "message": "session changed"}
                    raise TimeoutError("simulated participant timeout")
                if worker == "second" and failure == "lease_loss" and count == 3:
                    clock[0] += 31
                    raise TimeoutError("simulated continued outage")
                final = worker == "first" or count > 1
                return {**reply, "job": {"state": "succeeded" if final else "running",
                                         "active_seconds": 10.0},
                        "cooperative_live": {**envelope(worker, final), "revision": count}}
            if op == "status":
                return {**reply, "job": {"state": "cancelled", "active_seconds": 10.0}}
            if op == "result":
                return {**reply, "job": {"state": "succeeded"},
                        "cooperative_result": envelope(worker, True)}
            return reply

        controller = CooperativeWorker(SimpleNamespace(instance="parent-session", max_jobs=16),
                                       "supervisor", call)
        controller._closed = ImmediateWait()
        with patch("cooperative_worker.time.monotonic", side_effect=lambda: clock[0]):
            for worker in workers:
                controller._participant(group, worker)
            self.assertTrue(group.ledger.finished)
            group.state, group.outcome = "succeeded", group.ledger.outcome
            group.elapsed = clock[0] - group.submitted
            controller._groups[group.job_id] = group
            request = {"instance": controller.instance, "job_id": group.job_id}
            # Receipt acknowledgement must not erase evidence before a subsequent reader.
            self.assertTrue(controller.handle({"op": "ack", **request})["ok"])
            result = controller.handle({"op": "result", **request})
        self.assertTrue(result["ok"])
        return {"version": 1, "instance": result["instance"], "job": result["job"],
                "monitoring": {"interruptions": 0, "recoveries": 0}}

    def ingest(self, mode, report):
        record = {
            "model": "protocol fixture", "model_sha256": "same-model", "seed": 1,
            "mode": mode, "worker": "first", "workers": ["first", "second"],
            "threads": 8, "time_limit": 120, "status": None, "objective": None,
            "upper_bound": None, "known_optimum": 5, "targets": [5],
            "target_observed_seconds": {"5": 60}, "proof_observed_seconds": 80,
            "reported_active_seconds": None, "reported_elapsed_seconds": None,
            "connection_losses": 0, "time_limit_reached": False,
            "log": "case.log", "report": "case.report.json", "returncode": 0,
        }
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / record["report"]).write_text(json.dumps(report), encoding="utf-8")
            benchmark.read_terminal_report(record, folder)
        benchmark.finish_record(record)
        return record

    def test_recovered_participant_incidents_exclude_pair_but_preserve_raw_proof(self):
        baseline = self.ingest("portfolio", self.completed_report("portfolio"))
        self.assertIsNone(benchmark.performance_issue(baseline))
        for failure in ("short_outage", "lease_loss", "worker_restart"):
            with self.subTest(failure=failure):
                shared = self.ingest("shared", self.completed_report("shared", failure))
                self.assertEqual(shared["connection_losses"], 0, "Parent monitoring remained healthy")
                self.assertTrue(shared["participant_health_available"])
                health = shared["participant_health"]["second"]
                self.assertFalse(health["unavailable"], "Participant recovered before its final report")
                self.assertNotIn("message", shared["metadata"]["cooperative"]["participants"]["second"])
                self.assertIn("participant", benchmark.performance_issue(shared))
                pair = benchmark.comparisons([baseline, shared])[0]
                self.assertFalse(pair["valid_pair"])
                self.assertIsNone(pair["observed_proof_speedup"])
                self.assertFalse(pair["fixed_budget"]["available"])
                self.assertEqual(pair["proof_outcome"], "both")
                self.assertEqual((shared["status"], shared["objective"], shared["upper_bound"]),
                                 ("optimal", 5, 5))
                summary = benchmark.repeated_comparisons([pair])[0]
                self.assertEqual(summary["excluded_pairs"], 1)
                self.assertEqual(summary["valid_pairs"], 0)

    def test_healthy_zero_import_policy_is_retained_after_full_report_ingestion(self):
        baseline = self.ingest("portfolio", self.completed_report("portfolio"))
        shared = self.ingest("shared", self.completed_report("shared"))
        self.assertIsNone(benchmark.performance_issue(shared))
        self.assertEqual(sum(shared["native_imports"].values()), 0)
        pair = benchmark.comparisons([baseline, shared])[0]
        self.assertTrue(pair["valid_pair"])
        self.assertFalse(pair["native_imports_observed"])
        self.assertEqual(pair["proof_outcome"], "both")
        summary = benchmark.repeated_comparisons([pair])[0]
        self.assertEqual(summary["valid_pairs"], 1)
        self.assertEqual(summary["zero_import_pairs"], 1)


if __name__ == "__main__":
    unittest.main()
