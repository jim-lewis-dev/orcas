"""Cooperative tasks preserve queue control, live exchange and proof semantics."""

import json
from pathlib import Path
import tempfile
import time
import unittest

from remote import validate_job
from remote_worker import (COOPERATIVE_LEASE_SECONDS, SolveWorker, _RequestError,
                           _cooperative_task)


ROOT = Path(__file__).resolve().parents[1]
FAKE = '''#!/usr/bin/env python3
import json, sys, time
from pathlib import Path
assert sys.argv[1] == "--cooperative-task"
task = json.loads(Path(sys.argv[3]).read_text())
assert task["settings"]["time_limit"] == 0
assert Path(task["stop_file"]).parent == Path.cwd()
if task["task_id"] == "timed":
    while not Path(task["stop_file"]).exists():
        time.sleep(0.005)
result = {"version": 1, "task_id": task["task_id"], "status": "unknown",
          "objective": None, "upper_bound": None, "values": None,
          "problem_json": None, "message": ""}
if task["task_id"] == "wrong_identity":
    result["task_id"] = "another-task"
Path(sys.argv[4]).write_text(json.dumps(result))
'''


class CooperativeParticipantTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        executable = Path(self.directory.name) / "solver"
        executable.write_text(FAKE, encoding="utf-8")
        executable.chmod(0o755)
        self.worker = SolveWorker(executable)

    def tearDown(self):
        self.worker.close()
        self.directory.cleanup()

    def request(self, op, job_id, **fields):
        return self.worker.handle({"op": op, "instance": self.worker.instance,
                                   "job_id": job_id, **fields})

    def submit(self, job_id, limit=0):
        settings = {"backend": "cp_sat", "time_limit": limit}
        task = {"version": 1, "task_id": job_id, "bounds": [], "cutoff": None,
                "settings": settings, "stop_file": "/not-the-workers-stop-path"}
        reply = self.request("submit", job_id, filename=job_id + ".json",
                             problem_json='{"simulation_duration": 2}',
                             settings=settings, cooperative_task=task)
        self.assertTrue(reply["ok"], reply)
        return reply

    def wait(self, job_id, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            reply = self.request("result", job_id)
            self.assertTrue(reply["ok"], reply)
            if predicate(reply["job"]):
                validate_job(reply["job"])
                return reply
            time.sleep(0.01)
        self.fail("Participant did not reach the expected state")

    def test_no_answer_task_keeps_a_deliverable_envelope(self):
        self.submit("empty")
        reply = self.wait("empty", lambda job: job["state"] == "succeeded")
        self.assertEqual(reply["cooperative_result"]["status"], "unknown")
        self.assertFalse(reply["job"]["primary_available"])
        self.assertTrue(reply["job"]["cooperative_task"])
        self.assertTrue(self.request("ack", "empty")["ok"])

    def test_wrong_native_task_identity_is_rejected(self):
        self.submit("wrong_identity")
        reply = self.wait("wrong_identity", lambda job: job["state"] == "failed")
        self.assertNotIn("cooperative_result", reply)
        self.assertIn("identity", reply["job"]["message"])

    def test_task_quantum_excludes_a_confirmed_pause(self):
        self.submit("timed", limit=1)
        self.wait("timed", lambda job: job["state"] == "running")
        self.assertTrue(self.request("pause", "timed")["ok"])
        paused = self.wait("timed", lambda job: job["state"] == "paused")
        time.sleep(1.1)
        still = self.request("status", "timed")["job"]
        self.assertEqual(still["state"], "paused")
        self.assertEqual(still["active_seconds"], paused["job"]["active_seconds"])
        self.assertTrue(self.request("resume", "timed")["ok"])
        final = self.wait("timed", lambda job: job["state"] == "succeeded")
        self.assertEqual(final["job"]["stop_reason"], "time_limit")
        self.assertEqual(final["cooperative_result"]["status"], "unknown")
        self.assertGreaterEqual(final["job"]["active_seconds"], 1)

    def test_invalid_request_shapes_are_rejected(self):
        base = {"version": 1, "task_id": "task", "bounds": [], "settings": {}}
        for patch in ({"version": True}, {"bounds": [[0, 4, 3]]},
                      {"bounds": [[False, 0, 1]]}, {"cutoff": True},
                      {"hint_values": [False]}, {"settings": {"uniqueness": True}}):
            with self.subTest(patch=patch), self.assertRaises(_RequestError):
                _cooperative_task({**base, **patch}, None)

    def expire(self, job_id):
        with self.worker._condition:
            self.worker._jobs[job_id].cooperative_last_seen = time.monotonic() - COOPERATIVE_LEASE_SECONDS - 1
            self.worker._condition.notify()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            # Discovery/list does not renew a coordinator's private task lease.
            reply = self.worker.handle({"op": "list", "instance": self.worker.instance})
            job = next(item for item in reply["jobs"] if item["job_id"] == job_id)
            if job["state"] in {"failed", "cancelled", "succeeded"}:
                validate_job(job)
                return job
            time.sleep(0.01)
        self.fail("Expired cooperative lease left a live process")

    def test_running_task_stops_when_coordinator_lease_expires(self):
        self.submit("timed")
        self.wait("timed", lambda job: job["state"] == "running")
        final = self.expire("timed")
        self.assertEqual(final["state"], "succeeded")
        self.assertTrue(final["keep_best_requested"])
        self.assertIsNone(final["pid"])
        self.assertIn("cooperative_result", self.request("result", "timed"))

    def test_held_task_finalizes_when_coordinator_lease_expires(self):
        self.submit("timed")
        self.wait("timed", lambda job: job["state"] == "running")
        self.request("pause", "timed")
        self.wait("timed", lambda job: job["state"] == "paused")
        final = self.expire("timed")
        self.assertTrue(final["keep_best_requested"])
        self.assertIsNone(final["pid"])

    def test_unstarted_task_is_cancelled_when_coordinator_lease_expires(self):
        with self.worker._condition:
            self.submit("unstarted")
            self.request("pause", "unstarted")
        final = self.expire("unstarted")
        self.assertEqual(final["state"], "cancelled")
        self.assertEqual(final["active_seconds"], 0)
        self.assertIsNone(final["pid"])


@unittest.skipUnless((ROOT / "bin/orcas").is_file(), "native ORCAS is not built")
class NativeCooperativeParticipantTests(unittest.TestCase):
    def test_all_backends_return_local_proof_without_claiming_global_optimality(self):
        worker = SolveWorker(ROOT / "bin/orcas")
        original = (ROOT / "problems/washer_problem/problem_statement.json").read_text(encoding="utf-8")
        try:
            for backend in ("cp_sat", "cbc", "highs", "glpk", "scip"):
                with self.subTest(backend=backend):
                    settings = {"backend": backend, "time_limit": 10}
                    task = {"version": 1, "task_id": backend, "bounds": [],
                            "cutoff": None, "settings": settings}
                    request = {"op": "submit", "instance": worker.instance,
                               "job_id": backend, "filename": backend + ".json",
                               "problem_json": original, "settings": settings,
                               "cooperative_task": task}
                    reply = worker.handle(request)
                    self.assertTrue(reply["ok"], reply)
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        reply = worker.handle({"op": "result", "instance": worker.instance,
                                               "job_id": backend})
                        if reply["job"]["state"] in {"succeeded", "failed"}:
                            break
                        time.sleep(0.01)
                    validate_job(reply["job"])
                    self.assertIn("cooperative_result", reply)
                    result = reply["cooperative_result"]
                    self.assertEqual(result["status"], "optimal")
                    self.assertEqual(result["objective"], 200)
                    self.assertEqual(reply["job"]["outcome"], "feasible")
                    self.assertEqual(json.loads(result["problem_json"])["solution"]["status"], "feasible")
                    self.assertTrue(worker.handle({"op": "ack", "instance": worker.instance,
                                                   "job_id": backend})["ok"])
        finally:
            worker.close()



class LiveSupervisorTests(unittest.TestCase):
    def group(self, strategy="shared"):
        from cooperative_search import FullModelLedger
        from cooperative_worker import _Group
        group = _Group("parent", 1, "model.json", "{}",
                       {"backend": "cp_sat", "time_limit": 120, "seed": 5},
                       0, ("first", "second"), "fingerprint", strategy)
        group.ledger = FullModelLedger({"version": 1, "maximize": True,
                                       "variables": [[0, 0, 1], [1, 0, 1]],
                                       "split_variables": [0, 1], "upper_bound": 20},
                                      group.workers, strategy=strategy)
        group.participants = {name: {"state": "queued"} for name in group.workers}
        return group

    def controller(self, call):
        from types import SimpleNamespace
        from cooperative_worker import CooperativeWorker
        return CooperativeWorker(SimpleNamespace(instance="supervisor-session"), "supervisor", call)

    def test_running_native_search_receives_peer_discovery_without_relaunch(self):
        group = self.group()
        first = group.ledger.claim("first")
        group.ledger.update(first["task_id"], {"version": 1, "task_id": first["task_id"],
                                            "status": "feasible", "objective": 5,
                                            "upper_bound": 10, "values": [1, 0],
                                            "problem_json": "checked"})
        calls = []
        task = None
        polls = 0

        def call(worker, request):
            nonlocal task, polls
            calls.append(dict(request))
            op = request["op"]
            reply = {"ok": True, "instance": "worker-session"}
            if op == "ping":
                return {**reply, "cooperative": True, "cooperative_live": True}
            if op == "submit":
                task = request["cooperative_task"]
                return {**reply, "job": {"name": "child-00002"}}
            if op == "cooperate":
                polls += 1
                state = "running" if polls == 1 else "succeeded"
                return {**reply, "job": {"state": state, "active_seconds": polls * 0.5},
                        "cooperative_live": {"version": 1, "revision": polls,
                                             "task_id": task["task_id"], "status": "unknown",
                                             "objective": None, "upper_bound": 8,
                                             "sharing": {"imported_solutions": 1}}}
            if op == "result":
                return {**reply, "job": {"state": "succeeded"},
                        "cooperative_result": {"version": 1, "task_id": task["task_id"],
                                               "status": "unknown", "objective": None,
                                               "upper_bound": 8}}
            return reply

        controller = self.controller(call)
        controller._participant(group, "second")
        submissions = [item for item in calls if item["op"] == "submit"]
        self.assertEqual(len(submissions), 1)
        self.assertEqual(submissions[0]["settings"]["time_limit"], 0)
        self.assertEqual(submissions[0]["settings"]["seed"], 5 + 104729)
        self.assertEqual(submissions[0]["cooperative_task"]["bounds"], [])
        self.assertIsNone(submissions[0]["cooperative_task"]["cutoff"])
        self.assertEqual(submissions[0]["cooperative_parent"]["supervisor"], "supervisor")
        polls = [item for item in calls if item["op"] == "cooperate"]
        self.assertEqual(polls[0]["exchange"]["values"], [1, 0])
        self.assertNotIn("exchange", polls[1])
        self.assertEqual(polls[1]["after"], 1)
        self.assertEqual(group.participants["second"]["state"], "finished")
        self.assertEqual(group.ledger.upper_bound, 8)
        self.assertEqual(controller._worker_active(group), 1)
        self.assertEqual(controller._sharing(group)["imported_solutions"], 1)

    def test_controlled_modes_send_only_selected_discoveries_without_restarting(self):
        for strategy in ("shared", "solutions", "bounds", "portfolio"):
            with self.subTest(strategy=strategy):
                group = self.group(strategy)
                original_hint = '{"simulation_duration":2,"solution":{"objective":1}}'
                group.original = original_hint
                first = group.ledger.claim("first")
                group.ledger.update(first["task_id"], {
                    "version": 1, "task_id": first["task_id"], "status": "feasible",
                    "objective": 5, "upper_bound": 10, "values": [1, 0], "problem_json": "learned schedule"})
                calls = []
                task = None

                def call(worker, request):
                    nonlocal task
                    calls.append(request)
                    reply = {"ok": True, "instance": "worker-session"}
                    if request["op"] == "ping":
                        return {**reply, "cooperative": True, "cooperative_live": True}
                    if request["op"] == "submit":
                        task = request["cooperative_task"]
                        return {**reply, "job": {"name": "child-00002"}}
                    if request["op"] == "cooperate":
                        return {**reply, "job": {"state": "succeeded", "active_seconds": 72.8}}
                    if request["op"] == "result":
                        return {**reply, "job": {"state": "succeeded"}, "cooperative_result": {
                            "version": 1, "task_id": task["task_id"], "status": "unknown",
                            "objective": None, "upper_bound": 8}}
                    return reply

                controller = self.controller(call)
                controller._participant(group, "second")
                submissions = [item for item in calls if item["op"] == "submit"]
                self.assertEqual(len(submissions), 1)
                submission = submissions[0]
                self.assertEqual(submission["problem_json"], original_hint)
                self.assertEqual(submission["settings"]["seed"], 5 + 104729)
                self.assertEqual(submission["settings"]["time_limit"], 0)
                self.assertEqual(task["strategy"], "portfolio" if strategy == "portfolio" else "shared")
                self.assertEqual(task["bounds"], [])
                self.assertIsNone(task["cutoff"])
                self.assertNotIn("hint_values", task)
                exchanges = [item for item in calls if item["op"] == "cooperate"]
                self.assertEqual(len(exchanges), 1)
                if strategy == "portfolio":
                    self.assertNotIn("exchange", exchanges[0])
                else:
                    delta = exchanges[0]["exchange"]
                    self.assertEqual(delta["objective"], 5 if strategy in {"shared", "solutions"} else None)
                    self.assertEqual(delta["values"], [1, 0] if strategy in {"shared", "solutions"} else None)
                    self.assertEqual(delta["upper_bound"], 10 if strategy in {"shared", "bounds"} else None)
                self.assertEqual(group.participants["second"]["state"], "finished")
                self.assertEqual(group.ledger.objective, 5)
                self.assertEqual(group.ledger.upper_bound, 8)

    def test_improvement_age_comes_from_native_discovery(self):
        group = self.group()
        group.active = 100
        task = group.ledger.claim("first")
        group.ledger.update(task["task_id"], {"version": 1, "task_id": task["task_id"],
                                           "status": "feasible", "objective": 5,
                                           "upper_bound": 10, "values": [1, 0]})
        controller = self.controller(None)
        controller._refresh(group, improvement_age=12.5)
        self.assertEqual(group.improvement_active, 87.5)
        group.active = 105
        controller._refresh(group, improvement_age=0)
        self.assertEqual(group.improvement_active, 87.5)
        self.assertEqual(controller._snapshot(group)["seconds_since_improvement"], 17.5)

    def test_worker_active_seconds_are_sum_and_parent_clock_is_not(self):
        group = self.group()
        group.active = 40
        group.participants["first"].update(total_active=40, state="paused")
        group.participants["second"].update(total_active=30, state="paused")
        controller = self.controller(None)
        result = controller._snapshot(group)
        self.assertEqual(result["active_seconds"], 40)
        self.assertEqual(result["cooperative"]["worker_active_seconds"], 70)


    def test_completed_proof_cancels_unstarted_peer_without_false_error(self):
        group = self.group()
        second = group.ledger.claim("second")
        calls = []

        def call(worker, request):
            calls.append(request["op"])
            reply = {"ok": True, "instance": "worker-session"}
            if request["op"] == "ping":
                return {**reply, "cooperative": True, "cooperative_live": True}
            if request["op"] == "submit":
                group.ledger.update(second["task_id"], {"version": 1, "task_id": second["task_id"],
                                                       "status": "optimal", "objective": 7,
                                                       "upper_bound": 7, "values": [1, 1]})
                return {**reply, "job": {"name": "child-00001"}}
            if request["op"] == "stop":
                return {"ok": False, "error": "job_not_started", "message": "queued"}
            if request["op"] in {"status", "result"}:
                return {**reply, "job": {"state": "cancelled", "active_seconds": 0}}
            return reply

        controller = self.controller(call)
        controller._participant(group, "first")
        self.assertIn("cancel", calls)
        self.assertIn("ack", calls)
        self.assertFalse(group.cancelling)
        self.assertIsNone(group.message)
        self.assertEqual(group.ledger.outcome, "optimal")

    def test_failed_exchange_cancels_and_collects_child_before_returning(self):
        group = self.group()
        calls = []

        def call(worker, request):
            calls.append(request["op"])
            reply = {"ok": True, "instance": "worker-session"}
            if request["op"] == "ping":
                return {**reply, "cooperative": True, "cooperative_live": True}
            if request["op"] == "submit":
                return {**reply, "job": {"name": "child-00001"}}
            if request["op"] == "cooperate":
                return {"ok": False, "error": "cooperation_failed", "message": "invalid native envelope"}
            if request["op"] in {"status", "result"}:
                return {**reply, "job": {"state": "cancelled", "active_seconds": 0.5}}
            return reply

        controller = self.controller(call)
        controller._participant(group, "first")
        self.assertTrue(group.cancelling)
        self.assertIn("invalid native envelope", group.message)
        self.assertIn("cancel", calls)
        self.assertIn("result", calls)
        self.assertIn("ack", calls)
        self.assertEqual(group.participants["first"]["state"], "finished")


    def test_improvement_age_counts_other_worker_while_discoverer_is_paused(self):
        from unittest.mock import patch
        group = self.group()
        group.active = 40
        group.active_periods = [(10, 20), (30, 60)]
        task = group.ledger.claim("first")
        group.ledger.update(task["task_id"], {"version": 1, "task_id": task["task_id"],
                                           "status": "feasible", "objective": 5,
                                           "upper_bound": 10, "values": [1, 0]})
        controller = self.controller(None)
        # Discovery at35, reportat60. The discoverer itself only worked5s,
        # but its peer continued through the full25s since discovery.
        with patch("cooperative_worker.time.monotonic", return_value=60):
            controller._refresh(group, improvement_age=5, improvement_wall_age=25)
        self.assertEqual(group.improvement_active, 15)
        # Currentparentage is25, not5 and notwall35 across all-pausedgap.
        self.assertEqual(group.active - group.improvement_active, 25)

    def test_invalid_terminal_envelope_is_cleaned_up_without_retry_loop(self):
        group = self.group()
        calls = []
        task = None

        def call(worker, request):
            nonlocal task
            calls.append(request["op"])
            self.assertLess(len(calls), 20, "Malformed proof cleanup entered a retry loop")
            reply = {"ok": True, "instance": "worker-session"}
            if request["op"] == "ping":
                return {**reply, "cooperative": True, "cooperative_live": True}
            if request["op"] == "submit":
                task = request["cooperative_task"]
                return {**reply, "job": {"name": "child-00001"}}
            if request["op"] in {"status", "cooperate"}:
                return {**reply, "job": {"state": "succeeded", "active_seconds": 0.5}}
            if request["op"] == "result":
                return {**reply, "job": {"state": "succeeded"},
                        "cooperative_result": {"version": 1, "task_id": task["task_id"],
                                               "status": "optimal", "objective": 5,
                                               "upper_bound": 5, "values": [1]}}
            return reply

        controller = self.controller(call)
        controller._participant(group, "first")
        self.assertTrue(group.cancelling)
        self.assertIn("wrong size", group.message)
        self.assertIn("cancel", calls)
        self.assertIn("ack", calls)
        self.assertIsNone(group.ledger.objective)


if __name__ == "__main__":
    unittest.main()
