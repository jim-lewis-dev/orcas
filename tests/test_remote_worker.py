"""Priority scheduling, live processes, and bounded result handling."""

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
from unittest import mock

from remote_worker import (COPY_RETENTION_SECONDS, LOG_LIMIT, SolveWorker, _Job, _live_progress,
                           _worker_lock_key, worker_identity_lock)


FAKE = '''#!/usr/bin/env python3
import json, os, signal, sys, time
from pathlib import Path
if sys.argv[1] == "--export-incumbent":
    original, candidate, output = map(Path, sys.argv[2:])
    problem = json.loads(original.read_text())
    if "export_start" in problem:
        Path(problem["export_start"]).touch()
        while not Path(problem["export_release"]).exists():
            time.sleep(0.01)
    output.write_bytes(candidate.read_bytes())
    sys.exit(0)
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
if "primary_start" in problem:
    Path(problem["before_file"]).touch()
    while not Path(problem["primary_start"]).exists():
        time.sleep(0.005)
if mode == "gated":
    counter = 0
    heartbeat = Path(problem["heartbeat"])
    release = Path(problem["release"])
    while not release.exists():
        counter += 1
        temporary = heartbeat.with_suffix(".new")
        temporary.write_text(str(counter))
        temporary.replace(heartbeat)
        time.sleep(0.005)
if mode == "cooperative":
    stop = Path(sys.argv[sys.argv.index("--stop-file") + 1])
    if "--progress-file" in sys.argv:
        progress = Path(sys.argv[sys.argv.index("--progress-file") + 1])
        progress.write_text(json.dumps({"objective": None if problem.get("no_answer") else 21,
                                       "best_bound": 35,
                                       "last_improvement_monotonic": None if problem.get("no_answer") else time.monotonic()}))
    while not stop.exists():
        time.sleep(0.005)
    if "stop_seen" in problem:
        Path(problem["stop_seen"]).touch()
        while not Path(problem["finish_release"]).exists():
            time.sleep(0.005)
    if problem.get("no_answer"):
        print("Status: unknown", file=sys.stderr)
        sys.exit(1)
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
if mode == "cooperative":
    problem["solution"].update(status="feasible", objective=21, best_bound=35)
if mode == "badresult":
    problem["solution"]["objective"] = True
if mode == "badbound":
    problem["solution"]["best_bound"] = 25
if mode == "oversize":
    problem["solution"]["huge"] = "x" * 100000
if "--uniqueness" in sys.argv and mode != "missing_uniqueness":
    problem["solution"]["uniqueness"] = {"status": problem.get("uniqueness_status", "multiple"),
                                          "elapsed_seconds": 0.01}
replacement = path.with_suffix(".new")
if mode in ("double_replace", "primary_gate"):
    primary = dict(problem, solution=dict(problem["solution"]))
    primary["solution"].pop("uniqueness", None)
    fault = problem.get("primary_fault")
    if fault == "alter":
        primary["simulation_duration"] += 1
    if fault == "feasible":
        primary["solution"]["status"] = "feasible"
    if fault == "oversize":
        primary["solution"]["huge"] = "x" * 100000
    if fault == "badreport":
        primary["solution"]["uniqueness"] = {"status": "pending"}
    if fault == "finalreport":
        primary["solution"]["uniqueness"] = problem["solution"]["uniqueness"]
    primary_raw = json.dumps(primary, indent=2) + "\\n"
    if fault == "malformed":
        primary_raw = "{"
    if fault == "missing":
        path.unlink()
    elif fault != "unchanged":
        replacement.write_text(primary_raw)
        replacement.replace(path)
    if "primary_file" in problem:
        Path(problem["primary_file"]).write_text(primary_raw)
    Path(problem["between_file"]).write_text(str(path.stat().st_ino) if path.exists() else "missing")
    while not Path(problem["release"]).exists():
        if "--stop-file" in sys.argv and Path(sys.argv[sys.argv.index("--stop-file") + 1]).exists():
            problem["solution"]["uniqueness"]["status"] = "undetermined"
            break
        time.sleep(0.005)
    if problem.get("final_mode") == "fail":
        print("Status: error", file=sys.stderr)
        sys.exit(1)
    if problem.get("final_mode") == "malformed":
        replacement.write_text("{")
        replacement.replace(path)
        sys.exit(0)
    if problem.get("final_mode") == "oversize":
        problem["solution"]["huge"] = "x" * 100000
replacement.write_text(json.dumps(problem))
replacement.replace(path)
'''


@unittest.skipUnless(sys.platform == "linux", "Remote worker identity locking requires Linux")
class WorkerIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        patcher = mock.patch("remote_worker._worker_lock_directory", return_value=self.folder)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_lock_key_normalizes_broker_spelling_and_excludes_credentials(self):
        key = _worker_lock_key("nats://broker.example", "solver")
        for address in ("broker.example:4222", "nats://BROKER.EXAMPLE.:4222/",
                        "tls://broker.example:4222", "nats://alice:secret@broker.example:4222"):
            with self.subTest(address=address):
                self.assertEqual(_worker_lock_key(address, "solver"), key)
        for address, name in (("nats://broker.example:4223", "solver"),
                              ("nats://other.example:4222", "solver"),
                              ("nats://broker.example:4222", "different")):
            self.assertNotEqual(_worker_lock_key(address, name), key)
        self.assertNotIn("secret", key)

    def test_same_identity_conflicts_but_other_names_and_brokers_are_independent(self):
        with worker_identity_lock("nats://broker.example", "solver"):
            with self.assertRaisesRegex(ValueError, "already in use"):
                with worker_identity_lock("nats://BROKER.EXAMPLE:4222", "solver"):
                    self.fail("Duplicate worker acquired the lock")
            with worker_identity_lock("nats://broker.example", "other"):
                with worker_identity_lock("nats://different.example", "solver"):
                    pass
        with worker_identity_lock("nats://broker.example", "solver"):
            pass

    def test_lock_blocks_another_process_and_releases_after_failure(self):
        script = """from pathlib import Path
import sys
from unittest.mock import patch
from remote_worker import worker_identity_lock
with patch('remote_worker._worker_lock_directory', return_value=Path(sys.argv[1])):
    try:
        with worker_identity_lock('nats://broker.example', 'solver'):
            print('acquired')
    except ValueError as error:
        print(error)
        sys.exit(3)
"""
        def attempt():
            return subprocess.run([sys.executable, "-c", script, str(self.folder)],
                                  capture_output=True, text=True, timeout=5)
        with self.assertRaisesRegex(RuntimeError, "startup failed"):
            with worker_identity_lock("nats://broker.example", "solver"):
                blocked = attempt()
                self.assertEqual(blocked.returncode, 3, blocked.stdout + blocked.stderr)
                self.assertIn("already in use", blocked.stdout)
                raise RuntimeError("startup failed")
        available = attempt()
        self.assertEqual(available.returncode, 0, available.stdout + available.stderr)
        self.assertEqual(available.stdout.strip(), "acquired")

    def test_unsafe_directory_and_symlink_lock_fail_closed(self):
        self.folder.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "private"):
            with worker_identity_lock("nats://broker.example", "solver"):
                self.fail("Accepted an unsafe lock directory")
        self.folder.chmod(0o700)
        target = self.folder / "target"
        target.write_text("untouched")
        lock = self.folder / (_worker_lock_key("nats://broker.example", "solver") + ".lock")
        lock.symlink_to(target)
        with self.assertRaises(OSError):
            with worker_identity_lock("nats://broker.example", "solver"):
                self.fail("Followed a lock symlink")
        self.assertEqual(target.read_text(), "untouched")


@unittest.skipUnless(sys.platform == "linux", "Remote workers currently require Linux")
class RemoteWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.executable = self.folder / "fake_orcas"
        self.executable.write_text(FAKE)
        self.executable.chmod(0o755)
        self.worker = SolveWorker(self.executable)
        self.addCleanup(self.worker.close)

    def request(self, op, job_id="test", **fields):
        if op == "submit":
            fields.setdefault("filename", "problem.json")
        return self.worker.handle({"op": op, "instance": self.worker.instance, "job_id": job_id, **fields})

    def model(self, mode="success", **extra):
        return json.dumps({"simulation_duration": 2, "test_mode": mode, **extra})

    def submit(self, mode="success", job_id="test", settings=None, priority=0, **extra):
        return self.request("submit", job_id, problem_json=self.model(mode, **extra),
                            settings=settings or {}, priority=priority)

    def state(self, job_id="test"):
        reply = self.request("status", job_id)
        self.assertTrue(reply["ok"], reply)
        return reply["job"]

    def wait_state(self, state, job_id="test", timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.state(job_id)
            if job["state"] == state:
                return job
            time.sleep(0.01)
        self.fail(f"Job {job_id} did not become {state}: {job}")

    def gated(self, job_id, priority=0):
        heartbeat = self.folder / (job_id + "-heartbeat")
        release = self.folder / (job_id + "-release")
        reply = self.submit("gated", job_id, priority=priority,
                            heartbeat=str(heartbeat), release=str(release))
        self.assertTrue(reply["ok"], reply)
        return heartbeat, release

    def assert_frozen(self, job_id, heartbeat):
        self.wait_state("paused", job_id)
        before = heartbeat.read_text()
        active = self.state(job_id)["active_seconds"]
        time.sleep(0.08)
        self.assertEqual(heartbeat.read_text(), before)
        self.assertEqual(self.state(job_id)["active_seconds"], active)
        return before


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

    def wait_primary(self, job_id="test", timeout=4):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            reply = self.request("result", job_id)
            if reply.get("result_kind") == "primary":
                return reply
            time.sleep(0.01)
        self.fail(f"Completed primary was not made available: {reply}")

    def primary_gated(self, job_id="test", **extra):
        between = self.folder / (job_id + "-between")
        release = self.folder / (job_id + "-release")
        primary_file = self.folder / (job_id + "-primary")
        reply = self.submit("primary_gate", job_id, settings={"uniqueness": True},
                            between_file=str(between), release=str(release),
                            primary_file=str(primary_file), **extra)
        self.assertTrue(reply["ok"], reply)
        return between, release, primary_file

    def test_success_returns_fresh_result_and_preserves_raw_submission(self):
        raw_file, args_file = self.folder / "raw", self.folder / "args"
        original = '{"simulation_duration":2,"raw_file":' + json.dumps(str(raw_file)) + ',"args_file":' + json.dumps(str(args_file)) + ',"precise":1e-300}'
        response = self.request("submit", problem_json=original)
        self.assertTrue(response["ok"])
        result = self.done()
        self.assertEqual(result["job"]["state"], "succeeded")
        self.assertEqual(result["job"]["objective"], 26)
        self.assertEqual(raw_file.read_text(), original)
        args = json.loads(args_file.read_text())
        options = dict(zip(args[::2], args[1::2]))
        self.assertTrue(options.pop("--progress-file"))
        self.assertTrue(options.pop("--stop-file"))
        self.assertEqual(options.pop("--incumbent-file"), "incumbent.json")
        self.assertEqual(options, {"--backend": "cp_sat", "--time-limit": "0"})
        self.assertEqual(json.loads(result["problem_json"])["solution"]["status"], "optimal")
        self.assertEqual(self.worker.handle({"op": "ping"})["active_job"], None)

    def snapshot(self, job_id="test", token="copy", timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            reply = self.request("snapshot", job_id, request_id=token)
            if reply.get("snapshot_state") != "pending":
                return reply
            time.sleep(0.01)
        self.fail("Snapshot validation timed out")

    def snapshot_fixture(self, job_id, **solution):
        job = self.worker._jobs[job_id]
        document = json.loads(job.original)
        document["solution"] = {
            "backend": "cp_sat", "objective": 0, "status": "feasible",
            "event_timeline": {"simulation_duration": 2, "starts": [[], [], []]},
            "resource_timeline": {"simulation_duration": 2, "levels": {}}, **solution,
        }
        candidate = Path(job.folder.name) / "incumbent.json"
        candidate.write_text(json.dumps(document))
        return candidate

    def test_paused_job_snapshot_preserves_search_and_delivers_after_terminal_ack(self):
        release = self.folder / "finish-job"
        heartbeat = self.folder / "heartbeat"
        export_start, export_release = self.folder / "export-start", self.folder / "export-release"
        self.submit("gated", heartbeat=str(heartbeat), release=str(release),
                    export_start=str(export_start), export_release=str(export_release))
        try:
            self.wait_file(heartbeat)
            self.assertTrue(self.request("pause")["ok"])
            paused = self.wait_state("paused")
            self.assertEqual(self.snapshot()["error"], "snapshot_unavailable")
            sidecar = self.snapshot_fixture("test")
            self.assertEqual(self.request("snapshot", request_id="copy")["snapshot_state"], "pending")
            self.wait_file(export_start)
            self.assertEqual(self.state()["pid"], paused["pid"])
            self.assertTrue(self.state()["held"])
            self.assertEqual(self.request("snapshot", "other", request_id="copy")["error"], "conflict")
            sidecar.unlink()
            self.assertTrue(self.request("resume")["ok"])
            release.touch()
            self.assertEqual(self.done()["job"]["state"], "succeeded")
            self.assertTrue(self.request("ack")["ok"])
        finally:
            export_release.touch()
        copy = self.snapshot()
        self.assertEqual(copy["snapshot_state"], "ready")
        self.assertEqual(json.loads(copy["problem_json"])["solution"]["objective"], 0)
        self.assertTrue(self.request("status")["ok"])
        self.assertEqual(self.worker.handle({"op": "ping"})["retained_jobs"], 0)
        self.assertEqual(self.snapshot(), copy)

    def test_snapshot_validates_candidate_and_enforces_payload_size(self):
        self.gated("test")
        self.wait_file(self.folder / "test-heartbeat")
        self.snapshot_fixture("test", best_bound=-1)
        self.assertEqual(self.snapshot()["error"], "snapshot_failed")
        candidate = self.snapshot_fixture("test")
        doc = json.loads(candidate.read_text())
        doc["changed_requirement"] = True
        candidate.write_text(json.dumps(doc))
        self.assertIn("requirements", self.snapshot(token="different")["message"])
        self.snapshot_fixture("test", padding="x" * 2000)
        self.worker.max_payload = 1024
        self.assertEqual(self.snapshot(token="bigger")["error"], "reply_too_large")
        self.assertEqual(self.state()["state"], "running")

    def test_shutdown_terminates_independent_snapshot_helper(self):
        release = self.folder / "release-solver"
        heartbeat = self.folder / "heartbeat"
        export_start, export_release = self.folder / "export", self.folder / "finish-export"
        self.submit("gated", heartbeat=str(heartbeat), release=str(release),
                    export_start=str(export_start), export_release=str(export_release))
        self.wait_file(heartbeat)
        self.snapshot_fixture("test")
        self.assertEqual(self.request("snapshot", request_id="copy")["snapshot_state"], "pending")
        self.wait_file(export_start)
        helper = self.worker._export_child
        self.worker.close()
        self.assertIsNotNone(helper.poll())

    def test_all_backend_completed_copies_do_not_ack(self):
        for backend in ("cp_sat", "cbc", "glpk", "scip", "highs"):
            with self.subTest(backend=backend):
                self.submit(job_id=backend, settings={"backend": backend})
                result = self.done(backend)
                self.assertEqual(self.snapshot(backend, backend)["problem_json"], result["problem_json"])
                self.assertEqual(self.state(backend)["state"], "succeeded")

    def test_worker_reports_distinct_queue_counts_and_hardware(self):
        first, _ = self.gated("first")
        self.wait_file(first)
        fast, _ = self.gated("fast", priority=3)
        self.wait_file(fast)
        self.wait_state("paused", "first")
        self.submit("gated", job_id="waiting")
        self.submit("gated", job_id="held")
        self.assertTrue(self.request("pause", "held")["ok"])
        info = self.worker.handle({"op": "ping"})
        self.assertIs(info["snapshot"], True)
        self.assertEqual(info["retained_jobs"], 4)
        self.assertEqual(info["job_counts"], {"running": 1, "queued": 1, "paused": 1, "held": 1})
        self.assertGreater(info["hardware"]["logical_cpus"], 0)
        self.assertTrue(info["hardware"]["hostname"])

    def wait_score(self, job_id="test", score=21):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = self.state(job_id)
            if job.get("best_score") == score:
                return job
            time.sleep(0.01)
        self.fail(f"Incumbent was never published: {job}")

    def test_live_score_and_bound_are_distinct_from_a_retrievable_answer(self):
        self.assertTrue(self.worker.handle({"op": "ping"})["keep_best"])
        self.submit("cooperative")
        job = self.wait_score()
        self.assertEqual(job["best_bound"], 35)
        self.assertGreaterEqual(job["seconds_since_improvement"], 0)
        self.assertLessEqual(job["seconds_since_improvement"], job["active_seconds"])
        self.assertFalse(job["primary_available"])
        self.assertNotIn("problem_json", self.request("result"))
        self.assertTrue(self.request("stop")["ok"])
        reply = self.done()
        self.assertEqual(reply["result_kind"], "final")
        saved = json.loads(reply["problem_json"])["solution"]
        self.assertEqual((saved["status"], saved["objective"], saved["best_bound"]), ("feasible", 21, 35))
        self.assertTrue(self.request("stop")["ok"])
        self.assertEqual(self.request("result")["problem_json"], reply["problem_json"])

    def test_improvement_age_excludes_manual_pause_and_preemption_and_freezes_at_finish(self):
        self.submit("cooperative")
        self.wait_score()
        time.sleep(0.08)
        self.assertTrue(self.request("pause")["ok"])
        held = self.wait_state("paused")
        age = held["seconds_since_improvement"]
        time.sleep(0.12)
        self.assertEqual(self.state()["seconds_since_improvement"], age)
        self.assertTrue(self.request("resume")["ok"])
        self.wait_state("running")
        time.sleep(0.08)
        self.assertGreater(self.state()["seconds_since_improvement"], age + 0.04)
        heartbeat, release = self.gated("urgent", priority=10)
        self.wait_file(heartbeat)
        preempted = self.wait_state("paused")
        self.assertFalse(preempted["held"])
        age = preempted["seconds_since_improvement"]
        time.sleep(0.12)
        self.assertEqual(self.state()["seconds_since_improvement"], age)
        release.touch()
        self.done("urgent")
        self.wait_state("running")
        time.sleep(0.08)
        self.assertTrue(self.request("stop")["ok"])
        final = self.done()["job"]
        self.assertGreater(final["seconds_since_improvement"], age + 0.04)
        self.assertLessEqual(final["seconds_since_improvement"], final["active_seconds"])
        time.sleep(0.12)
        self.assertEqual(self.state()["seconds_since_improvement"], final["seconds_since_improvement"])

    def test_improvement_age_does_not_include_initial_queue_wait(self):
        heartbeat, release = self.gated("first", priority=10)
        self.wait_file(heartbeat)
        self.submit("cooperative")
        queued = self.wait_state("queued")
        self.assertNotIn("seconds_since_improvement", queued)
        time.sleep(0.12)
        release.touch()
        self.done("first")
        running = self.wait_score()
        self.assertGreater(running["elapsed_seconds"], running["active_seconds"] + 0.1)
        self.assertLessEqual(running["seconds_since_improvement"], running["active_seconds"])

    def test_delayed_zero_progress_maps_across_multiple_active_periods_without_wall_clock(self):
        job = _Job("clock", "fingerprint", {"backend": "cp_sat"}, "{}", 0, 1, "clock.json", "clock-00001")
        with tempfile.TemporaryDirectory(dir=self.folder) as folder:
            job.folder = type("Folder", (), {"name": folder})()
            progress = Path(folder) / "progress.json"
            job.active_periods = [[100.0, 110.0, 0.0], [200.0, 204.0, 10.0], [300.0, None, 14.0]]
            job.active_seconds = 14.0
            job.active_since = 300.0
            progress.write_text(json.dumps({"objective": 0, "best_bound": 100,
                                            "last_improvement_monotonic": 105.0}))
            with mock.patch("remote_worker.time.time", side_effect=AssertionError("wall clock used")), \
                    mock.patch("remote_worker.time.monotonic", return_value=306.0):
                values = _live_progress(job)
            self.assertEqual(values["best_score"], 0)
            self.assertEqual(values["seconds_since_improvement"], 15.0)
            job.active_periods[-1][1] = 310.0
            job.active_seconds = 24.0
            job.active_since = None
            self.assertEqual(_live_progress(job, now=1000)["seconds_since_improvement"], 19.0)
            # A publication can first be observed after the process paused.
            progress.write_text(json.dumps({"objective": 1, "best_bound": 50,
                                            "last_improvement_monotonic": 302.0}))
            self.assertEqual(_live_progress(job, now=2000)["seconds_since_improvement"], 8.0)
            self.assertEqual(_live_progress(job, now=9000)["seconds_since_improvement"], 8.0)
            # Primary search has ended; later uniqueness work cannot age its last improvement.
            job.progress_active_end = 24.0
            job.active_periods.append([10000.0, None, 24.0])
            job.active_since = 10000.0
            self.assertEqual(_live_progress(job, now=11000)["seconds_since_improvement"], 8.0)

    def test_keep_best_before_first_incumbent_does_not_return_the_input(self):
        self.submit("cooperative", no_answer=True, solution={"status": "optimal", "objective": 999})
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and self.state().get("best_bound") != 35:
            time.sleep(0.01)
        snapshot = self.state()
        self.assertEqual(snapshot.get("best_bound"), 35)
        self.assertIsNone(snapshot.get("best_score"))
        self.assertTrue(self.request("stop")["ok"])
        reply = self.done()
        self.assertNotIn("problem_json", reply)
        self.assertFalse(reply["job"]["primary_available"])
        self.assertEqual(reply["job"]["outcome"], "unknown")

    def test_keep_best_resumes_held_search_for_final_save(self):
        self.submit("cooperative", job_id="held")
        self.wait_score("held")
        self.assertTrue(self.request("pause", "held")["ok"])
        self.wait_state("paused", "held")
        heartbeat, release = self.gated("other", priority=2)
        self.wait_file(heartbeat)
        self.assertTrue(self.request("stop", "held")["ok"])
        self.assertEqual(self.done("held")["job"]["outcome"], "feasible")
        self.wait_state("running", "other")
        release.touch()
        self.assertEqual(self.done("other")["job"]["state"], "succeeded")

    def test_keep_best_during_uniqueness_retains_the_proven_optimum(self):
        self.primary_gated()
        self.wait_primary()
        self.assertTrue(self.request("stop")["ok"])
        final = self.done()
        self.assertEqual(final["result_kind"], "final")
        self.assertEqual(final["job"]["outcome"], "optimal")
        self.assertEqual(final["job"]["uniqueness"], "undetermined")
        self.assertEqual(final["job"]["objective"], 26)

    def test_keep_best_before_launch_leaves_queued_job_untouched(self):
        self.submit("slow", job_id="first", settings={"backend": "cbc"})
        self.wait_state("running", "first")
        self.submit(job_id="queued")
        self.assertEqual(self.request("stop", "queued")["error"], "job_not_started")
        self.assertFalse(self.state("queued").get("keep_best_requested"))
        self.assertEqual(self.state("queued")["state"], "queued")

    def test_all_backends_stop_with_best_and_native_clock_disabled(self):
        for backend in ("cp_sat", "cbc", "highs", "glpk", "scip"):
            with self.subTest(backend=backend):
                args_file = self.folder / backend
                accepted = self.submit("cooperative", job_id=backend,
                                       settings={"backend": backend, "time_limit": 30},
                                       args_file=str(args_file))
                self.assertEqual(accepted["job"]["settings"]["time_limit"], 30)
                args = json.loads(self.wait_file(args_file))
                self.assertEqual(args[args.index("--time-limit") + 1], "0")
                self.assertEqual(args[args.index("--stop-file") + 1], "stop")
                self.assertEqual("--progress-file" in args, backend == "cp_sat")
                self.assertEqual("--incumbent-file" in args, backend == "cp_sat")
                self.assertTrue(self.request("stop", backend)["ok"])
                final = self.done(backend)
                self.assertEqual(final["job"]["state"], "succeeded")
                self.assertEqual(final["job"]["outcome"], "feasible")
                self.assertNotIn("stop_reason", final["job"])

    def test_time_limit_uses_active_clock_and_counts_uniqueness(self):
        job = _Job("clock", "fingerprint", {"backend": "cp_sat", "time_limit": 5},
                   "{}", 0, 1, "clock.json", "clock-00001")
        job.folder = self.temporary
        job.process = mock.Mock()
        job.process.poll.return_value = None
        with mock.patch("remote_worker.time.time", side_effect=AssertionError("wall clock used")):
            self.worker._check_time_limit(job, 10000)
            self.assertFalse(job.keep_best_requested)  # Never-started queue time is free.
            job.state, job.active_seconds = "paused", 2
            self.worker._check_time_limit(job, 10000)
            self.assertFalse(job.keep_best_requested)  # Paused time is free.
            job.state, job.active_since = "running", 100
            job.phase, job.progress_active_end = "uniqueness", 2
            self.worker._check_time_limit(job, 102.99)
            self.assertFalse(job.keep_best_requested)
            self.worker._check_time_limit(job, 103)
        self.assertTrue(job.keep_best_requested)
        self.assertEqual(job.stop_reason, "time_limit")
        self.assertTrue((self.folder / "stop").is_file())
        self.assertIsNone(job.cancel_deadline)
        with mock.patch.object(Path, "touch", side_effect=AssertionError("duplicate stop")):
            self.worker._check_time_limit(job, 200)

    def test_time_limit_natural_exit_cancel_and_manual_stop_win_races(self):
        for state, returned, manual in (("running", 0, False), ("cancelling", None, False),
                                         ("running", None, True)):
            with self.subTest(state=state, exited=returned, manual=manual):
                job = _Job("clock", "fingerprint", {"backend": "cbc", "time_limit": 1},
                           "{}", 0, 1, "clock.json", "clock-00001")
                job.state, job.active_since = state, 100
                job.process = mock.Mock()
                job.process.poll.return_value = returned
                job.keep_best_requested = manual
                with mock.patch.object(self.worker, "_request_keep_best") as stop:
                    self.worker._check_time_limit(job, 200)
                    stop.assert_not_called()
                self.assertIsNone(job.stop_reason)

    def test_expiry_waits_for_orderly_save_without_a_kill_deadline(self):
        seen, release = self.folder / "stop-seen", self.folder / "finish-release"
        self.submit("cooperative", settings={"time_limit": 1},
                    stop_seen=str(seen), finish_release=str(release))
        self.wait_file(seen)
        expired = self.state()
        self.assertEqual(expired["state"], "running")
        self.assertEqual(expired["stop_reason"], "time_limit")
        self.assertTrue(expired["keep_best_requested"])
        self.assertGreaterEqual(expired["active_seconds"], 1)
        # Cancellation escalates after one second; budget expiry must not do so.
        time.sleep(1.1)
        self.assertEqual(self.state()["pid"], expired["pid"])
        self.assertEqual(self.state()["state"], "running")
        release.touch()
        final = self.done()
        self.assertEqual(final["job"]["state"], "succeeded")
        self.assertEqual(final["job"]["outcome"], "feasible")
        self.assertEqual(final["job"]["objective"], 21)
        self.assertEqual(final["result_kind"], "final")

    def test_time_limit_before_first_answer_preserves_input_and_reports_reason(self):
        self.submit("cooperative", settings={"time_limit": 1}, no_answer=True,
                    solution={"status": "optimal", "objective": 999})
        final = self.done()
        self.assertEqual(final["job"]["state"], "failed")
        self.assertEqual(final["job"]["outcome"], "unknown")
        self.assertEqual(final["job"]["stop_reason"], "time_limit")
        self.assertIn("Time limit reached before", final["job"]["message"])
        self.assertNotIn("problem_json", final)

    def test_budget_excludes_real_queue_manual_pause_and_preemption(self):
        self.gated("blocker", priority=10)
        self.wait_state("running", "blocker")
        args_file = self.folder / "budget-args"
        self.submit("cooperative", settings={"time_limit": 1}, args_file=str(args_file))
        time.sleep(1.1)
        queued = self.state()
        self.assertEqual(queued["state"], "queued")
        self.assertEqual(queued["active_seconds"], 0)
        self.assertNotIn("stop_reason", queued)
        self.request("pause", "blocker")
        self.wait_file(args_file)
        self.request("pause")
        paused = self.wait_state("paused")
        time.sleep(1.1)
        self.assertEqual(self.state()["active_seconds"], paused["active_seconds"])
        self.assertNotIn("stop_reason", self.state())
        self.request("resume")
        self.wait_state("running")
        self.request("resume", "blocker")
        preempted = self.wait_state("paused")
        time.sleep(0.1)
        self.assertEqual(self.state()["active_seconds"], preempted["active_seconds"])
        self.assertNotIn("stop_reason", self.state())
        self.request("cancel", "blocker")
        final = self.done()["job"]
        self.assertEqual(final["state"], "succeeded")
        self.assertEqual(final["stop_reason"], "time_limit")
        self.assertGreaterEqual(final["active_seconds"], 1)
        self.assertGreater(final["elapsed_seconds"], final["active_seconds"] + 2)

    def test_time_limit_during_uniqueness_preserves_completed_optimum(self):
        between, release = self.folder / "between", self.folder / "release"
        self.submit("primary_gate", settings={"uniqueness": True, "time_limit": 1},
                    between_file=str(between), release=str(release))
        primary = self.wait_primary()
        self.assertEqual(primary["job"]["phase"], "uniqueness")
        final = self.done()
        self.assertEqual(final["job"]["stop_reason"], "time_limit")
        self.assertEqual(final["job"]["outcome"], "optimal")
        self.assertEqual(final["job"]["objective"], 26)
        self.assertEqual(final["job"]["uniqueness"], "undetermined")
        self.assertEqual(final["result_kind"], "final")

    def test_queued_duplicate_and_conflict_do_not_start_another_solve(self):
        pid_file = self.folder / "pid"
        original = self.model("slow", pid_file=str(pid_file))
        request = {"op": "submit", "instance": self.worker.instance, "job_id": "one",
                   "filename": "problem.json", "problem_json": original}
        self.assertTrue(self.worker.handle(request)["ok"])
        pid = self.wait_file(pid_file)
        self.assertTrue(self.worker.handle(request)["ok"])
        self.assertEqual(self.submit(job_id="two")["job"]["state"], "queued")
        self.assertIsNone(self.state("two")["pid"])
        self.assertEqual(self.request("submit", "one", problem_json=self.model())["error"], "conflict")
        self.assertEqual(self.wait_file(pid_file), pid)
        self.assertEqual(self.request("status", "one")["job"]["state"], "running")
        self.assertNotIn("problem_json", self.request("result", "one"))
        self.assertEqual(self.request("ack", "one")["error"], "job_running")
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

    def test_two_atomic_saves_keep_the_original_inode_reserved_until_validation(self):
        between = self.folder / "between"
        release = self.folder / "release"
        self.submit("double_replace", settings={"uniqueness": True},
                    between_file=str(between), release=str(release))
        replaced_inode = int(self.wait_file(between))
        with self.worker._condition:
            job = self.worker._jobs["test"]
            descriptor = job.original_fd
            self.assertIsNotNone(descriptor)
            identity = os.fstat(descriptor)
            self.assertEqual((identity.st_dev, identity.st_ino), job.original_identity)
            self.assertEqual(identity.st_nlink, 0)
            self.assertNotEqual(identity.st_ino, replaced_inode)
            self.assertEqual(os.pread(descriptor, len(job.original.encode("utf-8")), 0),
                             job.original.encode("utf-8"))
            self.assertFalse(os.get_inheritable(descriptor))
        release.touch()
        result = self.done()
        self.assertEqual(result["job"]["state"], "succeeded", result)
        self.assertEqual(result["job"]["uniqueness"], "multiple")
        self.assertIsNone(job.original_fd)
        with self.assertRaises(OSError):
            os.fstat(descriptor)

    def test_result_returns_completed_primary_then_final_result(self):
        between, release, primary_file = self.primary_gated()
        self.wait_file(between)
        early = self.wait_primary()
        self.assertEqual(early["job"]["state"], "running")
        self.assertEqual(early["job"]["phase"], "uniqueness")
        self.assertTrue(early["job"]["primary_available"])
        self.assertEqual(self.snapshot()["problem_json"], early["problem_json"])
        self.assertEqual(self.state()["phase"], "uniqueness")
        self.assertEqual(early["job"]["objective"], 26)
        self.assertEqual(early["job"]["outcome"], "optimal")
        self.assertNotIn("uniqueness", early["job"])
        self.assertEqual(early["problem_json"], primary_file.read_text())
        again = self.request("result")
        self.assertEqual(again["result_kind"], "primary")
        self.assertEqual(again["problem_json"], early["problem_json"])
        status = self.request("status")
        self.assertNotIn("problem_json", status)
        self.assertNotIn("result_kind", status)
        # The first completed publication is cached, not polled as an improving
        # solution stream. The final result will still be checked separately.
        with mock.patch.object(self.worker, "_saved_output", wraps=self.worker._saved_output) as read:
            time.sleep(0.25)
            self.assertEqual(read.call_count, 0)
        release.touch()
        final = self.done()
        self.assertEqual(final["job"]["state"], "succeeded")
        self.assertEqual(final["result_kind"], "final")
        self.assertEqual(final["job"]["uniqueness"], "multiple")
        self.assertTrue(final["job"]["primary_available"])
        self.assertIsNone(final["job"]["phase"])
        self.assertNotEqual(final["problem_json"], early["problem_json"])
        self.assertEqual(self.request("result"), final)
        self.assertIsNone(self.worker._jobs["test"].primary)

    def test_saved_output_reads_opened_publication_when_path_is_replaced(self):
        between, release, primary_file = self.primary_gated()
        self.wait_file(between)
        self.wait_primary()
        original_open = Path.open
        with self.worker._condition:
            job = self.worker._jobs["test"]
            replacement = job.model.with_suffix(".race")
            later = json.loads(primary_file.read_text())
            later["solution"]["uniqueness"] = {"status": "unique"}
            replacement.write_text(json.dumps(later))

            def replace_after_open(path, *args, **kwargs):
                stream = original_open(path, *args, **kwargs)
                if path == job.model:
                    replacement.replace(job.model)
                return stream

            with mock.patch.object(Path, "open", replace_after_open):
                saved = self.worker._saved_output(job)
            self.assertEqual(saved, primary_file.read_text())
            self.assertEqual(json.loads(job.model.read_text())["solution"]["uniqueness"]["status"], "unique")
        release.touch()
        self.assertEqual(self.done()["job"]["uniqueness"], "multiple")

    def test_no_primary_before_first_publication_and_cancel_never_reuses_input_solution(self):
        start, before = self.folder / "start", self.folder / "before"
        old = {"status": "optimal", "objective": 999,
               "event_timeline": {"simulation_duration": 2, "starts": [[], [], []]},
               "resource_timeline": {"simulation_duration": 2, "levels": {}}}
        self.primary_gated(primary_start=str(start), before_file=str(before), solution=old)
        self.wait_file(before)
        time.sleep(0.2)
        reply = self.request("result")
        self.assertEqual(reply["job"]["state"], "running")
        self.assertEqual(reply["job"]["phase"], "solving")
        self.assertFalse(reply["job"]["primary_available"])
        self.assertNotIn("objective", reply["job"])
        self.assertNotIn("problem_json", reply)
        self.request("cancel")
        self.done()
        cancelled = self.request("result")
        self.assertEqual(cancelled["job"]["state"], "cancelled")
        self.assertFalse(cancelled["job"]["primary_available"])
        self.assertIsNone(cancelled["job"]["phase"])
        self.assertNotIn("problem_json", cancelled)

    def test_primary_survives_pause_resume_and_cancel_during_uniqueness(self):
        between, _, _ = self.primary_gated()
        self.wait_file(between)
        early = self.wait_primary()
        pid = early["job"]["pid"]
        self.request("pause")
        paused = self.wait_state("paused")
        self.assertEqual(paused["phase"], "uniqueness")
        self.assertEqual(self.request("result")["problem_json"], early["problem_json"])
        self.request("resume")
        self.assertEqual(self.wait_state("running")["pid"], pid)
        self.request("pause")
        self.wait_state("paused")
        self.request("cancel")
        final = self.done()
        self.assertEqual(final["job"]["state"], "cancelled")
        self.assertEqual(final["result_kind"], "primary")
        self.assertEqual(final["problem_json"], early["problem_json"])
        retained = self.request("result")
        self.assertEqual(retained["result_kind"], "primary")
        self.assertEqual(retained["problem_json"], early["problem_json"])
        self.assertEqual(retained["job"]["objective"], 26)
        self.assertEqual(retained["job"]["outcome"], "optimal")
        self.assertIsNone(retained["job"]["phase"])

    def test_primary_is_retained_when_later_uniqueness_fails(self):
        for final_mode in ("fail", "malformed"):
            with self.subTest(final_mode=final_mode):
                between, release, _ = self.primary_gated(final_mode, final_mode=final_mode)
                self.wait_file(between)
                early = self.wait_primary(final_mode)
                release.touch()
                failed = self.done(final_mode)
                self.assertEqual(failed["job"]["state"], "failed")
                self.assertEqual(failed["result_kind"], "primary")
                self.assertEqual(failed["problem_json"], early["problem_json"])
                self.assertTrue(failed["job"]["message"])
                retained = self.request("result", final_mode)
                self.assertEqual(retained["result_kind"], "primary")
                self.assertEqual(retained["problem_json"], early["problem_json"])
                self.assertEqual(retained["job"]["outcome"], "optimal")

    def test_bad_publications_never_signal_uniqueness_or_break_scheduler(self):
        self.worker.close()
        self.worker = SolveWorker(self.executable, max_payload=2048)
        self.addCleanup(self.worker.close)
        for fault in ("missing", "unchanged", "alter", "malformed", "oversize", "badreport", "feasible"):
            with self.subTest(fault=fault):
                between, release, _ = self.primary_gated(fault, primary_fault=fault)
                self.wait_file(between)
                time.sleep(0.2)
                reply = self.request("result", fault)
                self.assertTrue(reply["ok"], reply)
                self.assertEqual(reply["job"]["phase"], "solving")
                self.assertFalse(reply["job"]["primary_available"])
                self.assertNotIn("problem_json", reply)
                release.touch()
                self.assertEqual(self.done(fault)["job"]["state"], "succeeded")

    def test_final_publication_seen_before_exit_keeps_completed_report(self):
        between, release, _ = self.primary_gated(primary_fault="finalreport")
        self.wait_file(between)
        early = self.wait_primary()
        self.assertEqual(early["result_kind"], "primary")
        self.assertEqual(early["job"]["uniqueness"], "multiple")
        self.assertEqual(json.loads(early["problem_json"])["solution"]["uniqueness"]["status"], "multiple")
        release.touch()
        self.assertEqual(self.done()["result_kind"], "final")

    def test_final_cleanup_captures_primary_even_before_next_poll(self):
        with self.worker._condition:
            self.submit("missing_uniqueness", settings={"uniqueness": True})
            self.worker._jobs["test"].primary_check_at = time.monotonic() + 60
        failed = self.done()
        self.assertEqual(failed["job"]["state"], "failed")
        self.assertEqual(failed["result_kind"], "primary")
        retained = self.request("result")
        self.assertEqual(retained["result_kind"], "primary")
        self.assertEqual(retained["job"]["objective"], 26)

    def test_result_needs_no_stage_selector_and_rejects_removed_field(self):
        self.submit()
        self.done()
        for value in (True, False, None, 0, 1, "true", [], {}):
            self.assertEqual(self.request("result", primary=value)["error"], "invalid_request")
        self.assertEqual(self.request("result")["result_kind"], "final")

    def test_phase_remains_unstarted_for_queued_and_held_jobs(self):
        heartbeat, _ = self.gated("active")
        self.wait_file(heartbeat)
        queued = self.submit("slow", job_id="queued")["job"]
        self.assertIsNone(queued["phase"])
        self.assertFalse(queued["primary_available"])
        held = self.request("pause", "queued")["job"]
        self.assertEqual(held["state"], "paused")
        self.assertIsNone(held["phase"])
        self.assertEqual(self.state("active")["phase"], "solving")

    def test_original_descriptors_close_on_failure_cancellation_and_shutdown(self):
        opened = []
        original_open = os.open

        def remember_open(path, flags, *args, **kwargs):
            descriptor = original_open(path, flags, *args, **kwargs)
            if os.fspath(path).endswith("problem.json"):
                opened.append(descriptor)
            return descriptor

        with mock.patch("remote_worker.os.open", side_effect=remember_open):
            for mode in ("fail", "unchanged", "badresult"):
                self.submit(mode, job_id=mode)
                self.assertEqual(self.done(mode)["job"]["state"], "failed")
                self.assertIsNone(self.worker._jobs[mode].original_fd)
                with self.assertRaises(OSError):
                    os.fstat(opened[-1])
            heartbeat, _ = self.gated("cancelled")
            self.wait_file(heartbeat)
            self.request("cancel", "cancelled")
            self.done("cancelled")
            self.assertIsNone(self.worker._jobs["cancelled"].original_fd)
            with self.assertRaises(OSError):
                os.fstat(opened[-1])
            heartbeat, _ = self.gated("shutdown")
            self.wait_file(heartbeat)
            self.worker.close()
            self.assertIsNone(self.worker._jobs["shutdown"].original_fd)
            with self.assertRaises(OSError):
                os.fstat(opened[-1])
        self.assertEqual(len(opened), 5)

    def test_original_descriptor_closes_when_process_launch_fails(self):
        opened = []
        original_open = os.open

        def remember_open(path, flags, *args, **kwargs):
            descriptor = original_open(path, flags, *args, **kwargs)
            if os.fspath(path).endswith("problem.json"):
                opened.append(descriptor)
            return descriptor

        with mock.patch("remote_worker.os.open", side_effect=remember_open), \
                mock.patch("remote_worker.subprocess.Popen", side_effect=OSError("test launch failure")):
            self.submit()
            result = self.done()
        self.assertEqual(result["job"]["state"], "failed", result)
        self.assertIn("test launch failure", result["job"]["message"])
        self.assertEqual(len(opened), 1)
        self.assertIsNone(self.worker._jobs["test"].original_fd)
        with self.assertRaises(OSError):
            os.fstat(opened[0])

    def test_failure_logs_are_drained_and_bounded(self):
        self.submit("logfail")
        result = self.done()["job"]
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["outcome"], "error")
        self.assertEqual(len(result["stdout"]), LOG_LIMIT)
        self.assertLessEqual(len(result["stderr"]), LOG_LIMIT)
        self.assertIn("Status: error", result["stderr"])

    def test_bad_or_changed_result_is_rejected(self):
        for mode in ("alter", "badresult", "badbound"):
            with self.subTest(mode=mode):
                self.submit(mode, job_id=mode)
                result = self.done(mode)
                self.assertEqual(result["job"]["state"], "failed")
                self.assertNotIn("problem_json", result)
                if mode == "badbound":
                    self.assertIn("upper bound", result["job"]["message"])

    def test_payload_output_and_retained_job_limits(self):
        self.worker.close()
        self.worker = SolveWorker(self.executable, max_jobs=1, max_payload=2048)
        self.addCleanup(self.worker.close)
        self.assertEqual(self.request("submit", problem_json="x" * 2049)["error"], "document_too_large")
        self.submit("oversize")
        result = self.done()
        self.assertEqual(result["job"]["state"], "failed")
        self.assertIn("broker payload limit is 2048 bytes", result["job"]["message"])
        self.assertNotIn("problem_json", result)
        self.assertEqual(self.submit(job_id="next")["error"], "capacity")
        self.assertTrue(self.request("ack")["ok"])
        self.assertTrue(self.request("status")["ok"])
        self.assertEqual(self.worker.handle({"op": "ping"})["retained_jobs"], 0)
        self.assertTrue(self.submit(job_id="next")["ok"])
        self.assertEqual(self.done("next")["job"]["state"], "succeeded")

    def test_final_result_remains_until_acknowledged_and_cleanup_is_idempotent(self):
        self.worker.close()
        self.worker = SolveWorker(self.executable, max_jobs=1)
        self.addCleanup(self.worker.close)
        first = self.submit()["job"]
        final = self.done()
        self.assertEqual(self.request("result")["problem_json"], final["problem_json"])
        self.assertEqual(self.submit(job_id="next")["error"], "capacity")
        reply = self.request("ack")
        self.assertEqual(reply, {"ok": True, "instance": self.worker.instance, "acknowledged": "test"})
        self.assertEqual(self.request("ack"), reply)
        self.assertEqual(self.request("result")["problem_json"], final["problem_json"])
        second = self.submit(job_id="next")["job"]
        self.assertEqual(second["number"], first["number"] + 1)
        self.assertNotEqual(second["name"], first["name"])
        self.assertEqual(self.request("ack"), reply)
        self.assertEqual(self.done("next")["job"]["state"], "succeeded")

    def test_delivery_receipt_supports_existing_observers_only(self):
        original = self.submit()["job"]
        final = self.done()
        self.assertTrue(self.request("ack")["ok"])
        self.assertEqual(self.request("result"), final)
        self.assertEqual(self.request("status")["job"]["state"], "succeeded")
        # A get client may resolve the name before another client acknowledges
        # delivery, then send its first exact-ID copy request afterward.
        copied = self.snapshot(token="resolved-before-ack")
        self.assertEqual(copied["snapshot_state"], "ready")
        self.assertEqual(copied["problem_json"], final["problem_json"])
        self.assertEqual(self.worker.handle({"op": "list", "instance": self.worker.instance})["jobs"], [])
        for selector in (str(original["number"]), f"{original['number']:05d}", original["name"]):
            for op in ("status", "result"):
                reply = self.worker.handle({"op": op, "instance": self.worker.instance, "job": selector})
                self.assertEqual(reply["error"], "unknown_job")
        for op in ("pause", "resume", "stop", "cancel"):
            self.assertEqual(self.request(op)["error"], "unknown_job")
        self.assertEqual(self.submit()["error"], "conflict")
        self.assertEqual(self.worker.handle({"op": "ping"})["retained_jobs"], 0)

    def test_no_answer_delivery_receipt_preserves_the_actual_terminal_outcome(self):
        self.submit("cooperative", no_answer=True)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and self.state().get("best_bound") != 35:
            time.sleep(0.01)
        self.assertTrue(self.request("stop")["ok"])
        final = self.done()
        self.assertEqual(final["job"]["state"], "failed")
        self.assertEqual(final["job"]["outcome"], "unknown")
        self.assertIn("Stopped before a feasible schedule", final["job"]["message"])
        self.assertTrue(self.request("ack")["ok"])
        self.assertEqual(self.request("result"), final)
        self.assertNotIn("problem_json", self.request("result"))
        self.assertTrue(self.request("ack")["ok"])

    def test_delivery_receipt_expires_after_two_minutes_without_reads(self):
        self.submit()
        final = self.done()
        self.assertTrue(self.request("ack")["ok"])
        now = time.monotonic()
        # Hold the scheduler lock while advancing the receipt clock so active
        # subprocess scheduling never observes this controlled test time.
        with self.worker._condition:
            with mock.patch("remote_worker.time.monotonic", return_value=now + COPY_RETENTION_SECONDS - 1):
                self.assertEqual(self.request("result"), final)
            with mock.patch("remote_worker.time.monotonic", return_value=now + COPY_RETENTION_SECONDS + 1):
                self.assertEqual(self.request("result"), final)
            with mock.patch("remote_worker.time.monotonic", return_value=now + 2 * COPY_RETENTION_SECONDS + 2):
                self.assertEqual(self.request("status")["error"], "unknown_job")
        self.assertTrue(self.request("ack")["ok"])

    def test_delivery_receipts_have_a_bounded_count_and_do_not_fill_the_queue(self):
        self.worker.close()
        self.worker = SolveWorker(self.executable, max_jobs=1)
        self.addCleanup(self.worker.close)
        for number in range(17):
            job_id = f"job-{number}"
            self.assertTrue(self.submit(job_id=job_id)["ok"])
            self.assertEqual(self.done(job_id)["job"]["state"], "succeeded")
            self.assertTrue(self.request("ack", job_id)["ok"])
            self.assertEqual(self.worker.handle({"op": "ping"})["retained_jobs"], 0)
        self.assertEqual(self.request("result", "job-0")["error"], "unknown_job")
        self.assertEqual(self.request("result", "job-16")["job"]["state"], "succeeded")

    def test_ack_requires_exact_identity_and_matching_worker(self):
        self.submit()
        self.done()
        base = {"op": "ack", "instance": self.worker.instance}
        for fields in ({}, {"job": "1"}, {"job_id": "test", "job": "1"},
                       {"job_id": ""}, {"job_id": []}, {"job_id": "a" * 65},
                       {"job_id": "../test"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.worker.handle({**base, **fields})["error"], "invalid_request")
        for job_id in ("test", "absent"):
            reply = self.worker.handle({**base, "instance": "previous", "job_id": job_id})
            self.assertEqual(reply["error"], "worker_restarted")
        self.assertEqual(self.request("forget")["error"], "invalid_request")
        self.assertEqual(self.request("result")["result_kind"], "final")
        self.assertTrue(self.request("ack")["ok"])

    def test_primary_delivery_cannot_ack_unfinished_uniqueness(self):
        between, release, _ = self.primary_gated()
        self.wait_file(between)
        primary = self.wait_primary()
        self.assertEqual(self.request("ack")["error"], "job_running")
        self.assertEqual(self.request("result")["problem_json"], primary["problem_json"])
        release.touch()
        self.assertEqual(self.done()["result_kind"], "final")
        self.assertTrue(self.request("ack")["ok"])
        self.assertEqual(self.worker.handle({"op": "ping"})["retained_jobs"], 0)

    def test_failed_and_cancelled_outcomes_are_retained_until_acknowledged(self):
        self.submit("fail", job_id="failed")
        self.assertEqual(self.done("failed")["job"]["state"], "failed")
        self.submit("slow", job_id="cancelled")
        self.request("cancel", "cancelled")
        self.assertEqual(self.done("cancelled")["job"]["state"], "cancelled")
        for job_id in ("failed", "cancelled"):
            self.assertNotIn("problem_json", self.request("result", job_id))
            self.assertTrue(self.request("ack", job_id)["ok"])
            self.assertEqual(self.request("result", job_id)["job"]["state"], job_id)
            self.assertNotIn("problem_json", self.request("result", job_id))
            self.assertTrue(self.request("ack", job_id)["ok"])

    def test_oversized_final_keeps_the_deliverable_completed_answer(self):
        self.worker.close()
        self.worker = SolveWorker(self.executable, max_payload=2048)
        self.addCleanup(self.worker.close)
        between, release, _ = self.primary_gated(final_mode="oversize")
        self.wait_file(between)
        primary = self.wait_primary()
        release.touch()
        failed = self.done()
        self.assertEqual(failed["job"]["state"], "failed")
        self.assertIn("broker payload limit is 2048 bytes", failed["job"]["message"])
        self.assertEqual(failed["problem_json"], primary["problem_json"])
        self.assertEqual(failed["result_kind"], "primary")
        self.assertTrue(self.request("ack")["ok"])

    def test_document_size_follows_broker_limit_without_an_independent_one_mib_cap(self):
        self.worker.close()
        self.worker = SolveWorker(self.executable, max_payload=2 * 1024 * 1024)
        self.addCleanup(self.worker.close)
        original = self.model(padding="x" * (1024 * 1024 + 1))
        self.assertTrue(self.request("submit", problem_json=original)["ok"])
        result = self.done()
        self.assertEqual(result["job"]["state"], "succeeded")
        self.assertGreater(len(result["problem_json"]), 1024 * 1024)
        for limit in (0, -1, True, 1.5, "2048"):
            with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, "max_payload"):
                SolveWorker(self.executable, max_payload=limit)

    def test_validation_and_stale_worker_instance_have_no_side_effects(self):
        for request in (None, [], {}, {"op": "unknown"}, {"op": "ping", "unexpected": 1}):
            self.assertEqual(self.worker.handle(request)["error"], "invalid_request")
        self.assertEqual(self.worker.handle({"op": "submit", "instance": "old", "job_id": "old", "problem_json": self.model()})["error"], "worker_restarted")
        for settings in ({"backend": []}, {"threads": True}, {"time_limit": 0.5},
                         {"time_limit": -1}, {"time_limit": True}, {"time_limit": 2 ** 31},
                         {"seed": 2 ** 31}, {"arbitrary_arg": 1},
                         {"backend": "cbc", "threads": 1}, {"backend": "glpk", "threads": 1},
                         {"backend": "glpk", "seed": 1}):
            with self.subTest(settings=settings):
                self.assertEqual(self.request("submit", problem_json=self.model(), settings=settings)["error"], "invalid_request")
        for job_id in ("", "a" * 65, "../file", 3):
            self.assertEqual(self.request("submit", job_id, problem_json=self.model())["error"], "invalid_request")
        self.assertEqual(self.request("submit", problem_json="\ud800")["error"], "invalid_request")
        self.assertEqual(self.worker.handle({"op": "ping"})["retained_jobs"], 0)

    def test_thread_selection_reaches_the_solver_process(self):
        for backend in ("cp_sat", "highs", "scip", "cbc", "glpk"):
            counts = (None, 0) if backend in {"cbc", "glpk"} else (None, 0, 8)
            for count in counts:
                with self.subTest(backend=backend, threads=count):
                    job_id = f"{backend}-{count}"
                    args_file = self.folder / job_id
                    settings = {"backend": backend}
                    if count is not None:
                        settings["threads"] = count
                    self.submit(job_id=job_id, settings=settings, args_file=str(args_file))
                    job = self.done(job_id)["job"]
                    self.assertEqual(job["state"], "succeeded")
                    args = json.loads(args_file.read_text())
                    if count is None:
                        self.assertNotIn("threads", job["settings"])
                        self.assertNotIn("--threads", args)
                    else:
                        self.assertEqual(job["settings"]["threads"], count)
                        self.assertEqual(args[args.index("--threads") + 1], str(count))

    def test_real_solver_integral_spellings_and_zero_with_huge_exponent(self):
        root = Path(__file__).resolve().parents[1]
        if not (root / "bin/orcas").is_file() or not (root / "bin/echo").is_file():
            self.skipTest("Build ORCAS and Echo for the real JSON boundary test")
        original = subprocess.run(
            [str(root / "bin/echo"), str(root / "problems/camera_mission/problem_statement.echo")],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout
        original = re.sub(r'("simulation_duration"\s*:\s*)10\b', r'\g<1>1e1', original)
        original = re.sub(r'("duration"\s*:\s*)2\b', r'\g<1>2.0', original)
        original = re.sub(r'("utility"\s*:\s*)10\b', r'\g<1>1e1', original)
        original = re.sub(r'("utility"\s*:\s*)0\b', lambda match: match.group(1) + "0e" + "9" * 50,
                          original, count=1)
        self.worker.close()
        self.worker = SolveWorker(root / "bin/orcas")
        self.addCleanup(self.worker.close)
        self.assertTrue(self.request("submit", problem_json=original, settings={"time_limit": 0})["ok"])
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
            "import time\nfrom pathlib import Path\nfrom remote_worker import SolveWorker\n"
            f"w=SolveWorker(Path({str(self.executable)!r}))\n"
            f"w.handle({{'op':'submit','instance':w.instance,'job_id':'test','filename':'problem.json','problem_json':{original!r}}})\n"
            "time.sleep(30)\n"
        )
        parent = subprocess.Popen([sys.executable, "-c", program], cwd=Path(__file__).resolve().parents[1])
        self.addCleanup(lambda: parent.poll() is None and parent.kill())
        pid = int(self.wait_file(pid_file))
        parent.kill()
        parent.wait(timeout=5)
        # The killed worker cannot reap its child. A zombie has stopped work;
        # namespace-aware /proc lookup avoids mistaking an unrelated host PID.
        namespace = os.readlink("/proc/self/ns/pid")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            alive = False
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    if os.readlink(entry / "ns/pid") != namespace:
                        continue
                    status = (entry / "status").read_text()
                    number = next(line for line in status.splitlines() if line.startswith("NSpid:")).split()[-1]
                    if int(number) == pid:
                        alive = not re.search(r"^State:\s+Z", status, re.MULTILINE)
                        break
                except (OSError, StopIteration):
                    continue
            if not alive:
                break
            time.sleep(0.01)
        else:
            os.kill(pid, signal.SIGKILL)
            self.fail("Solver kept running after its worker died")

    def test_preemption_freezes_then_resumes_same_live_search(self):
        heartbeat, release = self.gated("low", priority=1)
        self.wait_file(heartbeat)
        low = self.wait_state("running", "low")
        high_heartbeat, high_release = self.gated("high", priority=10)
        self.wait_file(high_heartbeat)
        self.wait_state("running", "high")
        count = int(self.assert_frozen("low", heartbeat))
        self.assertFalse(self.state("low")["held"])
        self.assertEqual(self.state("low")["pid"], low["pid"])
        high_release.touch()
        self.assertEqual(self.done("high")["job"]["objective"], 26)
        resumed = self.wait_state("running", "low")
        self.assertEqual(resumed["pid"], low["pid"])
        deadline = time.monotonic() + 2
        while int(heartbeat.read_text()) <= count and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertGreater(int(heartbeat.read_text()), count)
        release.touch()
        self.assertEqual(self.done("low")["job"]["state"], "succeeded")

    def test_manual_pause_holds_and_resume_only_makes_eligible(self):
        old_heartbeat, old_release = self.gated("older", priority=1)
        self.wait_file(old_heartbeat)
        older = self.wait_state("running", "older")
        self.assertTrue(self.request("pause", "older")["ok"])
        self.assert_frozen("older", old_heartbeat)
        self.assertTrue(self.state("older")["held"])
        self.assertIsNone(self.worker.handle({"op": "ping"})["active_job"])
        new_heartbeat, new_release = self.gated("newer", priority=1)
        self.wait_file(new_heartbeat)
        self.wait_state("running", "newer")
        self.request("resume", "older")
        self.assert_frozen("older", old_heartbeat)
        self.assertFalse(self.state("older")["held"])
        self.assertEqual(self.state("newer")["state"], "running")
        new_release.touch()
        self.done("newer")
        self.assertEqual(self.wait_state("running", "older")["pid"], older["pid"])
        old_release.touch()
        self.done("older")

    def test_queued_fifo_manual_hold_and_reprioritization(self):
        first_heartbeat, first_release = self.gated("first", priority=10)
        self.wait_file(first_heartbeat)
        second_heartbeat, second_release = self.gated("second", priority=1)
        third_heartbeat, third_release = self.gated("third", priority=1)
        self.assertEqual(self.state("second")["state"], "queued")
        self.assertEqual(self.state("third")["state"], "queued")
        self.assertFalse(second_heartbeat.exists())
        self.assertFalse(third_heartbeat.exists())
        self.assertEqual(self.request("pause", "second")["job"]["state"], "paused")
        self.assertIsNone(self.state("second")["pid"])
        self.request("resume", "second")
        first_release.touch()
        self.done("first")
        self.wait_file(second_heartbeat)
        self.wait_state("running", "second")
        self.assertFalse(third_heartbeat.exists())
        self.assertTrue(self.request("priority", "third", priority=2)["ok"])
        self.wait_file(third_heartbeat)
        self.assert_frozen("second", second_heartbeat)
        jobs = self.worker.handle({"op": "list", "instance": self.worker.instance})["jobs"]
        self.assertEqual([job["job_id"] for job in jobs], ["first", "third", "second"])
        self.request("priority", "third", priority=0)
        self.wait_state("running", "second")
        self.assert_frozen("third", third_heartbeat)
        second_release.touch()
        self.done("second")
        self.wait_state("running", "third")
        third_release.touch()
        self.done("third")

    def test_cancel_queued_and_paused_without_start_or_resume(self):
        heartbeat, _ = self.gated("active", priority=10)
        self.wait_file(heartbeat)
        queued_heartbeat, _ = self.gated("queued", priority=1)
        self.assertEqual(self.request("cancel", "queued")["job"]["state"], "cancelled")
        self.assertFalse(queued_heartbeat.exists())
        self.request("pause", "active")
        self.assert_frozen("active", heartbeat)
        pid = self.state("active")["pid"]
        self.request("cancel", "active")
        self.assertEqual(self.done("active")["job"]["state"], "cancelled")
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_close_reaps_all_paused_and_running_children(self):
        pids = []
        for priority in range(1, 5):
            job_id = str(priority)
            heartbeat, _ = self.gated(job_id, priority=priority)
            self.wait_file(heartbeat)
            pids.append(self.wait_state("running", job_id)["pid"])
        self.worker.close()
        for pid in pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_priority_validation_and_original_submission_idempotency(self):
        heartbeat, _ = self.gated("first", priority=1)
        self.wait_file(heartbeat)
        original = self.model("gated", heartbeat=str(heartbeat), release=str(self.folder / "first-release"))
        self.request("priority", "first", priority=7)
        retry = self.request("submit", "first", problem_json=original, priority=1)
        self.assertTrue(retry["ok"], retry)
        self.assertEqual(retry["job"]["priority"], 7)
        self.assertEqual(self.request("submit", "first", problem_json=original, priority=7)["error"], "conflict")
        for value in (None, True, -1, 2**31, "1", 1.0):
            self.assertEqual(self.request("priority", "first", priority=value)["error"], "invalid_request")
            self.assertEqual(self.request("submit", "invalid", problem_json=self.model(), priority=value)["error"], "invalid_request")
        self.request("cancel", "first")
        self.done("first")
        for op in ("pause", "resume", "priority"):
            self.assertEqual(self.request(op, "first", **({"priority": 1} if op == "priority" else {}))["error"], "job_finished")
        self.assertEqual(self.worker.handle({"op": "list", "instance": "old"})["error"], "worker_restarted")
        self.assertEqual(self.worker.handle({"op": "list", "instance": self.worker.instance, "job_id": "first"})["error"], "invalid_request")

    def test_controls_during_bootstrap_and_immediate_close_are_safe(self):
        for index in range(12):
            job_id = str(index)
            self.submit("slow", job_id=job_id)
            self.request("pause", job_id)
            self.request("resume", job_id)
            self.request("cancel", job_id)
        self.worker.close()
        self.assertTrue(all(job.state == "cancelled" for job in self.worker._jobs.values()))

    def test_filename_names_and_retries_keep_the_assigned_number(self):
        original = self.model("slow")
        first = self.request("submit", "first", filename="camera_mission_example.echo",
                             problem_json=original, priority=1)["job"]
        self.assertEqual(first["name"], "camera_mission_example-00001")
        self.assertEqual(first["number"], 1)
        self.assertEqual(first["filename"], "camera_mission_example.echo")
        self.request("priority", "first", priority=10)
        retry = self.request("submit", "first", filename="camera_mission_example.echo",
                             problem_json=original, priority=1)["job"]
        self.assertEqual(retry["name"], first["name"])
        self.assertEqual(retry["number"], 1)
        self.assertEqual(retry["priority"], 10)
        conflict = self.request("submit", "first", filename="different.echo",
                                problem_json=original, priority=1)
        self.assertEqual(conflict["error"], "conflict")
        second = self.request("submit", "second", filename="camera_mission_example.echo",
                              problem_json=original)["job"]
        self.assertEqual(second["name"], "camera_mission_example-00002")
        self.assertEqual(second["number"], 2)
        self.assertEqual(self.worker.handle({"op": "ping"})["retained_jobs"], 2)

    def test_public_name_and_number_selectors_control_the_same_job(self):
        heartbeat, _ = self.gated("internal")
        self.wait_file(heartbeat)
        job = self.state("internal")

        def command(op, selector, **fields):
            return self.worker.handle({"op": op, "instance": self.worker.instance,
                                       "job": selector, **fields})

        for selector in ("1", "00001", job["name"]):
            reply = command("status", selector)
            self.assertTrue(reply["ok"], reply)
            self.assertEqual(reply["job"]["job_id"], "internal")
        self.assertTrue(command("pause", "1")["ok"])
        self.assert_frozen("internal", heartbeat)
        self.assertTrue(command("priority", "00001", priority=4)["ok"])
        self.assertEqual(self.state("internal")["priority"], 4)
        self.assertTrue(command("resume", job["name"])["ok"])
        self.wait_state("running", "internal")
        self.assertTrue(command("cancel", "1")["ok"])
        self.done("internal")
        acknowledged = self.request("ack", "internal")
        self.assertEqual(acknowledged, {"ok": True, "instance": self.worker.instance,
                                       "acknowledged": "internal"})
        self.assertEqual(command("status", "1")["error"], "unknown_job")
        next_job = self.submit(job_id="next")["job"]
        self.assertEqual(next_job["number"], 2)
        self.assertEqual(command("status", "1")["error"], "unknown_job")

    def test_selector_is_exact_and_separate_from_internal_identity(self):
        self.submit("slow", job_id="2")
        self.submit("slow", job_id="other")
        base = {"op": "status", "instance": self.worker.instance}
        public = self.worker.handle({**base, "job": "2"})
        self.assertEqual(public["job"]["job_id"], "other")
        internal = self.worker.handle({**base, "job_id": "2"})
        self.assertEqual(internal["job"]["number"], 1)
        for fields in ({}, {"job": "1", "job_id": "2"}, {"job": None}, {"job": 1},
                       {"job": ""}, {"job": "bad\nname"}, {"job": "1" * 301}):
            self.assertEqual(self.worker.handle({**base, **fields})["error"], "invalid_request")
        for selector in ("0", "3", "problem", "problem.json", "Problem-00001", "internal"):
            self.assertEqual(self.worker.handle({**base, "job": selector})["error"], "unknown_job")
        stale = self.worker.handle({**base, "instance": "old", "job": "1"})
        self.assertEqual(stale["error"], "worker_restarted")
        self.assertEqual(self.state("2")["held"], False)

    def test_filename_validation_preserves_names_without_paths_or_control_text(self):
        request = {"op": "submit", "instance": self.worker.instance, "job_id": "file",
                   "problem_json": self.model()}
        self.assertEqual(self.worker.handle(request)["error"], "invalid_request")
        for filename in (None, 1, "", ".", "..", "../camera.json", "/camera.json", "dir\\camera.json",
                         "bad\nname.json", "bad\x1bname.json", "\ud800", "x" * 256, "é" * 128):
            with self.subTest(filename=filename):
                reply = self.worker.handle({**request, "filename": filename})
                self.assertEqual(reply["error"], "invalid_request")
        self.assertEqual(self.worker.handle({"op": "ping"})["retained_jobs"], 0)
        filename = "Café mission.v2 $(literal).json"
        reply = self.worker.handle({**request, "filename": filename})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["job"]["name"], "Café mission.v2 $(literal)-00001")
        self.assertEqual(self.done("file")["job"]["state"], "succeeded")
        self.assertTrue(self.worker.handle({"op": "status", "instance": self.worker.instance,
                                            "job": reply["job"]["name"]})["ok"])

    def test_job_number_padding_does_not_wrap(self):
        with self.worker._condition:
            self.worker._sequence = 99998
        first = self.submit(job_id="last_five")["job"]
        second = self.submit(job_id="first_six")["job"]
        self.assertEqual(first["name"], "problem-99999")
        self.assertEqual(second["name"], "problem-100000")
        self.assertEqual(second["number"], 100000)

    def test_uniqueness_is_forwarded_and_valid_report_is_retained(self):
        for status in ("unique", "multiple", "undetermined", "not_checked", "error"):
            args_file = self.folder / (status + "-args")
            reply = self.submit(job_id=status, settings={"uniqueness": True},
                                args_file=str(args_file), uniqueness_status=status)
            self.assertTrue(reply["ok"], reply)
            result = self.done(status)
            self.assertEqual(result["job"]["state"], "succeeded", result)
            self.assertEqual(result["job"]["uniqueness"], status)
            self.assertIn("--uniqueness", json.loads(args_file.read_text()))
            self.assertEqual(json.loads(result["problem_json"])["solution"]["uniqueness"]["status"], status)

    def test_requested_uniqueness_cannot_succeed_without_a_valid_report(self):
        self.submit("missing_uniqueness", job_id="missing", settings={"uniqueness": True})
        for name, status in (("unknown", "yes"), ("nonstring", {"status": "unique"})):
            self.submit(job_id=name, settings={"uniqueness": True}, uniqueness_status=status)
        for name in ("missing", "unknown", "nonstring"):
            result = self.done(name)
            self.assertEqual(result["job"]["state"], "failed", result)
            self.assertNotIn("uniqueness", result["job"])
            if name == "missing":
                self.assertEqual(result["result_kind"], "primary")
                self.assertEqual(json.loads(result["problem_json"])["solution"]["objective"], 26)
            else:
                self.assertNotIn("problem_json", result)
            self.assertIn("uniqueness report", result["job"]["message"])
        for value in (None, 1, 0, "true", [], {}):
            self.assertEqual(self.submit(job_id="invalid", settings={"uniqueness": value})["error"],
                             "invalid_request")

    def test_explicit_false_uniqueness_matches_omitted_setting(self):
        accepted = self.submit("slow", settings={"uniqueness": False})
        self.assertTrue(accepted["ok"], accepted)
        self.assertNotIn("uniqueness", accepted["job"]["settings"])
        repeated = self.submit("slow")
        self.assertEqual(repeated["job"]["number"], accepted["job"]["number"])
        self.assertEqual(self.submit("slow", settings={"uniqueness": True})["error"], "conflict")

    def test_exit_between_poll_and_stop_ack_is_not_a_scheduler_failure(self):
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        self.addCleanup(lambda: process.poll() is None and process.kill())
        # Wait for an exit without reaping it. WSTOPPED then raises ECHILD on
        # Linux although waitid(WEXITED|WNOWAIT) can still observe the exit.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                break
            time.sleep(0.01)
        else:
            self.fail("Child did not exit")
        self.assertFalse(self.worker._stopped(type("Exited", (), {"process": process})()))
        self.assertEqual(process.wait(timeout=5), 0)

    def test_scheduler_signal_failure_is_reported_and_reaps_all_children(self):
        heartbeat, _ = self.gated("low", priority=1)
        self.wait_file(heartbeat)
        pid = self.wait_state("running", "low")["pid"]
        original_killpg = os.killpg

        def fail_stop(pid, sig):
            if sig == signal.SIGSTOP:
                raise PermissionError("test stop failure")
            return original_killpg(pid, sig)

        with mock.patch("remote_worker.os.killpg", side_effect=fail_stop):
            self.submit(job_id="urgent", priority=10)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                reply = self.worker.handle({"op": "ping"})
                if not reply["ok"]:
                    break
                time.sleep(0.01)
            self.assertEqual(reply["error"], "worker_failed")
            self.assertIn("test stop failure", reply["message"])
        self.worker.close()
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)



if __name__ == "__main__":
    unittest.main()
