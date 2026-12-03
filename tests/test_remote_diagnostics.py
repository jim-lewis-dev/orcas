"""Slow worker requests leave useful diagnostics without changing queue actions."""

import argparse
import contextlib
import io
import json
import os
import unittest
from unittest.mock import patch

import remote


class WorkerDiagnosticsTests(unittest.TestCase):
    def run_requests(self, payloads, *, queue_delays=None, handling=None,
                     replying=None, deadlines=None, reply_error=None):
        count = len(payloads)
        queue_delays = queue_delays or [0] * count
        handling = handling or [0] * count
        replying = replying or [0] * count
        deadlines = deadlines or [100] * count
        clock = [0.0]
        state = {"index": -1, "handled": [], "replied": [], "closed": False, "starting": True}
        original = [
            {"type": "in_request", "request_id": str(index),
             "payload": payload, "deadline": deadlines[index]}
            for index, payload in enumerate(payloads)
        ]

        class Stop:
            def is_set(self):
                if state["starting"]:
                    return False
                state["index"] += 1
                if state["index"] >= count:
                    return True
                clock[0] += queue_delays[state["index"]]
                return False

            def set(self):
                state["index"] = count

        class Worker:
            instance = "a" * 32

            def __init__(self, *args, **kwargs):
                state["starting"] = False

            def handle(self, request):
                state["handled"].append(request)
                clock[0] += handling[state["index"]]
                return {"ok": True, "instance": self.instance}

            def close(self):
                state["closed"] = True

        class Messenger:
            name = "orcas-test"

            def respond(self, request_id, payload):
                state["replied"].append((request_id, json.loads(payload)))
                clock[0] += replying[state["index"]]
                if reply_error is not None:
                    raise reply_error

        @contextlib.contextmanager
        def connection(args, incoming):
            for event in original:
                incoming(event)
            yield Messenger(), argparse.Namespace(max_payload=1024, is_connected=True, is_closed=False)

        args = argparse.Namespace(executable="unused", max_jobs=16, server="nats://127.0.0.1:4222")
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(remote, "connection", connection), \
                patch.object(remote, "SolveWorker", Worker), \
                patch.object(remote.threading, "Event", Stop), \
                patch.object(remote.signal, "signal"), \
                patch.object(remote.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(remote.time, "strftime", return_value="2026-11-29 12:34:56"), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(remote.run_worker(args), 0)
        self.assertTrue(state["closed"])
        self.assertTrue(all("queued_at" not in event for event in original))
        return state, output.getvalue(), errors.getvalue()

    def test_fast_status_is_quiet_and_replied_to_once(self):
        state, output, errors = self.run_requests(['{"op":"status"}'], handling=[0.02])
        self.assertEqual(errors, "")
        self.assertEqual(len(state["handled"]), 1)
        self.assertEqual(len(state["replied"]), 1)
        self.assertEqual(output, "orcas-test ready; broker nats://127.0.0.1:4222; "
                         "priority queue, one solve at a time.\n")

    def test_slow_status_distinguishes_queue_handling_and_reply(self):
        state, _, errors = self.run_requests(
            ['{"op":"status","private":"do not log this"}'],
            queue_delays=[1.1], handling=[1.2], replying=[0.3])
        self.assertEqual(len(state["replied"]), 1)
        self.assertIn("2026-11-29 12:34:56 Worker delay: status; queue=1.10s; "
                      "handling=1.20s; reply=0.30s; backlog=0", errors)
        self.assertNotIn("private", errors)
        self.assertNotIn("do not log this", errors)

    def test_expired_queued_request_is_reported_without_running_it(self):
        state, _, errors = self.run_requests(
            ['{"op":"cancel","private":"keep private"}'],
            queue_delays=[6], deadlines=[5])
        self.assertEqual(state["handled"], [])
        self.assertEqual(state["replied"], [])
        self.assertIn("expired request skipped; queue=6.00s; deadline overdue=1.00s", errors)
        self.assertNotIn("cancel", errors)
        self.assertNotIn("private", errors)

    def test_warning_burst_is_limited_without_losing_requests(self):
        state, _, errors = self.run_requests(['{"op":"ping"}'] * 3,
                                             handling=[1.2, 1.2, 4])
        self.assertEqual(len(state["handled"]), 3)
        self.assertEqual(len(state["replied"]), 3)
        self.assertEqual(errors.count("Worker delay:"), 2)
        self.assertIn("1 additional warnings suppressed", errors)

    def test_unknown_operation_is_never_echoed_into_diagnostics(self):
        _, _, errors = self.run_requests(
            ['{"op":"secret\\nterminal escape"}'], handling=[1.2])
        self.assertIn("Worker delay: invalid;", errors)
        self.assertNotIn("secret", errors)
        self.assertNotIn("terminal escape", errors)

    def test_slow_failed_reply_preserves_error_and_does_not_retry(self):
        state, _, errors = self.run_requests(['{"op":"pause"}'], replying=[2],
                                             reply_error=TimeoutError("reply deadline expired"))
        self.assertEqual(len(state["handled"]), 1)
        self.assertEqual(len(state["replied"]), 1)
        self.assertIn("Could not reply: reply deadline expired", errors)
        self.assertIn("Worker delay: pause; queue=0.00s; handling=0.00s; reply=2.00s", errors)

    def test_failed_reply_and_oversized_reply_fallback_hide_credentials(self):
        message = "nats://name:secret@broker.example:4222 private-token /private/credentials"
        with patch.dict(os.environ, {"NATS_TOKEN": "private-token", "NATS_CREDS": "/private/credentials"}):
            for error_type in (TimeoutError, remote.MessageTooLarge):
                with self.subTest(error=error_type.__name__):
                    state, _, errors = self.run_requests(['{"op":"status"}'], reply_error=error_type(message))
                    self.assertEqual(len(state["handled"]), 1)
                    self.assertIn("Could not reply:", errors)
                    self.assertIn("broker.example:4222", errors)
                    for secret in ("name:secret", "private-token", "/private/credentials"):
                        self.assertNotIn(secret, errors)


if __name__ == "__main__":
    unittest.main()
