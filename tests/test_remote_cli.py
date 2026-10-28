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
            reply["job"] = {"job_id": request["job_id"], "state": state, "backend": "cp_sat"}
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
        self.assertEqual(self.source.read_text(), original)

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

    def test_running_result_preserves_existing_output_and_returns_not_ready(self):
        code, _ = self.run_client(
            ["result", HANDLE, "-o", str(self.output)],
            lambda request: self.reply(request, state="running"))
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
        self.assertIn("worker", result.stdout)
        with patch.dict(sys.modules, {"agent_messenger": None}), \
                contextlib.redirect_stderr(self.stderr):
            self.assertEqual(remote.main(["ping"]), 1)
        self.assertIn("requirements-remote.txt", self.stderr.getvalue())
        self.assertNotIn("Traceback", self.stderr.getvalue())

    def test_invalid_numeric_options_fail_before_connecting(self):
        for option, values in (("--request-timeout", ["0", "-1", "nan", "inf"]),
                               ("--time-limit", ["-1", "1.5", "2147483648"]),
                               ("--threads", ["-1", "1.5", "2147483648"])):
            for value in values:
                with self.subTest(option=option, value=value), \
                        patch.object(remote, "connection") as connection, \
                        contextlib.redirect_stderr(self.stderr):
                    with self.assertRaises(SystemExit) as error:
                        remote.main(["submit", str(self.source), option, value])
                    self.assertEqual(error.exception.code, 2)
                    connection.assert_not_called()


if __name__ == "__main__":
    unittest.main()
