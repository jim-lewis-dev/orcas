"""Private partition tasks keep ordinary queue and checked-result semantics."""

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
        reply = self.wait("empty", lambda job: job["state"] == "failed")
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
        final = self.wait("timed", lambda job: job["state"] == "failed")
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
        self.assertEqual(final["state"], "failed")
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


if __name__ == "__main__":
    unittest.main()
