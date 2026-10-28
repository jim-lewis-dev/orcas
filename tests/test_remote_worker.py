"""Single-solve lifecycle using real child processes and bounded wire results."""

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from remote_worker import LOG_LIMIT, SingleSolveWorker


FAKE = '''#!/usr/bin/env python3
import json, os, signal, sys, time
from pathlib import Path
path = Path(sys.argv[1])
raw = path.read_text()
problem = json.loads(raw)
mode = problem.get("test_mode", "success")
if "pid_file" in problem:
    Path(problem["pid_file"]).write_text(str(os.getpid()))
if "raw_file" in problem:
    Path(problem["raw_file"]).write_text(raw)
if "args_file" in problem:
    Path(problem["args_file"]).write_text(json.dumps(sys.argv[2:]))
if mode in ("slow", "stubborn"):
    if mode == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(30)
if mode == "fail":
    print("Status: invalid_model", file=sys.stderr)
    sys.exit(1)
if mode == "logfail":
    sys.stdout.write("A" * 200000)
    sys.stderr.write("B" * 200000 + "\\nStatus: error\\n")
    sys.exit(1)
if mode == "unchanged":
    sys.exit(0)
if mode == "alter":
    problem["simulation_duration"] += 1
horizon = problem["simulation_duration"]
problem["solution"] = {"status": "optimal", "objective": 26,
    "event_timeline": {"simulation_duration": horizon, "starts": [[] for _ in range(horizon + 1)]},
    "resource_timeline": {"simulation_duration": horizon, "levels": {}}}
if mode == "badresult":
    problem["solution"]["objective"] = True
if mode == "oversize":
    problem["solution"]["huge"] = "x" * 100000
replacement = path.with_suffix(".new")
replacement.write_text(json.dumps(problem))
replacement.replace(path)
'''


@unittest.skipUnless(sys.platform == "linux", "Remote workers currently require Linux")
class RemoteWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.executable = self.folder / "fake_orcas"
        self.executable.write_text(FAKE)
        self.executable.chmod(0o755)
        self.worker = SingleSolveWorker(self.executable)
        self.addCleanup(self.worker.close)

    def request(self, op, job_id="test", **fields):
        return self.worker.handle({"op": op, "instance": self.worker.instance, "job_id": job_id, **fields})

    def model(self, mode="success", **extra):
        return json.dumps({"simulation_duration": 2, "test_mode": mode, **extra})

    def submit(self, mode="success", job_id="test", settings=None, **extra):
        return self.request("submit", job_id, problem_json=self.model(mode, **extra), settings=settings or {})

    def done(self, job_id="test", timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            reply = self.request("result", job_id)
            self.assertTrue(reply["ok"], reply)
            if reply["job"]["state"] in {"succeeded", "failed", "cancelled"}:
                return reply
            time.sleep(0.01)
        self.fail("Solver did not finish")

    def wait_file(self, path, timeout=4):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.is_file():
                return path.read_text()
            time.sleep(0.01)
        self.fail(f"Child did not write {path}")

    def test_success_returns_fresh_result_and_preserves_raw_submission(self):
        raw_file, args_file = self.folder / "raw", self.folder / "args"
        original = '{"simulation_duration":2,"raw_file":' + json.dumps(str(raw_file)) + ',"args_file":' + json.dumps(str(args_file)) + ',"precise":1e-300}'
        response = self.request("submit", problem_json=original)
        self.assertTrue(response["ok"])
        result = self.done()
        self.assertEqual(result["job"]["state"], "succeeded")
        self.assertEqual(result["job"]["objective"], 26)
        self.assertEqual(raw_file.read_text(), original)
        self.assertEqual(json.loads(args_file.read_text()), ["--backend", "cp_sat", "--time-limit", "0", "--threads", "1"])
        self.assertEqual(json.loads(result["problem_json"])["solution"]["status"], "optimal")
        self.assertEqual(self.worker.handle({"op": "ping"})["active_job"], None)

    def test_busy_duplicate_and_conflict_do_not_start_another_solve(self):
        pid_file = self.folder / "pid"
        original = self.model("slow", pid_file=str(pid_file))
        request = {"op": "submit", "instance": self.worker.instance, "job_id": "one", "problem_json": original}
        self.assertTrue(self.worker.handle(request)["ok"])
        pid = self.wait_file(pid_file)
        self.assertTrue(self.worker.handle(request)["ok"])
        self.assertEqual(self.submit(job_id="two")["error"], "busy")
        self.assertEqual(self.request("submit", "one", problem_json=self.model())["error"], "conflict")
        self.assertEqual(self.wait_file(pid_file), pid)
        self.assertEqual(self.request("status", "one")["job"]["state"], "running")
        self.assertNotIn("problem_json", self.request("result", "one"))
        self.assertEqual(self.request("forget", "one")["error"], "job_running")
        self.request("cancel", "one")
        self.assertEqual(self.done("one")["job"]["state"], "cancelled")
        self.assertTrue(self.submit(job_id="two")["ok"])
        self.assertEqual(self.done("two")["job"]["state"], "succeeded")

    def test_failed_attempt_cannot_return_the_embedded_old_answer(self):
        self.submit("fail", solution={"status": "optimal", "objective": 999})
        result = self.done()
        self.assertEqual(result["job"]["state"], "failed")
        self.assertEqual(result["job"]["outcome"], "invalid_model")
        self.assertEqual(result["job"]["exit_code"], 1)
        self.assertNotIn("problem_json", result)

    def test_zero_exit_without_a_new_saved_file_does_not_reuse_old_answer(self):
        self.submit("unchanged", solution={"status": "optimal", "objective": 999})
        result = self.done()
        self.assertEqual(result["job"]["state"], "failed")
        self.assertIn("newly saved", result["job"]["message"])
        self.assertNotIn("problem_json", result)

    def test_failure_logs_are_drained_and_bounded(self):
        self.submit("logfail")
        result = self.done()["job"]
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["outcome"], "error")
        self.assertEqual(len(result["stdout"]), LOG_LIMIT)
        self.assertLessEqual(len(result["stderr"]), LOG_LIMIT)
        self.assertIn("Status: error", result["stderr"])

    def test_bad_or_changed_result_is_rejected(self):
        for mode in ("alter", "badresult"):
            with self.subTest(mode=mode):
                self.submit(mode, job_id=mode)
                result = self.done(mode)
                self.assertEqual(result["job"]["state"], "failed")
                self.assertNotIn("problem_json", result)

    def test_payload_output_and_retained_job_limits(self):
        self.worker.close()
        self.worker = SingleSolveWorker(self.executable, max_jobs=1, max_document_bytes=2048)
        self.addCleanup(self.worker.close)
        self.assertEqual(self.request("submit", problem_json="x" * 2049)["error"], "document_too_large")
        self.submit("oversize")
        result = self.done()
        self.assertEqual(result["job"]["state"], "failed")
        self.assertIn("document limit", result["job"]["message"])
        self.assertNotIn("problem_json", result)
        self.assertEqual(self.submit(job_id="next")["error"], "capacity")
        self.assertTrue(self.request("forget")["ok"])
        self.assertEqual(self.request("status")["error"], "unknown_job")
        self.assertTrue(self.submit(job_id="next")["ok"])
        self.assertEqual(self.done("next")["job"]["state"], "succeeded")

    def test_validation_and_stale_worker_instance_have_no_side_effects(self):
        for request in (None, [], {}, {"op": "unknown"}, {"op": "ping", "unexpected": 1}):
            self.assertEqual(self.worker.handle(request)["error"], "invalid_request")
        self.assertEqual(self.worker.handle({"op": "submit", "instance": "old", "job_id": "old", "problem_json": self.model()})["error"], "worker_restarted")
        for settings in ({"backend": []}, {"threads": True}, {"time_limit": 0.5},
                         {"time_limit": -1}, {"seed": 2 ** 31}, {"arbitrary_arg": 1},
                         {"backend": "cbc", "threads": 1}, {"backend": "glpk", "seed": 1}):
            with self.subTest(settings=settings):
                self.assertEqual(self.request("submit", problem_json=self.model(), settings=settings)["error"], "invalid_request")
        for job_id in ("", "a" * 65, "../file", 3):
            self.assertEqual(self.request("submit", job_id, problem_json=self.model())["error"], "invalid_request")
        self.assertEqual(self.request("submit", problem_json="\ud800")["error"], "invalid_request")
        self.assertEqual(self.worker.handle({"op": "ping"})["retained_jobs"], 0)

    def test_backend_defaults_do_not_pass_unsupported_thread_overrides(self):
        for backend in ("cbc", "glpk", "highs", "scip"):
            args_file = self.folder / backend
            self.submit(job_id=backend, settings={"backend": backend}, args_file=str(args_file))
            self.assertEqual(self.done(backend)["job"]["state"], "succeeded")
            args = json.loads(args_file.read_text())
            self.assertEqual("--threads" in args, backend in {"highs", "scip"})

    def test_real_solver_integral_spellings_and_zero_with_huge_exponent(self):
        root = Path(__file__).resolve().parents[1]
        if not (root / "bin/orcas").is_file() or not (root / "bin/echo").is_file():
            self.skipTest("Build ORCAS and Echo for the real JSON boundary test")
        original = subprocess.run(
            [str(root / "bin/echo"), str(root / "docs/drafts/camera_mission_example.echo")],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout
        original = re.sub(r'("simulation_duration"\s*:\s*)10\b', r'\g<1>1e1', original)
        original = re.sub(r'("duration"\s*:\s*)2\b', r'\g<1>2.0', original)
        original = re.sub(r'("utility"\s*:\s*)10\b', r'\g<1>1e1', original)
        original = re.sub(r'("utility"\s*:\s*)0\b', lambda match: match.group(1) + "0e" + "9" * 50,
                          original, count=1)
        self.worker.close()
        self.worker = SingleSolveWorker(root / "bin/orcas")
        self.addCleanup(self.worker.close)
        self.assertTrue(self.request("submit", problem_json=original, settings={"time_limit": 15})["ok"])
        reply = self.done(timeout=20)
        self.assertEqual(reply["job"]["state"], "succeeded", reply)
        self.assertEqual(reply["job"]["outcome"], "optimal")
        self.assertEqual(reply["job"]["objective"], 26)

    def test_cancel_escalates_and_close_reaps_owned_child(self):
        pid_file = self.folder / "pid"
        self.submit("stubborn", pid_file=str(pid_file))
        pid = int(self.wait_file(pid_file))
        # The PID file is written before the signal handler is installed; allow
        # its following two statements to execute before testing escalation.
        time.sleep(0.05)
        self.request("cancel")
        result = self.done()
        self.assertEqual(result["job"]["state"], "cancelled")
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        pid_file.unlink()
        self.submit("slow", job_id="second", pid_file=str(pid_file))
        pid = int(self.wait_file(pid_file))
        self.worker.close()
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertEqual(self.worker.handle({"op": "ping"})["error"], "closed")

    def test_child_dies_when_worker_process_is_killed(self):
        pid_file = self.folder / "orphan-pid"
        original = self.model("slow", pid_file=str(pid_file))
        program = (
            "import time\nfrom pathlib import Path\nfrom remote_worker import SingleSolveWorker\n"
            f"w=SingleSolveWorker(Path({str(self.executable)!r}))\n"
            f"w.handle({{'op':'submit','instance':w.instance,'job_id':'test','problem_json':{original!r}}})\n"
            "time.sleep(30)\n"
        )
        parent = subprocess.Popen([sys.executable, "-c", program], cwd=Path(__file__).resolve().parents[1])
        self.addCleanup(lambda: parent.poll() is None and parent.kill())
        pid = int(self.wait_file(pid_file))
        parent.kill()
        parent.wait(timeout=5)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            stat_path = Path(f"/proc/{pid}/stat")
            if not stat_path.exists() or stat_path.read_text().split()[2] == "Z":
                break
            time.sleep(0.01)
        else:
            os.kill(pid, signal.SIGKILL)
            self.fail("Solver kept running after its worker died")


if __name__ == "__main__":
    unittest.main()
