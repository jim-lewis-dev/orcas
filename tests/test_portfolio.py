from contextlib import contextmanager
import json
import threading
import unittest
from types import SimpleNamespace

from portfolio import Portfolio, merged_time, validate_submission
from remote_worker import _Job, _RequestError, parse_problem_json


class PortfolioProofTests(unittest.TestCase):
    def setUp(self):
        self.original = '{"simulation_duration":1,"metadata":0.123456789012345678901}'
        self.worker = SimpleNamespace(name="alpha", instance="a" * 32, peer_connection=True,
                                      _condition=threading.Condition())
        job = _Job("group", "", {"backend": "cp_sat", "time_limit": 0, "uniqueness": True},
                   self.original, 0, 1, "camera.json", "camera-00001")
        self.group = Portfolio(self.worker, job, ["alpha", "beta"])
        self.a, self.b = self.group.members

    def witness(self, peer, score, starts, status="feasible"):
        solution = {"status": status, "objective": score, "backend": "cp_sat",
                    "settings": {"random_seed": peer.seed},
                    "event_timeline": {"simulation_duration": 1, "starts": starts},
                    "resource_timeline": {"simulation_duration": 1, "levels": {}}}
        return self.original[:-1] + ',"solution":' + json.dumps(solution) + '}'

    def test_negative_bound_and_original_requirements_survive_delivery(self):
        group = self.group
        group._accept(self.a, self.witness(self.a, -34, [[1], []]))
        self.b.bound = -34.0
        self.b.exact = -33
        group._check_proof()
        self.assertIsNone(group.proof)
        self.b.exact = -34
        group._check_proof()
        result = parse_problem_json(group._document())
        self.assertEqual(result["metadata"], parse_problem_json(self.original)["metadata"])
        self.assertEqual(result["solution"]["status"], "optimal")
        self.assertEqual(result["solution"]["portfolio"]["proof"], {
            "method": "combined", "schedule_worker": "alpha", "bound_worker": "beta"})

    def test_adjacent_wide_integers_do_not_close_the_race(self):
        score = 1 << 53
        self.group._accept(self.a, self.witness(self.a, score, [[], [1]]))
        self.b.bound, self.b.exact = float(score + 1), score + 1
        self.assertEqual(self.b.bound, score)
        self.group._check_proof()
        self.assertIsNone(self.group.proof)
        self.b.exact = score - 1
        with self.assertRaisesRegex(ValueError, "contradicts"):
            self.group._check_proof()

    def test_two_witnesses_must_differ_in_event_starts_at_the_proved_score(self):
        group = self.group
        group._accept(self.a, self.witness(self.a, 2, [[1, 2], []]))
        group._accept(self.b, self.witness(self.b, 2, [[2, 1], []]))
        self.assertIsNone(group.alternative)
        group._accept(self.b, self.witness(self.b, 2, [[2], [1]]))
        self.assertIsNotNone(group.alternative)
        self.assertIsNone(group.proof)
        group._accept(self.a, self.witness(self.a, 3, [[1], [2]], "optimal"))
        self.assertIsNone(group.alternative)
        with self.assertRaisesRegex(ValueError, "exceeds"):
            group._accept(self.b, self.witness(self.b, 4, [[2], [1]]))

    def test_unknown_provenance_never_enters_the_proof(self):
        row = {"job_id": self.b.job_id, "state": "running", "settings": {"seed": self.b.seed},
               "parent": {"model_sha256": "wrong"}, "number": 2, "active_periods": [],
               "elapsed_seconds": 1, "exact_upper": 0}
        with self.assertRaisesRegex(ValueError, "different model"):
            self.group._observe(self.b, row, {"model_sha256": "expected"}, 1, 1)
        self.assertIsNone(self.b.exact)
        scope = {"worker": "alpha", "instance": self.worker.instance, "job_id": "group", "number": 1,
                 "stage": "search", "model_sha256": self.group.digest}
        with self.assertRaises(_RequestError):
            validate_submission(self.worker, None, scope, b"other input", {"backend": "cp_sat"})
        with self.assertRaisesRegex(ValueError, "different participant seed"):
            self.group._accept(self.b, self.witness(self.a, 1, [[1], []]))

    def test_lost_submission_reply_and_worker_restart_do_not_launch_a_replacement(self):
        calls = []

        @contextmanager
        def connect(name):
            def call(payload):
                calls.append(dict(payload))
                if payload["op"] == "ping":
                    return {"portfolio": True, "instance": "b" * 32}
                if len(calls) == 2:
                    raise ConnectionError("accepted request, lost reply")
                raise _RequestError("worker_restarted", "worker session changed")
            yield call

        self.worker.peer_connection = connect
        self.group._participant(self.b, self.original)
        self.assertEqual([p["op"] for p in calls], ["ping", "submit", "submit"])
        self.assertEqual(calls[1], calls[2])
        self.assertTrue(self.b.done)
        self.assertIn("session changed", self.b.error)

    def test_only_the_bound_provider_may_finish_to_certify_a_display_match(self):
        self.group._accept(self.a, self.witness(self.a, 10, [[1], []]))
        self.a.state = self.b.state = "running"
        self.b.bound = 10.0
        self.assertEqual(self.group._goal(self.b), "stop")
        self.assertEqual(self.group._goal(self.a), "resume")
        self.b.done, self.b.state = True, "failed"
        self.assertIsNone(self.group.proof)
        self.assertEqual(self.group._goal(self.a), "resume")
        self.group.job.keep_best_requested = True
        with self.group.lock:
            self.group._finish()
        doc = parse_problem_json(self.group.job.result)
        self.assertEqual(doc["solution"]["status"], "feasible")
        self.assertEqual(doc["solution"]["uniqueness"]["status"], "not_checked")

    def test_concurrent_time_counts_once_and_waiting_adds_nothing(self):
        self.assertEqual(merged_time([(10, 15), (10, 16), (20, 21)]), 7)
        self.assertEqual(merged_time([]), 0)
        self.a.periods, self.a.observed_at = [(10, None)], 15
        self.b.periods, self.b.observed_at = [(12, 14), (21, 24)], 29
        self.group._clock()
        self.assertEqual(self.group.job.active_seconds, 8)
        self.group._clock()
        self.assertEqual(self.group.job.active_seconds, 8)
