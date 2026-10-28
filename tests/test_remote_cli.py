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
JOB_ID = "d" * 32
JOB = "source-00001"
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
            filename = request.get("filename", "source.json")
            reply["job"] = {"job_id": request.get("job_id", JOB_ID), "state": state, "backend": "cp_sat",
                            "name": f"{Path(filename).stem}-00001", "number": 1, "filename": filename,
                            "priority": request.get("priority", 0), "held": False, "pid": None,
                            "active_seconds": 0.125, "elapsed_seconds": 0.5}
        else:
            reply.update(retained_jobs=1, max_jobs=16, active_job=JOB_ID)
        if text is not None:
            reply["problem_json"] = text
        return reply

    @staticmethod
    def solved():
        return '{"simulation_duration":2,"solution":{"status":"optimal","objective":26}}\n'

    def run_client(self, args, respond, auto_ping=True):
        def responder(request):
            if request["op"] == "ping" and auto_ping:
                return self.reply(request)
            return respond(request)

        messenger = FakeMessenger(responder)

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
        self.assertEqual(messenger.requests[1]["filename"], "source.json")
        self.assertIn("Job: source-00001", self.stdout.getvalue())
        self.assertNotIn(INSTANCE, self.stdout.getvalue())
        self.assertNotIn(messenger.requests[1]["job_id"], self.stdout.getvalue())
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

    def test_input_filename_is_preserved_in_the_public_job_name(self):
        source = self.folder / "Camera mission α.json"
        source.write_text(self.source.read_text())
        code, messenger = self.run_client(
            ["submit", str(source)], lambda request: self.reply(request, state="queued"))
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(messenger.requests[-1]["filename"], source.name)
        self.assertIn("Job: Camera mission α-00001", self.stdout.getvalue())
        self.assertNotIn(str(self.folder), self.stdout.getvalue())

    def test_invalid_names_and_old_handles_fail_before_connecting(self):
        bad_file = self.folder / "bad\nfile.json"
        bad_file.write_text(self.source.read_text())
        arguments = [["submit", str(bad_file)]]
        arguments += [["pause", value] for value in ("0", "00000", "", "bad\nname", INSTANCE + "/" + JOB_ID)]
        for args in arguments:
            with self.subTest(args=args), patch.object(remote, "connection") as connection, \
                    contextlib.redirect_stderr(self.stderr):
                self.assertEqual(remote.main(args), 1)
                connection.assert_not_called()

    def test_status_and_ping_show_readable_details_without_protocol_ids(self):
        def respond(request):
            reply = self.reply(request, "paused")
            reply["job"].update(held=True, pid=1234)
            return reply

        code, _ = self.run_client(["status", "00001"], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        output = self.stdout.getvalue()
        for expected in ("Job: source-00001", "Number: 00001", "State: paused (held)",
                         "Priority: 0", "Backend: cp_sat", "Active: 0.125 s", "PID: 1234"):
            self.assertIn(expected, output)
        code, messenger = self.run_client(["ping"], self.reply)
        self.assertEqual(code, 0)
        self.assertEqual(messenger.requests, [{"op": "ping"}])
        self.assertIn("orcas-dibbles is ready.", self.stdout.getvalue())
        self.assertIn("Jobs retained: 1/16", self.stdout.getvalue())
        self.assertNotIn(INSTANCE, self.stdout.getvalue())
        self.assertNotIn(JOB_ID, self.stdout.getvalue())

    def test_control_messages_distinguish_pending_and_completed_actions(self):
        def respond(request):
            reply = self.reply(request, "running")
            reply["job"]["held"] = True
            return reply

        code, _ = self.run_client(["pause", "1"], respond)
        self.assertEqual(code, 0)
        self.assertIn("Pause requested for source-00001.", self.stdout.getvalue())
        self.assertNotIn("Paused source-00001.", self.stdout.getvalue())
        code, _ = self.run_client(["cancel", JOB], lambda request: self.reply(request, "succeeded"))
        self.assertEqual(code, 0)
        self.assertIn("source-00001: succeeded.", self.stdout.getvalue())
        self.assertNotIn("Cancellation requested", self.stdout.getvalue())

    def test_forget_uses_public_number_and_checks_the_reply(self):
        response = {"ok": True, "instance": INSTANCE, "forgotten": JOB_ID, "name": JOB, "number": 1}
        code, messenger = self.run_client(["forget", "1"], lambda request: response)
        self.assertEqual(code, 0)
        self.assertEqual(messenger.requests[-1], {"op": "forget", "instance": INSTANCE, "job": "1"})
        self.assertIn("Forgot source-00001.", self.stdout.getvalue())
        self.assertNotIn(JOB_ID, self.stdout.getvalue())
        for broken in (dict(response, name="other-00002", number=2), dict(response, forgotten=None)):
            with self.subTest(reply=broken):
                code, _ = self.run_client(["forget", "1"], lambda request: broken)
                self.assertEqual(code, 1)

    def test_empty_list_is_clear(self):
        code, _ = self.run_client(["list"], lambda request: {"ok": True, "instance": INSTANCE, "jobs": []})
        self.assertEqual(code, 0)
        self.assertEqual(self.stdout.getvalue(), "No jobs.\n")

    def test_list_is_a_readable_table_without_protocol_identifiers(self):
        jobs = [self.reply({"op": "status", "job_id": JOB_ID}, "succeeded")["job"],
                self.reply({"op": "status", "job_id": "e" * 32}, "paused")["job"]]
        jobs[0].update(objective=26, uniqueness="multiple")
        jobs[1].update(number=2, name="source-00002", held=True)

        def respond(request):
            if request["op"] == "ping":
                return self.reply(request)
            return {"ok": True, "instance": INSTANCE, "jobs": jobs}

        code, messenger = self.run_client(["list"], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(messenger.requests, [{"op": "ping"}, {"op": "list", "instance": INSTANCE}])
        output = self.stdout.getvalue()
        self.assertRegex(output, r"ID\s+JOB\s+STATE\s+PRIORITY\s+UTILITY\s+UNIQUENESS")
        self.assertRegex(output, r"00001\s+source-00001\s+succeeded\s+0\s+26\s+multiple")
        self.assertIn("paused (held)", output)
        self.assertNotIn(INSTANCE, output)
        self.assertNotIn(JOB_ID, output)
        self.assertNotIn("e" * 32, output)
        self.assertNotIn("{", output)

    def test_list_rejects_malformed_jobs_duplicates_and_restarted_worker(self):
        valid = self.reply({"op": "status", "job_id": JOB_ID})["job"]
        malformed = [None, {}, [None], [dict(valid, state="invented")],
                     [dict(valid, priority=True)], [dict(valid, held=1)],
                     [dict(valid, pid=False)], [dict(valid, pid=-1)],
                     [dict(valid, job_id="bad/job")], [valid, valid],
                     [dict(valid, name="unsafe\n-00001")], [dict(valid, filename="bad/path.json")],
                     [dict(valid, name="wrong-00001")], [dict(valid, number=True)],
                     [dict(valid, active_seconds=-1)], [dict(valid, active_seconds="1")],
                     [dict(valid, elapsed_seconds=10**1000)], [dict(valid, backend=[])],
                     [dict(valid, uniqueness="invented")], [dict(valid, objective=True)]]
        replies = [{"ok": True, "instance": INSTANCE, "jobs": jobs} for jobs in malformed]
        replies.append({"ok": True, "instance": "b" * 32, "jobs": [valid]})
        for reply in replies:
            with self.subTest(reply=reply):
                code, messenger = self.run_client(
                    ["list"], lambda request: self.reply(request) if request["op"] == "ping" else reply)
                self.assertEqual(code, 1)
                self.assertEqual([request["op"] for request in messenger.requests], ["ping", "list"])
                self.assertNotIn("Traceback", self.stderr.getvalue())

    def test_controls_accept_names_and_short_numbers(self):
        for selector in (JOB, "1", "00001"):
            for command, state in (("pause", "paused"), ("resume", "queued"), ("priority", "running")):
                args = [command, selector] + (["20"] if command == "priority" else [])
                with self.subTest(command=command, selector=selector):
                    code, messenger = self.run_client(args, lambda request: self.reply(request, state))
                    self.assertEqual(code, 0, self.stderr.getvalue())
                    expected = {"op": command, "instance": INSTANCE, "job": selector}
                    if command == "priority":
                        expected["priority"] = 20
                    self.assertEqual(messenger.requests, [{"op": "ping"}, expected])
                    self.assertNotIn(INSTANCE, self.stdout.getvalue())
                    self.assertNotIn(JOB_ID, self.stdout.getvalue())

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

    def test_uniqueness_is_requested_saved_and_displayed_plainly(self):
        saved = json.loads(self.solved())
        saved["solution"]["uniqueness"] = {"status": "multiple", "elapsed_seconds": 0.1}

        def respond(request):
            reply = self.reply(request, "queued" if request["op"] == "submit" else "succeeded",
                               text=json.dumps(saved) if request["op"] == "result" else None)
            if request["op"] == "result":
                reply["job"]["uniqueness"] = "multiple"
            return reply

        code, messenger = self.run_client(
            ["solve", str(self.source), "--uniqueness", "-o", str(self.output)], respond)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertIs(messenger.requests[1]["settings"]["uniqueness"], True)
        self.assertEqual(json.loads(self.output.read_text()), saved)
        self.assertIn("optimal: utility 26", self.stdout.getvalue())
        self.assertIn("Uniqueness: multiple", self.stdout.getvalue())
        self.assertNotIn(INSTANCE, self.stdout.getvalue())
        self.assertNotIn(messenger.requests[1]["job_id"], self.stdout.getvalue())

    def test_missing_or_invalid_requested_uniqueness_preserves_existing_output(self):
        for report in (None, {}, {"status": "invented"}, {"status": True}):
            saved = json.loads(self.solved())
            if report is not None:
                saved["solution"]["uniqueness"] = report

            def respond(request):
                return self.reply(request, "queued" if request["op"] == "submit" else "succeeded",
                                  text=json.dumps(saved) if request["op"] == "result" else None)

            with self.subTest(report=report):
                code, _ = self.run_client(
                    ["solve", str(self.source), "--uniqueness", "-o", str(self.output)], respond)
                self.assertEqual(code, 1)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")

    def test_failed_result_cannot_overwrite_output_with_inherited_solution(self):
        def respond(request):
            result = self.reply(request, state="failed", text=self.solved())
            result["job"].update(exit_code=1, outcome="invalid_model", stderr="Bad current requirements")
            return result

        code, messenger = self.run_client(["result", JOB, "-o", str(self.output)], respond)
        self.assertEqual(code, 1)
        self.assertEqual(self.output.read_bytes(), b"previous answer\n")
        self.assertIn("Bad current requirements", self.stderr.getvalue())
        self.assertEqual([r["op"] for r in messenger.requests], ["ping", "result"])

    def test_unfinished_result_preserves_existing_output_and_returns_not_ready(self):
        for state in ("queued", "running", "paused", "cancelling"):
            with self.subTest(state=state):
                code, _ = self.run_client(
                    ["result", JOB, "-o", str(self.output)],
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
                code, _ = self.run_client(["result", JOB, "-o", str(self.output)], lambda _: value)
                self.assertEqual(code, 1)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")
                self.assertNotIn("Traceback", self.stderr.getvalue())

    def test_wrong_instance_or_job_reply_is_rejected_without_saving(self):
        for field in ("instance", "name", "number"):
            def respond(request):
                result = self.reply(request, text=self.solved())
                if field == "instance":
                    result["instance"] = "b" * 32
                elif field == "name":
                    result["job"].update(name="other-00001", filename="other.json")
                else:
                    result["job"].update(number=2, name="source-00002")
                return result

            with self.subTest(field=field):
                code, _ = self.run_client(["result", JOB, "-o", str(self.output)], respond)
                self.assertEqual(code, 1)
                self.assertEqual(self.output.read_bytes(), b"previous answer\n")

    def test_concurrent_user_edit_wins_over_arriving_remote_result(self):
        def respond(request):
            self.output.write_bytes(b"user edit while solving\n")
            return self.reply(request, text=self.solved())

        code, messenger = self.run_client(["result", JOB, "-o", str(self.output)], respond)
        self.assertEqual(code, 1)
        self.assertEqual(self.output.read_bytes(), b"user edit while solving\n")
        self.assertIn("Output changed", self.stderr.getvalue())
        self.assertFalse(any(r["op"] in {"cancel", "forget"} for r in messenger.requests))
        self.assertFalse(list(self.folder.glob(".remote-*")))

    def test_success_atomically_replaces_output_and_keeps_permissions(self):
        self.output.chmod(0o640)
        inode = self.output.stat().st_ino
        code, _ = self.run_client(
            ["result", JOB, "-o", str(self.output)],
            lambda request: self.reply(request, text=self.solved()))
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(self.output.read_text(), self.solved())
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o640)
        self.assertNotEqual(inode, self.output.stat().st_ino)
        self.assertFalse(list(self.folder.glob(".remote-*")))

    def test_filesystem_save_failure_preserves_output_and_removes_temporary_file(self):
        with patch.object(remote.os, "replace", side_effect=OSError("replacement failed")):
            code, _ = self.run_client(
                ["result", JOB, "-o", str(self.output)],
                lambda request: self.reply(request, text=self.solved()))
        self.assertEqual(code, 1)
        self.assertEqual(self.output.read_bytes(), b"previous answer\n")
        self.assertFalse(list(self.folder.glob(".remote-*")))

    def test_lost_acceptance_reply_directs_user_to_list_without_exposing_internal_ids(self):
        def respond(request):
            if request["op"] == "submit":
                raise remote.RemoteError("acceptance reply timed out")
            return self.reply(request)

        code, messenger = self.run_client(["submit", str(self.source)], respond)
        self.assertEqual(code, 1)
        submit = messenger.requests[-1]
        self.assertNotIn(INSTANCE, self.stdout.getvalue() + self.stderr.getvalue())
        self.assertNotIn(submit["job_id"], self.stdout.getvalue() + self.stderr.getvalue())
        self.assertIn("acceptance is uncertain", self.stderr.getvalue())
        self.assertIn("remote.py list", self.stderr.getvalue())
        self.assertNotIn("Job:", self.stdout.getvalue())
        self.assertNotIn("Accepted by", self.stdout.getvalue())
        self.assertEqual([r["op"] for r in messenger.requests], ["ping", "submit"])

    def test_explicit_submission_rejection_is_distinct_from_lost_acknowledgement(self):
        code, _ = self.run_client(["submit", str(self.source)], lambda request: {
            "ok": False, "instance": INSTANCE, "error": "capacity", "message": "Worker is full"})
        self.assertEqual(code, 1)
        self.assertIn("capacity: Worker is full", self.stderr.getvalue())
        self.assertNotIn("uncertain", self.stderr.getvalue())
        self.assertNotIn("Accepted", self.stdout.getvalue())

    def test_oversized_acceptance_reply_still_requires_checking_the_job_list(self):
        code, _ = self.run_client(["submit", str(self.source)], lambda request: {
            "ok": False, "instance": INSTANCE, "error": "reply_too_large", "message": "The reply is too large"})
        self.assertEqual(code, 1)
        self.assertIn("acceptance is uncertain", self.stderr.getvalue())
        self.assertIn("remote.py list", self.stderr.getvalue())

    def test_interrupt_before_acceptance_points_to_list_without_a_fake_job_name(self):
        def respond(request):
            raise KeyboardInterrupt

        code, messenger = self.run_client(["submit", str(self.source)], respond)
        self.assertEqual(code, 130)
        self.assertIn("remote.py list", self.stderr.getvalue())
        self.assertNotIn("Job:", self.stdout.getvalue())
        self.assertNotIn(messenger.requests[-1]["job_id"], self.stderr.getvalue())

    def test_unreachable_worker_does_not_send_a_submission(self):
        def respond(request):
            raise remote.RemoteError("Worker did not reply")

        code, messenger = self.run_client(["submit", str(self.source)], respond, auto_ping=False)
        self.assertEqual(code, 1)
        self.assertEqual(messenger.requests, [{"op": "ping"}])
        self.assertNotIn("uncertain", self.stderr.getvalue())
        self.assertNotIn("Job:", self.stdout.getvalue())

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
                    remote.main(["priority", JOB, value])
                self.assertEqual(error.exception.code, 2)
                connection.assert_not_called()


if __name__ == "__main__":
    unittest.main()
