"""Client-side safety checks without optional messaging packages or a broker."""

import contextlib
import io
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import remote


INSTANCE = "a" * 32
JOB_ID = "camera"
HANDLE = INSTANCE + "/" + JOB_ID
PROGRAM = Path(remote.__file__)


class FakeMessenger:
    def __init__(self, respond):
        self.respond = respond
        self.requests = []
        self.closed = False

    def request(self, recipient, payload, timeout):
        request = json.loads(payload)
        self.requests.append(request)
        return remote.encode(self.respond(request))


class RemoteClientTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="orcas-remote-cli-")
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.source = self.folder / "source.json"
        self.source.write_text('{"simulation_duration":2}\n', encoding="utf-8")
        self.output = self.folder / "answer.json"
        self.output.write_bytes(b"previous answer\n")
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()

    @staticmethod
    def reply(request, state="succeeded", text=None):
        reply = {"ok": True, "instance": INSTANCE}
        if request["op"] != "ping":
            reply["job"] = {"job_id": request["job_id"], "state": state, "backend": "cp_sat",
                            "priority": request.get("priority", 0), "held": False, "pid": None}
        if text is not None:
            reply["problem_json"] = text
        return reply

    @staticmethod
    def solved():
        return '{"simulation_duration":2,"solution":{"status":"optimal","objective":26}}\n'

    def run_client(self, args, respond):
        messenger = FakeMessenger(respond)

        @contextlib.contextmanager
        def connection(arguments, on_event=None):
            try:
                yield messenger
            finally:
                messenger.closed = True

        with patch.object(remote, "connection", connection), \
                contextlib.redirect_stdout(self.stdout), contextlib.redirect_stderr(self.stderr):
            code = remote.main(args)
        self.assertTrue(messenger.closed)
        return code, messenger

    def test_original_json_tokens_and_duplicate_keys_reach_submission_unchanged(self):
        original = '{"value":1.000000000000000000000001,"tiny":1e-900,"x":1,"x":2}\n'
        self.source.write_text(original, encoding="utf-8")
        code, messenger = self.run_client(
            ["submit", str(self.source)], lambda request: self.reply(request, state="running"))
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual([r["op"] for r in messenger.requests], ["ping", "submit"])
        self.assertEqual(messenger.requests[1]["problem_json"], original)
        self.assertEqual(messenger.requests[1]["priority"], 0)
        self.assertEqual(self.source.read_text(), original)

    def test_priority_submission_preserves_settings_and_reports_queued_acceptance(self):
        code, messenger = self.run_client(
            ["submit", str(self.source), "--priority", "10", "--seed", "7"],
            lambda request: self.reply(request, state="queued"))
        self.assertEqual(code, 0, self.stderr.getvalue())
        submitted = messenger.requests[-1]
        self.assertEqual(submitted["priority"], 10)
        self.assertEqual(submitted["settings"], {"backend": "cp_sat", "time_limit": 0, "seed": 7})
        self.assertIn("Accepted by", self.stdout.getvalue())
        self.assertIn("State: queued", self.stdout.getvalue())

    def test_list_uses_current_worker_instance_without_a_job_handle(self):
        jobs = [self.reply({"op": "status", "job_id": "urgent"}, "running")["job"],
                self.reply({"op": "status", "job_id": "background"}, "paused")["job"]]

        def respond(request):
            if request["op"] == "ping":
                return self.reply(request)
            return {"ok": True, "instance": INSTANCE, "jobs": jobs}

        code, messenger = self.run_client(["list"], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(messenger.requests, [{"op": "ping"}, {"op": "list", "instance": INSTANCE}])
        self.assertEqual(json.loads(self.stdout.getvalue())["jobs"], jobs)

    def test_list_rejects_malformed_jobs_duplicates_and_restarted_worker(self):
        valid = self.reply({"op": "status", "job_id": JOB_ID})["job"]
        malformed = [None, {}, [None], [dict(valid, state="invented")],
                     [dict(valid, priority=True)], [dict(valid, held=1)],
                     [dict(valid, pid=False)], [dict(valid, pid=-1)],
                     [dict(valid, job_id="bad/job")], [valid, valid]]
        replies = [{"ok": True, "instance": INSTANCE, "jobs": jobs} for jobs in malformed]
        replies.append({"ok": True, "instance": "b" * 32, "jobs": [valid]})
        for reply in replies:
            with self.subTest(reply=reply):
                code, messenger = self.run_client(
                    ["list"], lambda request: self.reply(request) if request["op"] == "ping" else reply)
                self.assertEqual(code, 1)
                self.assertEqual([request["op"] for request in messenger.requests], ["ping", "list"])
                self.assertNotIn("Traceback", self.stderr.getvalue())

    def test_pause_resume_and_priority_address_the_existing_job(self):
        for command, state in (("pause", "paused"), ("resume", "queued"), ("priority", "running")):
            args = [command, HANDLE] + (["20"] if command == "priority" else [])
            with self.subTest(command=command):
                code, messenger = self.run_client(args, lambda request: self.reply(request, state))
                self.assertEqual(code, 0, self.stderr.getvalue())
                expected = {"op": command, "instance": INSTANCE, "job_id": JOB_ID}
                if command == "priority":
                    expected["priority"] = 20
                self.assertEqual(messenger.requests, [expected])

    def test_solve_waits_through_queue_and_pause_without_resubmission(self):
        states = iter(("queued", "paused", "running", "succeeded"))

        def respond(request):
            if request["op"] != "result":
                return self.reply(request, state="queued")
            state = next(states)
            return self.reply(request, state=state, text=self.solved() if state == "succeeded" else None)

        with patch.object(remote.time, "sleep"):
            code, messenger = self.run_client(
                ["solve", str(self.source), "--priority", "3", "-o", str(self.output)], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual([request["op"] for request in messenger.requests],
                         ["ping", "submit", "result", "result", "result", "result"])
        self.assertEqual(self.output.read_text(), self.solved())
        self.assertIn("State: queued", self.stdout.getvalue())

    def test_failed_result_cannot_overwrite_output_with_inherited_solution(self):
        def respond(request):
            result = self.reply(request, state="failed", text=self.solved())
            result["job"].update(exit_code=1, outcome="invalid_model", stderr="Bad current requirements")
            return result

        code, messenger = self.run_client(["result", HANDLE, "-o", str(self.output)], respond)
        self.assertEqual(code, 1)
        self.assertEqual(self.output.read_bytes(), b"previous answer\n")
        self.assertIn("Bad current requirements", self.stderr.getvalue())
        self.assertEqual([r["op"] for r in messenger.requests], ["result"])

    def test_unfinished_result_preserves_existing_output_and_returns_not_ready(self):
        for state in ("queued", "running", "paused", "cancelling"):
            with self.subTest(state=state):
                code, _ = self.run_client(
                    ["result", HANDLE, "-o", str(self.output)],
                    lambda request: self.reply(request, state=state))
                self.assertEqual(code, 2)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")

    def test_malformed_job_or_solution_is_a_clean_error_without_output_change(self):
        malformed = [
            {"ok": True, "instance": INSTANCE, "job": None},
            {"ok": True, "instance": INSTANCE, "job": []},
            {"ok": True, "instance": INSTANCE, "job": {"job_id": JOB_ID, "state": "succeeded"}},
        ]
        for solution in (None, [], {"status": "optimal", "objective": True},
                         {"status": "unknown", "objective": 26}):
            malformed.append(self.reply({"op": "result", "job_id": JOB_ID},
                                        text=json.dumps({"solution": solution})))
        for value in malformed:
            with self.subTest(reply=value):
                code, _ = self.run_client(["result", HANDLE, "-o", str(self.output)], lambda _: value)
                self.assertEqual(code, 1)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")
                self.assertNotIn("Traceback", self.stderr.getvalue())

    def test_wrong_instance_or_job_reply_is_rejected_without_saving(self):
        for field in ("instance", "job_id"):
            def respond(request):
                result = self.reply(request, text=self.solved())
                if field == "instance":
                    result["instance"] = "b" * 32
                else:
                    result["job"]["job_id"] = "some-other-job"
                return result

            with self.subTest(field=field):
                code, _ = self.run_client(["result", HANDLE, "-o", str(self.output)], respond)
                self.assertEqual(code, 1)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")

    def test_concurrent_user_edit_wins_over_arriving_remote_result(self):
        def respond(request):
            self.output.write_bytes(b"user edit while solving\n")
            return self.reply(request, text=self.solved())

        code, messenger = self.run_client(["result", HANDLE, "-o", str(self.output)], respond)
        self.assertEqual(code, 1)
        self.assertEqual(self.output.read_bytes(), b"user edit while solving\n")
        self.assertIn("Output changed", self.stderr.getvalue())
        self.assertFalse(any(r["op"] in {"cancel", "forget"} for r in messenger.requests))
        self.assertFalse(list(self.folder.glob(".remote-*")))

    def test_success_atomically_replaces_output_and_keeps_permissions(self):
        self.output.chmod(0o640)
        inode = self.output.stat().st_ino
        code, _ = self.run_client(
            ["result", HANDLE, "-o", str(self.output)],
            lambda request: self.reply(request, text=self.solved()))
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(self.output.read_text(), self.solved())
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o640)
        self.assertNotEqual(inode, self.output.stat().st_ino)
        self.assertFalse(list(self.folder.glob(".remote-*")))

    def test_filesystem_save_failure_preserves_output_and_removes_temporary_file(self):
        with patch.object(remote.os, "replace", side_effect=OSError("replacement failed")):
            code, _ = self.run_client(
                ["result", HANDLE, "-o", str(self.output)],
                lambda request: self.reply(request, text=self.solved()))
        self.assertEqual(code, 1)
        self.assertEqual(self.output.read_bytes(), b"previous answer\n")
        self.assertFalse(list(self.folder.glob(".remote-*")))

    def test_lost_acceptance_reply_prints_recoverable_handle_without_cancelling(self):
        def respond(request):
            if request["op"] == "submit":
                raise remote.RemoteError("acceptance reply timed out")
            return self.reply(request)

        code, messenger = self.run_client(["submit", str(self.source)], respond)
        self.assertEqual(code, 1)
        submit = messenger.requests[-1]
        self.assertIn("Job: " + INSTANCE + "/" + submit["job_id"], self.stdout.getvalue())
        self.assertNotIn("Accepted by", self.stdout.getvalue())
        self.assertEqual([r["op"] for r in messenger.requests], ["ping", "submit"])

    def test_interrupting_client_wait_never_sends_remote_cancellation(self):
        def respond(request):
            if request["op"] == "result":
                raise KeyboardInterrupt
            return self.reply(request, state="running")

        code, messenger = self.run_client(["solve", str(self.source), "-o", str(self.output)], respond)
        self.assertEqual(code, 130)
        self.assertIn("not cancelled", self.stderr.getvalue())
        self.assertEqual(self.output.read_bytes(), b"previous answer\n")
        self.assertEqual([r["op"] for r in messenger.requests], ["ping", "submit", "result"])

    def test_cli_help_and_dependency_error_work_without_optional_packages(self):
        result = subprocess.run([sys.executable, "-S", str(PROGRAM), "--help"],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        for command in ("worker", "list", "pause", "resume", "priority"):
            self.assertIn(command, result.stdout)
        with patch.dict(sys.modules, {"agent_messenger": None}), \
                contextlib.redirect_stderr(self.stderr):
            self.assertEqual(remote.main(["ping"]), 1)
        self.assertIn("requirements-remote.txt", self.stderr.getvalue())
        self.assertNotIn("Traceback", self.stderr.getvalue())

    def test_invalid_numeric_options_fail_before_connecting(self):
        for option, values in (("--request-timeout", ["0", "-1", "nan", "inf"]),
                               ("--time-limit", ["-1", "1", "1.5", "2147483648"]),
                               ("--priority", ["-1", "1.5", "2147483648"]),
                               ("--threads", ["-1", "1.5", "2147483648"])):
            for value in values:
                with self.subTest(option=option, value=value), \
                        patch.object(remote, "connection") as connection, \
                        contextlib.redirect_stderr(self.stderr):
                    with self.assertRaises(SystemExit) as error:
                        remote.main(["submit", str(self.source), option, value])
                    self.assertEqual(error.exception.code, 2)
                    connection.assert_not_called()

    def test_priority_change_rejects_invalid_values_before_connecting(self):
        for value in ("-1", "1.5", "2147483648"):
            with self.subTest(value=value), patch.object(remote, "connection") as connection, \
                    contextlib.redirect_stderr(self.stderr):
                with self.assertRaises(SystemExit) as error:
                    remote.main(["priority", HANDLE, value])
                self.assertEqual(error.exception.code, 2)
                connection.assert_not_called()


if __name__ == "__main__":
    unittest.main()
