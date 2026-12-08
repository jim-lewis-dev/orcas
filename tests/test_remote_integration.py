"""Remote solves through the real GitHub Messenger package and a private NATS broker.

Set REQUIRE_NATS_SERVER=1 to make missing integration prerequisites a failure.
NATS_SERVER_BIN may point to a locally unpacked nats-server executable.
"""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid

from remote_transfer import DocumentClient


ROOT = Path(__file__).resolve().parents[1]
REMOTE = ROOT / "remote.py"
CAMERA = ROOT / "problems/camera_mission/problem_statement.echo"
TERMINAL = {"succeeded", "failed", "cancelled"}


class RemoteIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        missing = [name for name in ("agent_messenger", "nats_transport", "nats_file_transfer", "nats")
                   if importlib.util.find_spec(name) is None]
        cls.broker_binary = os.environ.get("NATS_SERVER_BIN") or shutil.which("nats-server")
        if not cls.broker_binary or not os.access(cls.broker_binary, os.X_OK):
            missing.append("nats-server (or NATS_SERVER_BIN)")
        if missing:
            message = "Remote integration prerequisites missing: " + ", ".join(missing)
            if os.environ.get("REQUIRE_NATS_SERVER") == "1":
                raise RuntimeError(message)
            raise unittest.SkipTest(message)
        from agent_messenger import AgentMessenger, AgentMessengerError
        from nats_transport import NatsTransport
        cls.messenger_type = AgentMessenger
        cls.messenger_error = AgentMessengerError
        cls.transport_type = NatsTransport
        cls.class_directory = tempfile.TemporaryDirectory(prefix="orcas-network-fixture-")
        cls.addClassCleanup(cls.class_directory.cleanup)
        fixture = Path(cls.class_directory.name) / "camera.json"
        compiled = subprocess.run([str(ROOT / "bin/echo"), str(CAMERA), "-o", str(fixture)],
                                  capture_output=True, text=True, timeout=15)
        if compiled.returncode:
            raise RuntimeError(compiled.stdout + compiled.stderr)
        cls.camera_text = fixture.read_text()
        solved = subprocess.run(
            [str(ROOT / "bin/orcas"), str(fixture), "--backend", "cp_sat",
             "--threads", "1", "--time-limit", "0", "--uniqueness",
             "--incumbent-file", str(fixture.with_suffix(".candidate.json")),
             "--progress-file", str(fixture.with_suffix(".progress.json")),
             "--stop-file", str(fixture.with_suffix(".stop"))],
            capture_output=True, text=True, timeout=15)
        if solved.returncode:
            raise RuntimeError(solved.stdout + solved.stderr)
        cls.final_text = fixture.read_text()
        cls.candidate_text = fixture.with_suffix(".candidate.json").read_text()
        primary = json.loads(cls.final_text)
        solution = primary["solution"]
        if solution["status"] != "optimal" or solution["objective"] != 26:
            raise RuntimeError("Native camera fixture did not reach optimal utility 26")
        if solution["uniqueness"]["status"] != "multiple":
            raise RuntimeError("Native camera fixture did not find another optimum")
        # Native analysis appends this report to the already validated primary
        # answer. Remove only the report to reproduce that earlier publication.
        del solution["uniqueness"]
        cls.primary_text = json.dumps(primary, indent=2) + "\n"

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="orcas-network-")
        self.addCleanup(self.directory.cleanup)
        self.folder = Path(self.directory.name)
        self.prefix = "agents"
        self.counter = 0
        self.brokers = {}
        self.test_env = dict(os.environ)
        for setting in ("NATS_TOKEN", "NATS_CREDS", "ORCAS_NATS_SERVER", "ORCAS_WORKER"):
            self.test_env.pop(setting, None)
        self.test_env["XDG_CONFIG_HOME"] = str(self.folder / "config")

    @staticmethod
    def stop_process(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    def start_broker(self, max_payload=None):
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        self.counter += 1
        config = self.folder / f"broker-{self.counter}.conf"
        config.write_text(f'host: "127.0.0.1"\nport: {port}\n' +
                          (f"max_payload: {max_payload}\n" if max_payload else ""))
        log = (self.folder / f"broker-{self.counter}.log").open("wb")
        self.addCleanup(log.close)
        process = subprocess.Popen([self.broker_binary, "-c", str(config)], stdout=log, stderr=log)
        self.addCleanup(self.stop_process, process)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if process.poll() is not None:
                self.fail("Private NATS broker exited during startup")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    server = f"nats://127.0.0.1:{port}"
                    self.brokers[server] = (process, config, log)
                    return server
            except OSError:
                time.sleep(0.02)
        self.fail("Private NATS broker did not start")

    def client(self, server):
        transport = self.transport_type(server, connect_timeout=2, operation_timeout=2,
                                        close_timeout=2)
        messenger = self.messenger_type("client-" + uuid.uuid4().hex, transport, prefix=self.prefix)
        client = DocumentClient(messenger, transport)
        self.addCleanup(client.close)
        return client

    def request(self, worker, request, client=None, timeout=3):
        client = client or worker["client"]
        return json.loads(client.request(worker["name"], json.dumps(request), timeout=timeout))

    def start_worker(self, server, executable=None, name=None, max_jobs=None):
        self.counter += 1
        name = name or "worker-" + uuid.uuid4().hex
        log_path = self.folder / f"worker-{self.counter}.log"
        log = log_path.open("wb")
        self.addCleanup(log.close)
        command = [sys.executable, str(REMOTE), "worker", "--server", server,
                   "--name", name]
        if executable is not None:
            command += ["--executable", str(executable)]
        if max_jobs is not None:
            command += ["--max-jobs", str(max_jobs)]
        process = subprocess.Popen(command, cwd=ROOT, stdout=log, stderr=log, env=self.test_env)
        self.addCleanup(self.stop_process, process)
        worker = {"name": name, "server": server, "process": process,
                  "client": self.client(server), "log": log_path}
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if process.poll() is not None:
                self.fail("Worker startup failed:\n" + log_path.read_text(errors="replace"))
            try:
                response = self.request(worker, {"op": "ping"}, timeout=0.3)
                if response.get("ok"):
                    worker["instance"] = response["instance"]
                    return worker
            except self.messenger_error:
                pass
            time.sleep(0.03)
        self.fail("Worker not ready:\n" + log_path.read_text(errors="replace"))

    def job_request(self, worker, operation, job_id, **fields):
        return {"op": operation, "instance": worker["instance"], "job_id": job_id, **fields}

    def jobs(self, worker):
        response = self.request(worker, {"op": "list", "instance": worker["instance"]})
        self.assertTrue(response.get("ok"), response)
        return response["jobs"]

    def assert_removed(self, worker, job_id):
        self.assertNotIn(job_id, [job["job_id"] for job in self.jobs(worker)])
        retained = self.request(worker, self.job_request(worker, "status", job_id))
        self.assertTrue(retained["ok"], retained)
        response = self.request(worker, {"op": "status", "instance": worker["instance"],
                                         "job": retained["job"]["name"]})
        self.assertFalse(response["ok"], response)
        self.assertEqual(response["error"], "unknown_job")

    def submit(self, worker, problem=None, backend="cp_sat", job_id=None, client=None, priority=0,
               filename="camera.json", uniqueness=False, time_limit=0):
        job_id = job_id or uuid.uuid4().hex
        request = self.job_request(worker, "submit", job_id,
                                   problem_json=self.camera_text if problem is None else problem,
                                   settings={"backend": backend, "time_limit": time_limit, "uniqueness": uniqueness},
                                   priority=priority, filename=filename)
        response = self.request(worker, request, client=client)
        self.assertTrue(response.get("ok"), response)
        return job_id, request, response

    def result(self, worker, job_id, client=None):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            response = self.request(worker, self.job_request(worker, "result", job_id), client=client)
            self.assertTrue(response.get("ok"), response)
            if response["job"]["state"] in TERMINAL:
                return response
            time.sleep(0.04)
        self.fail("Remote solve did not finish:\n" + worker["log"].read_text(errors="replace"))

    def cli(self, worker, operation, *arguments, timeout=25):
        return subprocess.run([sys.executable, str(REMOTE), operation, *map(str, arguments),
                               "--server", worker["server"], "--worker", worker["name"],
                               "--request-timeout", "2"],
                              cwd=self.folder, capture_output=True, text=True, timeout=timeout,
                              env=self.test_env)

    def slow_executable(self, delay=1.0):
        path = self.folder / "slow-orcas"
        marker = self.folder / "child-pids.txt"
        path.write_text(f"#!{sys.executable}\n"
                        "import os, sys, time\n"
                        f"with open({str(marker)!r}, 'a') as stream:\n"
                        "    stream.write(str(os.getpid()) + '\\n')\n"
                        "    stream.flush()\n"
                        f"time.sleep({delay!r})\n"
                        f"os.execv({str(ROOT / 'bin/orcas')!r}, [{str(ROOT / 'bin/orcas')!r}, *sys.argv[1:]])\n")
        path.chmod(0o755)
        return path, marker

    def staged_executable(self):
        """Publish real checked answers at controlled points in one owned process."""
        self.counter += 1
        folder = self.folder / f"stages-{self.counter}"
        folder.mkdir()
        (folder / "primary.json").write_text(self.primary_text)
        (folder / "final.json").write_text(self.final_text)
        executable = folder / "staged-orcas"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import os, sys, time\nfrom pathlib import Path\n"
            f"folder = Path({str(folder)!r})\n"
            "model = Path(sys.argv[1])\n"
            "(folder / 'pid').write_text(str(os.getpid()))\n"
            "for gate, document in [('publish-primary', 'primary.json'), ('finish', 'final.json')]:\n"
            "    while not (folder / gate).exists(): time.sleep(0.01)\n"
            "    temporary = model.with_suffix('.replacement')\n"
            "    temporary.write_bytes((folder / document).read_bytes())\n"
            "    os.replace(temporary, model)\n")
        executable.chmod(0o755)
        return executable, folder

    def incumbent_executable(self):
        """Hold a real validated candidate while its independent exporter runs."""
        self.counter += 1
        folder = self.folder / f"incumbent-{self.counter}"
        folder.mkdir()
        (folder / "candidate.json").write_text(self.candidate_text)
        (folder / "final.json").write_text(self.primary_text)
        executable = folder / "incumbent-orcas"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys, time\nfrom pathlib import Path\n"
            f"folder = Path({str(folder)!r})\n"
            "if sys.argv[1] == '--export-incumbent':\n"
            "    (folder / 'exporting').touch()\n"
            "    while not (folder / 'export-release').exists(): time.sleep(0.01)\n"
            f"    os.execv({str(ROOT / 'bin/orcas')!r}, [{str(ROOT / 'bin/orcas')!r}, *sys.argv[1:]])\n"
            "def option(name): return Path(sys.argv[sys.argv.index(name) + 1])\n"
            "option('--incumbent-file').write_bytes((folder / 'candidate.json').read_bytes())\n"
            "option('--progress-file').write_text(json.dumps({'objective': 26, 'best_bound': 26, "
            "'last_improvement_monotonic': time.monotonic()}))\n"
            "(folder / 'pid').write_text(str(os.getpid()))\n"
            "while not (folder / 'finish').exists() and not option('--stop-file').exists(): time.sleep(0.01)\n"
            "model = Path(sys.argv[1])\n"
            "temporary = model.with_suffix('.replacement')\n"
            "temporary.write_bytes((folder / 'final.json').read_bytes())\n"
            "os.replace(temporary, model)\n")
        executable.chmod(0o755)
        return executable, folder

    def wait_file(self, path):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if path.exists():
                return
            time.sleep(0.02)
        self.fail(f"Expected test fixture file: {path}")

    def start_cli(self, worker, operation, *arguments):
        self.counter += 1
        log_path = self.folder / f"client-{self.counter}.log"
        log = log_path.open("wb")
        self.addCleanup(log.close)
        process = subprocess.Popen(
            [sys.executable, str(REMOTE), operation, *map(str, arguments),
             "--server", worker["server"], "--worker", worker["name"],
             "--request-timeout", "2"],
            cwd=self.folder, stdout=log, stderr=log, env=self.test_env)
        self.addCleanup(self.stop_process, process)
        return process, log_path

    def wait_log(self, process, path, text, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            log = path.read_text(errors="replace")
            if text in log:
                return log
            if process.poll() is not None:
                self.fail(f"Client exited before {text!r}:\n{log}")
            time.sleep(0.02)
        self.fail(f"Client did not print {text!r}:\n{log}")

    def wait_phase(self, worker, job_id, phase, primary_available):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            reply = self.request(worker, self.job_request(worker, "status", job_id))
            self.assertTrue(reply.get("ok"), reply)
            job = reply["job"]
            if job["phase"] == phase and job["primary_available"] is primary_available:
                return job
            time.sleep(0.02)
        self.fail(f"Job did not reach phase {phase} with primary={primary_available}: {reply}")

    def wait_for_pid(self, marker, count=1):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if marker.exists():
                lines = marker.read_text().splitlines()
                if len(lines) >= count:
                    return int(lines[count - 1])
            time.sleep(0.02)
        self.fail("Controlled solver subprocess did not start")

    @staticmethod
    def process_path(pid):
        # /proc may expose host PIDs while the worker and test use a PID namespace.
        namespace = Path("/proc/self/ns/pid").stat().st_ino
        for path in Path("/proc").glob("[0-9]*"):
            try:
                if (path / "ns/pid").stat().st_ino != namespace:
                    continue
                status = (path / "status").read_text()
                ids = next(line.split()[1:] for line in status.splitlines()
                           if line.startswith("NSpid:"))
                if int(ids[-1]) == pid:
                    return path
            except (OSError, StopIteration, ValueError):
                continue
        return None

    def wait_state(self, worker, job_id, state, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            reply = self.request(worker, self.job_request(worker, "status", job_id))
            self.assertTrue(reply.get("ok"), reply)
            if reply["job"]["state"] == state:
                return reply["job"]
            time.sleep(0.02)
        self.fail(f"Job did not reach {state}: {reply}")

    def assert_process_stopped(self, pid):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            path = self.process_path(pid)
            if path is None:
                return
            try:
                state = (path / "stat").read_text().rsplit(")", 1)[1].split()[0]
                if state == "Z":
                    return  # An abruptly orphaned child can await the host's reaper.
            except FileNotFoundError:
                return
            time.sleep(0.02)
        self.fail(f"Solver subprocess {pid} remained alive")

    def test_budget_expiry_all_backends_delivers_native_checked_hint(self):
        # The real child enters native ORCAS with an expired worker budget. This
        # deterministically checks native stop handling for all five backends without requiring
        # a machine-specific model that happens to remain searching for a second.
        executable = self.folder / "wait-for-budget-orcas"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import os, sys, time\nfrom pathlib import Path\n"
            "assert sys.argv[sys.argv.index('--time-limit') + 1] == '0'\n"
            "stop = Path(sys.argv[sys.argv.index('--stop-file') + 1])\n"
            "while not stop.exists(): time.sleep(0.005)\n"
            f"os.execv({str(ROOT / 'bin/orcas')!r}, [{str(ROOT / 'bin/orcas')!r}, *sys.argv[1:]])\n")
        executable.chmod(0o755)
        worker = self.start_worker(self.start_broker(), executable)
        source = self.folder / "seeded-camera.json"
        source.write_text(self.primary_text)
        for backend in ("cp_sat", "cbc", "highs", "glpk", "scip"):
            with self.subTest(backend=backend):
                output = self.folder / (backend + ".json")
                result = self.cli(worker, "run", source, "--backend", backend,
                                  "--time-limit", "1", "--uniqueness", "-o", output)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Time limit reached", result.stdout)
                self.assertNotIn("\x1b[", result.stdout)
                saved = json.loads(output.read_text())["solution"]
                self.assertEqual(saved["status"], "feasible")
                self.assertEqual(saved["objective"], 26)
                self.assertEqual(saved["backend"], backend)
                self.assertEqual(saved["uniqueness"]["status"], "not_checked")
                self.assertIsNone(saved["settings"]["time_limit_seconds"])
                self.assertEqual(self.jobs(worker), [])

    def test_camera_all_backends_and_embedded_candidate_under_changed_requirements(self):
        worker = self.start_worker(self.start_broker())
        saved = None
        for backend in ("cp_sat", "cbc", "highs", "glpk", "scip"):
            with self.subTest(backend=backend):
                job_id, _, _ = self.submit(worker, backend=backend)
                response = self.result(worker, job_id)
                self.assertEqual(response["job"]["state"], "succeeded", response)
                saved = json.loads(response["problem_json"])
                self.assertEqual(saved["solution"]["status"], "optimal")
                self.assertEqual(saved["solution"]["objective"], 26)
                self.assertEqual(saved["solution"]["backend"], backend)
                self.assertIsNone(saved["solution"]["settings"]["threads"])
        saved["solution"]["objective"] = 999999
        job_id, _, _ = self.submit(worker, json.dumps(saved))
        reused = self.result(worker, job_id)
        self.assertEqual(json.loads(reused["problem_json"])["solution"]["objective"], 26)
        saved["initial_resource_levels"]["1"] = 19
        job_id, _, _ = self.submit(worker, json.dumps(saved))
        changed = self.result(worker, job_id)
        self.assertEqual(json.loads(changed["problem_json"])["solution"]["objective"], 13)

    def test_cli_thread_selection_reaches_native_cp_sat(self):
        worker = self.start_worker(self.start_broker())
        source = self.folder / "camera.json"
        source.write_text(self.camera_text)
        for count in (None, 0, 2):
            with self.subTest(threads=count):
                output = self.folder / f"answer-{count}.json"
                arguments = [] if count is None else ["--threads", count]
                result = self.cli(worker, "run", source, *arguments, "-o", output)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                saved = json.loads(output.read_text())["solution"]
                self.assertEqual((saved["status"], saved["objective"]), ("optimal", 26))
                self.assertEqual(saved["settings"]["threads"], count or None)

    def test_echo_cli_saves_result_and_failed_input_preserves_existing_output(self):
        worker = self.start_worker(self.start_broker())
        source = self.folder / "mission.echo"
        source.write_bytes(CAMERA.read_bytes())
        original = source.read_bytes()
        output = self.folder / "answer.json"
        solved = self.cli(worker, "run", source, "-o", output)
        self.assertEqual(solved.returncode, 0, solved.stdout + solved.stderr)
        self.assertIn("mission-00001", solved.stdout)
        self.assertNotIn(worker["instance"], solved.stdout)
        self.assertEqual(source.read_bytes(), original)
        saved = json.loads(output.read_text())
        self.assertEqual(saved["solution"]["objective"], 26)
        self.assertEqual(saved["solution"]["status"], "optimal")
        self.assertEqual(self.jobs(worker), [])
        saved["simulation_duration"] = 0
        invalid = self.folder / "invalid-with-old-result.json"
        invalid.write_text(json.dumps(saved))
        previous_output = output.read_bytes()
        failed = self.cli(worker, "run", invalid, "-o", output)
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertEqual(output.read_bytes(), previous_output)
        self.assertEqual(json.loads(invalid.read_text()), saved)
        self.assertEqual(self.jobs(worker), [])
        # Invalid numeric tokens and duplicate keys must reach C++ unchanged.
        raw_problem = ('{"simulation_duration":2,"resource_dictionary":{"resources":[]},'
                       '"event_dictionary":{"events":[{"id":1,"name":"Pulse",'
                       '"duration":0,"utility":1e-900}]},"initial_resource_levels":{}}')
        duplicate = raw_problem.replace('"utility":1e-900', '"utility":1').replace(
            '"simulation_duration":2', '"simulation_duration":2,"simulation_duration":3')
        for raw in (raw_problem, duplicate):
            with self.subTest(raw=raw):
                job_id, _, _ = self.submit(worker, raw)
                response = self.result(worker, job_id)
                self.assertEqual(response["job"]["state"], "failed", response)
                self.assertNotIn("problem_json", response)

    def test_filename_names_numbered_controls_and_real_uniqueness(self):
        worker = self.start_worker(self.start_broker())
        source = self.folder / "Camera mission.echo"
        source.write_bytes(CAMERA.read_bytes())
        output = self.folder / "answer.json"
        for number, backend in enumerate(("cp_sat", "cbc", "highs", "glpk", "scip"), 1):
            with self.subTest(backend=backend):
                result = self.cli(worker, "run", source, "--backend", backend,
                                  "--uniqueness", "-o", output)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                name = f"Camera mission-{number:05d}"
                self.assertIn(name, result.stdout)
                self.assertIn("optimal: utility 26", result.stdout)
                self.assertIn("Uniqueness: multiple", result.stdout)
                self.assertNotIn(worker["instance"], result.stdout)
                saved = json.loads(output.read_text())["solution"]
                self.assertEqual(saved["backend"], backend)
                self.assertEqual(saved["uniqueness"]["status"], "multiple")
                self.assertNotEqual(saved["event_timeline"],
                                    saved["uniqueness"]["alternative_event_timeline"])
                self.assertIsNone(saved["settings"]["time_limit_seconds"])
                self.assertEqual(self.jobs(worker), [])
                status = self.cli(worker, "status", f"{number:05d}")
                self.assertEqual(status.returncode, 1, status.stdout + status.stderr)
                self.assertIn("unknown_job", status.stderr)

        listed = self.cli(worker, "list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertNotIn("Camera mission-", listed.stdout)

        # One positive event can start only at zero, so its optimum is unique.
        source = self.folder / "Single event.json"
        source.write_text(json.dumps({
            "simulation_duration": 1,
            "resource_dictionary": {"resources": []},
            "event_dictionary": {"events": [{"id": 1, "name": "Only event",
                "duration": 1, "utility": 10}]},
            "initial_resource_levels": {},
            "event_maximum_occurrences": {"1": 1},
        }))
        unique = self.cli(worker, "run", source, "--uniqueness", "-o", output)
        self.assertEqual(unique.returncode, 0, unique.stdout + unique.stderr)
        self.assertIn("Single event-00006", unique.stdout)
        self.assertIn("Uniqueness: unique", unique.stdout)
        self.assertEqual(json.loads(output.read_text())["solution"]["uniqueness"]["status"], "unique")
        self.assertEqual(self.jobs(worker), [])

    def test_run_saves_primary_and_reattaches_through_uniqueness_then_cleans_up(self):
        executable, stages = self.staged_executable()
        worker = self.start_worker(self.start_broker(), executable=executable, max_jobs=1)
        # A supplied answer is only a hint until this attempt publishes its own.
        source = self.folder / "input.json"
        source.write_text(self.final_text)
        output = self.folder / "answer.json"
        output.write_text("previous answer\n")
        solving_client, solve_log = self.start_cli(
            worker, "run", source, "--uniqueness", "-o", output)
        pid = self.wait_for_pid(stages / "pid")
        self.wait_log(solving_client, solve_log, "Phase: Solving")
        jobs = self.jobs(worker)
        self.assertEqual(len(jobs), 1)
        job_id, name = jobs[0]["job_id"], jobs[0]["name"]
        solving = self.wait_phase(worker, job_id, "solving", False)
        self.assertEqual(solving["pid"], pid)
        reply = self.request(worker, self.job_request(worker, "result", job_id))
        self.assertNotIn("problem_json", reply)
        self.assertNotIn("result_kind", reply)
        self.assertEqual(output.read_text(), "previous answer\n")
        status = self.cli(worker, "status", "1")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertIn("State: running", status.stdout)

        (stages / "publish-primary").touch()
        primary_job = self.wait_phase(worker, job_id, "uniqueness", True)
        self.assertEqual(primary_job["pid"], pid)
        self.assertEqual(primary_job["objective"], 26)
        self.wait_log(solving_client, solve_log, "Uniqueness: pending")
        self.wait_log(solving_client, solve_log, "Saved: " + str(output))
        self.assertIsNone(solving_client.poll())
        self.assertEqual(output.read_text(), self.primary_text)
        self.assertNotIn("uniqueness", json.loads(output.read_text())["solution"])
        self.assertEqual([job["job_id"] for job in self.jobs(worker)], [job_id])
        pending = self.request(worker, self.job_request(worker, "result", job_id))
        self.assertEqual(pending["problem_json"], self.primary_text)
        self.assertEqual(pending["result_kind"], "primary")
        early_ack = self.request(worker, self.job_request(worker, "ack", job_id))
        self.assertFalse(early_ack["ok"], early_ack)

        paused = self.cli(worker, "pause", "1")
        self.assertEqual(paused.returncode, 0, paused.stdout + paused.stderr)
        held = self.wait_state(worker, job_id, "paused")
        self.assertEqual(held["phase"], "uniqueness")
        self.assertTrue(held["primary_available"])
        self.assertEqual(held["pid"], pid)
        self.wait_log(solving_client, solve_log, "State: paused (held)")
        solving_client.send_signal(signal.SIGINT)
        self.assertEqual(solving_client.wait(timeout=5), 130, solve_log.read_text())
        self.assertIn("was not cancelled", solve_log.read_text())
        self.assertEqual(self.wait_state(worker, job_id, "paused")["pid"], pid)

        # Reconnection follows the same attached flow, including the pending report.
        waiting, answer_log = self.start_cli(worker, "result", name, "-o", output)
        self.wait_log(waiting, answer_log, "State: paused (held)")
        self.wait_log(waiting, answer_log, "Uniqueness: pending")
        self.assertIsNone(waiting.poll())
        self.assertEqual(output.read_text(), self.primary_text)
        resumed = self.cli(worker, "resume", "1")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(self.wait_state(worker, job_id, "running")["pid"], pid)
        self.wait_log(waiting, answer_log, "State: running")
        (stages / "finish").touch()
        self.assertEqual(waiting.wait(timeout=5), 0, answer_log.read_text())
        answer_stdout = answer_log.read_text()
        self.assertEqual(answer_stdout.count("Job: " + name), 1)
        self.assertIn("State: succeeded", answer_stdout)
        self.assertIn("Uniqueness: multiple", answer_stdout)
        self.assertNotIn("Accepted by", answer_stdout)
        self.assertEqual(output.read_text(), self.final_text)
        self.assert_removed(worker, job_id)

        # A lost acknowledgement reply can be retried idempotently.
        for _ in range(2):
            acknowledged = self.request(worker, self.job_request(worker, "ack", job_id))
            self.assertTrue(acknowledged["ok"], acknowledged)
            self.assertEqual(acknowledged["acknowledged"], job_id)
        next_id, _, next_job = self.submit(worker, uniqueness=True)
        self.assertEqual(next_job["job"]["number"], 2)
        self.assertNotEqual(next_id, job_id)
        self.assertEqual(self.result(worker, next_id)["job"]["state"], "succeeded")

    def test_cancelled_uniqueness_saves_answer_reports_failure_and_cleans_up(self):
        executable, stages = self.staged_executable()
        worker = self.start_worker(self.start_broker(), executable=executable)
        source = self.folder / "input.json"
        source.write_text(self.camera_text)
        output = self.folder / "retained.json"
        output.write_text("previous answer\n")
        solving_client, solve_log = self.start_cli(
            worker, "run", source, "--uniqueness", "-o", output)
        pid = self.wait_for_pid(stages / "pid")
        jobs = self.jobs(worker)
        self.assertEqual(len(jobs), 1)
        job_id = jobs[0]["job_id"]
        (stages / "publish-primary").touch()
        self.wait_phase(worker, job_id, "uniqueness", True)
        self.wait_log(solving_client, solve_log, "Saved: " + str(output))
        cancelled = self.cli(worker, "cancel", "1")
        self.assertEqual(cancelled.returncode, 0, cancelled.stdout + cancelled.stderr)
        self.assertEqual(solving_client.wait(timeout=5), 1, solve_log.read_text())
        self.assertIn("State: cancelled", solve_log.read_text())
        self.assertIn("Uniqueness: unfinished", solve_log.read_text())
        self.assertNotIn("State: succeeded", solve_log.read_text())
        self.assertEqual(output.read_text(), self.primary_text)
        self.assert_process_stopped(pid)
        self.assert_removed(worker, job_id)

    def test_final_save_failure_preserves_user_edit_and_retains_answer_for_reattach(self):
        executable, stages = self.staged_executable()
        worker = self.start_worker(self.start_broker(), executable=executable)
        source = self.folder / "input.json"
        source.write_text(self.camera_text)
        output = self.folder / "answer.json"
        client, log = self.start_cli(worker, "run", source, "--uniqueness", "-o", output)
        self.wait_for_pid(stages / "pid")
        job_id = self.jobs(worker)[0]["job_id"]
        (stages / "publish-primary").touch()
        self.wait_log(client, log, "Saved: " + str(output))
        self.assertEqual(output.read_text(), self.primary_text)
        output.write_text("user edited this file\n")
        (stages / "finish").touch()
        self.assertEqual(client.wait(timeout=5), 1, log.read_text())
        self.assertIn("Output changed", log.read_text())
        self.assertEqual(output.read_text(), "user edited this file\n")
        retained = self.result(worker, job_id)
        self.assertEqual(retained["job"]["state"], "succeeded")
        self.assertEqual(retained["problem_json"], self.final_text)
        recovered_output = self.folder / "recovered.json"
        reattached = self.cli(worker, "result", "1", "-o", recovered_output)
        self.assertEqual(reattached.returncode, 0, reattached.stdout + reattached.stderr)
        self.assertEqual(recovered_output.read_text(), self.final_text)
        self.assertEqual(output.read_text(), "user edited this file\n")
        self.assert_removed(worker, job_id)

    def test_cancelled_job_without_answer_is_retained_until_outcome_retrieved(self):
        executable, marker = self.slow_executable(delay=30)
        worker = self.start_worker(self.start_broker(), executable=executable, max_jobs=1)
        job_id, _, _ = self.submit(worker)
        pid = self.wait_for_pid(marker)
        cancelled = self.cli(worker, "cancel", "1")
        self.assertEqual(cancelled.returncode, 0, cancelled.stdout + cancelled.stderr)
        self.assertEqual(self.result(worker, job_id)["job"]["state"], "cancelled")
        output = self.folder / "previous.json"
        output.write_text("previous answer\n")
        reported = self.cli(worker, "result", "1", "-o", output)
        self.assertEqual(reported.returncode, 1, reported.stdout + reported.stderr)
        self.assertIn("State: cancelled", reported.stdout)
        self.assertEqual(output.read_text(), "previous answer\n")
        self.assert_process_stopped(pid)
        self.assert_removed(worker, job_id)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux process signals")
    def test_reattached_wait_pins_worker_and_job_identity_across_restart(self):
        executable, stages = self.staged_executable()
        server = self.start_broker()
        worker = self.start_worker(server, executable=executable)
        job_id, _, _ = self.submit(worker, uniqueness=True)
        pid = self.wait_for_pid(stages / "pid")
        output = self.folder / "keep.json"
        output.write_text("previous answer\n")
        waiting, log = self.start_cli(worker, "result", "00001", "-o", output)
        self.wait_log(waiting, log, "Phase: Solving")
        # Freeze only the test-owned waiting client after selector resolution;
        # the new worker can then reuse number 1 before its next result poll.
        waiting.send_signal(signal.SIGSTOP)
        try:
            self.stop_process(worker["process"])
            self.assert_process_stopped(pid)
            replacement_executable, replacement_stages = self.staged_executable()
            replacement = self.start_worker(server, executable=replacement_executable,
                                            name=worker["name"])
            new_id, _, accepted = self.submit(replacement, filename="replacement.json")
            self.wait_for_pid(replacement_stages / "pid")
            self.assertEqual(accepted["job"]["number"], 1)
            self.assertNotEqual(new_id, job_id)
            self.assertNotEqual(replacement["instance"], worker["instance"])
        finally:
            if waiting.poll() is None:
                waiting.send_signal(signal.SIGCONT)
        self.assertEqual(waiting.wait(timeout=5), 1, log.read_text())
        stdout = log.read_text()
        self.assertIn("worker restarted", stdout)
        self.assertNotIn("replacement-00001", stdout)
        self.assertEqual(output.read_text(), "previous answer\n")
        jobs = self.request(replacement, {"op": "list", "instance": replacement["instance"]})["jobs"]
        self.assertEqual([job["job_id"] for job in jobs], [new_id])
        self.assertEqual(jobs[0]["state"], "running")

    def test_queue_duplicate_conflict_and_client_disconnect_preserve_solves(self):
        executable, marker = self.slow_executable(delay=1.2)
        worker = self.start_worker(self.start_broker(), executable=executable)
        first_client = worker["client"]
        job_id, request, accepted = self.submit(worker)
        self.assertIn(accepted["job"]["state"], {"queued", "running"})
        self.wait_for_pid(marker)
        repeated = self.request(worker, request)
        self.assertTrue(repeated["ok"], repeated)
        self.assertEqual(repeated["job"]["job_id"], job_id)
        conflict = self.request(worker, {**request, "problem_json": request["problem_json"] + "\n"})
        self.assertFalse(conflict["ok"], conflict)
        self.assertEqual(conflict["error"], "conflict")
        second_id = uuid.uuid4().hex
        queued = self.request(worker, {**request, "job_id": second_id})
        self.assertTrue(queued["ok"], queued)
        self.assertEqual(queued["job"]["state"], "queued")
        self.assertIsNone(queued["job"]["pid"])
        status = self.request(worker, self.job_request(worker, "status", job_id))
        self.assertEqual(status["job"]["state"], "running")
        first_client.close()
        replacement = self.client(worker["server"])
        result = self.result(worker, job_id, client=replacement)
        self.assertEqual(result["job"]["state"], "succeeded", result)
        self.assertEqual(json.loads(result["problem_json"])["solution"]["objective"], 26)
        second_result = self.result(worker, second_id, client=replacement)
        self.assertEqual(second_result["job"]["state"], "succeeded", second_result)
        self.assertEqual(len(marker.read_text().splitlines()), 2)
        retrieved = self.cli(worker, "result", result["job"]["name"],
                             "-o", self.folder / "reconnected.json")
        self.assertEqual(retrieved.returncode, 0, retrieved.stdout + retrieved.stderr)

    def test_priority_preemption_manual_hold_and_resume_through_messenger(self):
        executable = self.folder / "gated-orcas"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import os, sys, time\nfrom pathlib import Path\n"
            f"folder = Path({str(self.folder)!r})\n"
            "kind = 'first' if Path(sys.argv[1]).read_text().endswith('\\n' * 64) else 'urgent'\n"
            "(folder / (kind + '.pid')).write_text(str(os.getpid()))\n"
            "while not (folder / (kind + '.release')).exists(): time.sleep(0.01)\n"
            f"os.execv({str(ROOT / 'bin/orcas')!r}, [{str(ROOT / 'bin/orcas')!r}, *sys.argv[1:]])\n")
        executable.chmod(0o755)
        worker = self.start_worker(self.start_broker(), executable=executable)
        first, submitted, first_accepted = self.submit(worker, self.camera_text + "\n" * 64, priority=1)
        pid = self.wait_for_pid(self.folder / "first.pid")
        first_name = first_accepted["job"]["name"]
        queued, _, accepted = self.submit(worker)
        self.assertEqual(accepted["job"]["state"], "queued")
        cancelled = self.cli(worker, "cancel", accepted["job"]["number"])
        self.assertEqual(cancelled.returncode, 0, cancelled.stderr)
        self.assertEqual(self.result(worker, queued)["job"]["state"], "cancelled")
        self.assertFalse((self.folder / "urgent.pid").exists())

        urgent, _, urgent_accepted = self.submit(worker, priority=10)
        self.wait_for_pid(self.folder / "urgent.pid")
        paused = self.wait_state(worker, first, "paused")
        self.assertEqual(paused["pid"], pid)
        self.assertFalse(paused["held"])
        process = self.process_path(pid)
        self.assertIsNotNone(process)
        self.assertEqual((process / "stat").read_text().rsplit(")", 1)[1].split()[0], "T")
        listed = self.cli(worker, "list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        for job in (first_accepted["job"], accepted["job"], urgent_accepted["job"]):
            self.assertIn(job["name"], listed.stdout)
            self.assertNotIn(job["job_id"], listed.stdout)
        self.assertNotIn(worker["instance"], listed.stdout)
        self.assertLess(listed.stdout.index(urgent_accepted["job"]["name"]),
                        listed.stdout.index(first_name))
        held = self.cli(worker, "pause", first_name)
        self.assertEqual(held.returncode, 0, held.stderr)
        self.assertTrue(self.request(worker, self.job_request(worker, "status", first))["job"]["held"])
        priority = self.cli(worker, "priority", "00001", "20")
        self.assertEqual(priority.returncode, 0, priority.stderr)
        self.assertEqual(self.request(worker, self.job_request(worker, "status", first))["job"]["priority"], 20)
        # A retry still refers to the original submission after its priority changes.
        repeated = self.request(worker, submitted)
        self.assertTrue(repeated["ok"], repeated)
        self.assertEqual(repeated["job"]["priority"], 20)
        self.assertEqual(repeated["job"]["pid"], pid)

        (self.folder / "urgent.release").touch()
        answer = self.result(worker, urgent)
        self.assertEqual(answer["job"]["state"], "succeeded", answer)
        self.assertEqual(json.loads(answer["problem_json"])["solution"]["objective"], 26)
        held_job = self.wait_state(worker, first, "paused")
        self.assertTrue(held_job["held"])
        self.assertIsNone(self.request(worker, {"op": "ping"})["active_job"])
        time.sleep(0.12)
        later = self.wait_state(worker, first, "paused")
        self.assertEqual(later["active_seconds"], held_job["active_seconds"])
        output = self.folder / "keep.json"
        output.write_text("previous answer\n")
        waiting, log = self.start_cli(worker, "result", first_name, "-o", output)
        self.wait_log(waiting, log, "State: paused (held)")
        self.assertIsNone(waiting.poll())
        self.assertEqual(output.read_text(), "previous answer\n")
        waiting.send_signal(signal.SIGINT)
        self.assertEqual(waiting.wait(timeout=5), 130, log.read_text())
        self.assertIn("was not cancelled", log.read_text())
        self.assertEqual(output.read_text(), "previous answer\n")
        self.assertEqual(self.wait_state(worker, first, "paused")["pid"], pid)
        resumed = self.cli(worker, "resume", "1")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        running = self.wait_state(worker, first, "running")
        self.assertEqual(running["pid"], pid)
        self.assertFalse(running["held"])
        (self.folder / "first.release").touch()
        answer = self.result(worker, first)
        self.assertEqual(answer["job"]["state"], "succeeded", answer)
        self.assertEqual(json.loads(answer["problem_json"])["solution"]["objective"], 26)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux process ownership")
    def test_cancel_shutdown_and_abrupt_worker_exit_stop_owned_children(self):
        executable, marker = self.slow_executable(delay=30)
        server = self.start_broker()
        worker = self.start_worker(server, executable=executable)
        job_id, _, _ = self.submit(worker)
        pid = self.wait_for_pid(marker)
        cancelled = self.request(worker, self.job_request(worker, "cancel", job_id))
        self.assertTrue(cancelled["ok"], cancelled)
        result = self.result(worker, job_id)
        self.assertEqual(result["job"]["state"], "cancelled", result)
        self.assertNotIn("problem_json", result)
        self.assert_process_stopped(pid)
        second, _, _ = self.submit(worker)
        second_pid = self.wait_for_pid(marker, 2)
        self.assertTrue(self.request(worker, self.job_request(worker, "pause", second))["ok"])
        self.wait_state(worker, second, "paused")
        self.submit(worker, priority=1)
        third_pid = self.wait_for_pid(marker, 3)
        self.stop_process(worker["process"])
        self.assertEqual(worker["process"].returncode, 0,
                         worker["log"].read_text(errors="replace"))
        self.assert_process_stopped(second_pid)
        self.assert_process_stopped(third_pid)
        restarted = self.start_worker(server, executable=executable, name=worker["name"])
        self.assertNotEqual(restarted["instance"], worker["instance"])
        stale = self.request(restarted, self.job_request(worker, "status", job_id))
        self.assertFalse(stale["ok"], stale)
        self.assertEqual(stale["error"], "worker_restarted")
        fourth, _, _ = self.submit(restarted)
        fourth_pid = self.wait_for_pid(marker, 4)
        self.assertTrue(self.request(restarted, self.job_request(restarted, "pause", fourth))["ok"])
        self.wait_state(restarted, fourth, "paused")
        self.submit(restarted, priority=1)
        fifth_pid = self.wait_for_pid(marker, 5)
        restarted["process"].kill()
        restarted["process"].wait(timeout=5)
        self.assert_process_stopped(fourth_pid)
        self.assert_process_stopped(fifth_pid)

    def test_interrupting_waiting_client_leaves_result_retrievable(self):
        executable, marker = self.slow_executable(delay=1.2)
        worker = self.start_worker(self.start_broker(), executable=executable)
        source = self.folder / "input.json"
        source.write_text(self.camera_text)
        output = self.folder / "not-yet-saved.json"
        client = subprocess.Popen(
            [sys.executable, str(REMOTE), "run", str(source), "-o", str(output),
             "--server", worker["server"], "--worker", worker["name"]],
            cwd=self.folder, env=self.test_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True)
        self.addCleanup(self.stop_process, client)
        self.wait_for_pid(marker)
        client.send_signal(signal.SIGINT)
        stdout, stderr = client.communicate(timeout=5)
        self.assertEqual(client.returncode, 130, stdout + stderr)
        jobs = self.request(worker, {"op": "list", "instance": worker["instance"]})["jobs"]
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        job_id = job["job_id"]
        self.assertEqual(job["name"], "input-00001")
        self.assertIn(job["name"], stdout + stderr)
        self.assertNotIn(worker["instance"], stdout + stderr)
        self.assertNotIn(job_id, stdout + stderr)
        self.assertFalse(output.exists())
        result = self.result(worker, job_id)
        self.assertEqual(result["job"]["state"], "succeeded", result)
        self.assertEqual(json.loads(result["problem_json"])["solution"]["objective"], 26)
        reattached = self.cli(worker, "result", "1", "-o", output)
        self.assertEqual(reattached.returncode, 0, reattached.stdout + reattached.stderr)
        self.assertEqual(json.loads(output.read_text())["solution"]["objective"], 26)
        self.assert_removed(worker, job_id)

    def test_saved_defaults_and_automatic_output_use_client_directory(self):
        worker = self.start_worker(self.start_broker())
        configured = subprocess.run(
            [sys.executable, str(REMOTE), "config", "--server", worker["server"],
             "--worker", worker["name"]], cwd=self.folder, env=self.test_env,
            capture_output=True, text=True, timeout=10)
        self.assertEqual(configured.returncode, 0, configured.stdout + configured.stderr)
        original = self.folder / "inputs" / "camera.echo"
        original.parent.mkdir()
        original.write_bytes(CAMERA.read_bytes())
        occupied = self.folder / "camera-00001.result.json"
        occupied.write_text("previous answer\n")
        completed = subprocess.run(
            [sys.executable, str(REMOTE), "run", str(original)],
            cwd=self.folder, env=self.test_env, capture_output=True, text=True, timeout=25)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(occupied.read_text(), "previous answer\n")
        outputs = [path for path in self.folder.glob("*.result.json") if path != occupied]
        self.assertEqual(len(outputs), 1, completed.stdout)
        self.assertIn(str(outputs[0]), completed.stdout)
        self.assertEqual(json.loads(outputs[0].read_text())["solution"]["objective"], 26)
        self.assertEqual(list(original.parent.glob("*.result.json")), [])
        self.assertEqual(self.jobs(worker), [])

    def test_discovery_and_two_independent_worker_queues(self):
        server = self.start_broker()
        executable, marker = self.slow_executable(delay=30)
        first = self.start_worker(server, executable=executable, name="orcas-first")
        second = self.start_worker(server, executable=executable, name="orcas-second")
        first_id, _, _ = self.submit(first, filename="first.json")
        second_id, _, _ = self.submit(second, filename="second.json")
        first_job = self.wait_state(first, first_id, "running")
        second_job = self.wait_state(second, second_id, "running")
        self.assertNotEqual(first_job["pid"], second_job["pid"])
        discovered = subprocess.run(
            [sys.executable, str(REMOTE), "workers", "--server", server],
            cwd=self.folder, env=self.test_env, capture_output=True, text=True, timeout=15)
        self.assertEqual(discovered.returncode, 0, discovered.stdout + discovered.stderr)
        self.assertIn(first["name"], discovered.stdout)
        self.assertIn(second["name"], discovered.stdout)
        selected = self.cli(first, "list")
        self.assertEqual(selected.returncode, 0, selected.stdout + selected.stderr)
        self.assertIn("first-00001", selected.stdout)
        self.assertNotIn("second-00001", selected.stdout)
        all_jobs = self.cli(first, "list", "--all")
        self.assertEqual(all_jobs.returncode, 0, all_jobs.stdout + all_jobs.stderr)
        for name in (first["name"], second["name"], "first-00001", "second-00001"):
            self.assertIn(name, all_jobs.stdout)
        paused = self.cli(first, "pause", "1")
        self.assertEqual(paused.returncode, 0, paused.stdout + paused.stderr)
        self.wait_state(first, first_id, "paused")
        self.assertEqual(self.wait_state(second, second_id, "running")["pid"], second_job["pid"])

    def test_same_job_name_on_two_workers_has_isolated_controls_and_concurrent_outputs(self):
        server = self.start_broker()
        first_executable, first_stages = self.staged_executable()
        second_executable, second_stages = self.staged_executable()
        first = self.start_worker(server, first_executable, name="orcas-first")
        second = self.start_worker(server, second_executable, name="orcas-second")
        first_id, _, _ = self.submit(first, filename="camera.json")
        second_id, _, _ = self.submit(second, filename="camera.json")
        first_job = self.wait_state(first, first_id, "running")
        second_job = self.wait_state(second, second_id, "running")
        self.assertEqual(first_job["name"], "camera-00001")
        self.assertEqual(second_job["name"], first_job["name"])
        self.assertEqual((first_job["number"], second_job["number"]), (1, 1))
        self.assertNotEqual(first_id, second_id)
        self.assertNotEqual(first_job["pid"], second_job["pid"])

        # The same short selector and public name resolve only on the explicitly
        # selected worker; holding or reprioritizing one cannot touch the other.
        paused = self.cli(first, "pause", "1")
        self.assertEqual(paused.returncode, 0, paused.stdout + paused.stderr)
        self.wait_state(first, first_id, "paused")
        prioritized = self.cli(first, "priority", "camera-00001", "7")
        self.assertEqual(prioritized.returncode, 0, prioritized.stdout + prioritized.stderr)
        untouched = self.wait_state(second, second_id, "running")
        self.assertEqual(untouched["pid"], second_job["pid"])
        self.assertEqual(untouched["priority"], 0)
        self.assertFalse(untouched["held"])
        self.assertEqual([job["job_id"] for job in self.jobs(first)], [first_id])
        self.assertEqual([job["job_id"] for job in self.jobs(second)], [second_id])

        occupied = self.folder / "camera-00001.result.json"
        occupied.write_text("previous answer\n")
        first_client, first_log = self.start_cli(first, "result", "1")
        second_client, second_log = self.start_cli(second, "result", "camera-00001")
        planned = "Output (planned): " + str(self.folder / "camera-00001.2.result.json")
        self.wait_log(first_client, first_log, planned)
        self.wait_log(second_client, second_log, planned)
        resumed = self.cli(first, "resume", "camera-00001")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.wait_state(first, first_id, "running")
        for stages in (first_stages, second_stages):
            (stages / "publish-primary").touch()
            (stages / "finish").touch()
        for client, log in ((first_client, first_log), (second_client, second_log)):
            self.assertEqual(client.wait(timeout=10), 0, log.read_text())
        self.assertEqual(occupied.read_text(), "previous answer\n")
        outputs = sorted(path for path in self.folder.glob("*.result.json") if path != occupied)
        self.assertEqual([path.name for path in outputs],
                         ["camera-00001.2.result.json", "camera-00001.3.result.json"])
        for output in outputs:
            self.assertEqual(json.loads(output.read_text())["solution"]["objective"], 26)
        self.assertEqual(self.jobs(first), [])
        self.assertEqual(self.jobs(second), [])

    def test_duplicate_worker_start_preserves_existing_queue_and_process(self):
        executable, stages = self.staged_executable()
        worker = self.start_worker(self.start_broker(), executable, name="orcas-existing")
        job_id, _, _ = self.submit(worker)
        before = self.wait_state(worker, job_id, "running")
        duplicate = subprocess.run(
            [sys.executable, str(REMOTE), "worker", "--server", worker["server"],
             "--name", worker["name"], "--executable", str(executable)],
            cwd=self.folder, env=self.test_env, capture_output=True, text=True, timeout=10)
        self.assertEqual(duplicate.returncode, 1, duplicate.stdout + duplicate.stderr)
        self.assertIn("already in use", duplicate.stderr)
        self.assertNotIn("ready;", duplicate.stdout)
        after = self.request(worker, self.job_request(worker, "status", job_id))
        self.assertEqual(after["instance"], worker["instance"])
        self.assertEqual(after["job"]["pid"], before["pid"])
        self.assertEqual(after["job"]["state"], "running")
        (stages / "publish-primary").touch()
        (stages / "finish").touch()
        self.assertEqual(self.result(worker, job_id)["job"]["state"], "succeeded")

    def test_duplicate_worker_probe_rejects_live_peer_without_a_local_lock(self):
        server = self.start_broker()
        peer = self.messenger_type("orcas-peer", self.transport_type(server), prefix=self.prefix)
        self.addCleanup(peer.close)
        requests = []
        def respond(event):
            if event["type"] == "in_request":
                requests.append(event["payload"])
                # Any answer means the name is occupied, even an incompatible
                # older application whose reply is not the current ORCAS schema.
                peer.respond(event["request_id"], "occupied")
        peer.listen(respond)
        duplicate = subprocess.run(
            [sys.executable, str(REMOTE), "worker", "--server", server, "--name", peer.name],
            cwd=self.folder, env=self.test_env, capture_output=True, text=True, timeout=10)
        self.assertEqual(duplicate.returncode, 1, duplicate.stdout + duplicate.stderr)
        self.assertIn("already in use", duplicate.stderr)
        self.assertNotIn("ready;", duplicate.stdout)
        self.assertTrue(requests)
        self.assertEqual(self.client(server).request(peer.name, "{}", timeout=1), "occupied")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux process signals")
    def test_live_all_detaches_during_background_discovery_without_stopping_job(self):
        executable, stages = self.staged_executable()
        worker = self.start_worker(self.start_broker(), executable=executable)
        job_id, _, _ = self.submit(worker, priority=7)
        pid = self.wait_for_pid(stages / "pid")
        observer, log = self.start_cli(worker, "list", "--all", "--live")
        # The first scan takes the configured two seconds. By the time this
        # frame is flushed, another two-second scan is waiting in the background.
        self.wait_log(observer, log, "camera-00001", timeout=5)
        detached_at = time.monotonic()
        observer.send_signal(signal.SIGINT)
        self.assertEqual(observer.wait(timeout=1.5), 130, log.read_text())
        self.assertLess(time.monotonic() - detached_at, 1.5)
        self.assertIn("Stopped waiting", log.read_text())
        current = self.request(worker, self.job_request(worker, "status", job_id))
        self.assertTrue(current["ok"], current)
        self.assertEqual((current["instance"], current["job"]["pid"],
                          current["job"]["state"], current["job"]["priority"]),
                         (worker["instance"], pid, "running", 7))
        self.assertEqual([job["job_id"] for job in self.jobs(worker)], [job_id])
        os.kill(pid, 0)
        self.assertEqual(list(self.folder.glob("*.result.json")), [])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux process signals")
    def test_live_status_recovers_timeout_without_delivering_or_resubmitting(self):
        executable, stages = self.staged_executable()
        worker = self.start_worker(self.start_broker(), executable=executable)
        job_id, _, _ = self.submit(worker, uniqueness=True)
        self.wait_for_pid(stages / "pid")
        observer, log = self.start_cli(worker, "status", "1", "--live")
        self.wait_log(observer, log, "Phase: Solving")
        worker["process"].send_signal(signal.SIGSTOP)
        try:
            self.wait_log(observer, log, "Monitoring interrupted:")
            self.assertIsNone(observer.poll())
        finally:
            worker["process"].send_signal(signal.SIGCONT)
        self.wait_log(observer, log, "Monitoring resumed:")
        self.assertEqual([job["job_id"] for job in self.jobs(worker)], [job_id])
        (stages / "publish-primary").touch()
        (stages / "finish").touch()
        self.assertEqual(observer.wait(timeout=10), 0, log.read_text())
        self.assertEqual(self.jobs(worker)[0]["job_id"], job_id)
        self.assertEqual(list(self.folder.glob("*.result.json")), [])
        self.assertEqual(self.result(worker, job_id)["job"]["state"], "succeeded")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux pause/resume")
    def large_camera(self):
        model = json.loads(self.camera_text)
        model["event_dictionary"]["events"][0]["name"] = 'Quoted "event" ' * 3500
        return model

    def test_get_paused_incumbent_preserves_search_and_control_responsiveness(self):
        # Generate a real matching incumbent and final answer larger than a broker frame.
        source = self.folder / "source.json"
        candidate = self.folder / "candidate.json"
        self.camera_text = json.dumps(self.large_camera())
        source.write_text(self.camera_text)
        subprocess.run([str(ROOT / "bin/orcas"), source, "--threads", "1", "--incumbent-file", candidate,
                        "--progress-file", self.folder / "progress.json", "--stop-file", self.folder / "stop"],
                       capture_output=True, check=True, timeout=15)
        self.primary_text = source.read_text()
        self.candidate_text = candidate.read_text()
        executable, stages = self.incumbent_executable()
        worker = self.start_worker(self.start_broker(max_payload=8192), executable=executable)
        job_id, _, _ = self.submit(worker, priority=7)
        pid = self.wait_for_pid(stages / "pid")
        self.assertEqual(self.cli(worker, "pause", "1").returncode, 0)
        paused = self.wait_state(worker, job_id, "paused")
        self.assertEqual(paused["best_score"], 26)
        listed = self.cli(worker, "list")
        self.assertIn("26", listed.stdout)
        output = self.folder / "paused-copy.json"
        copier, log = self.start_cli(worker, "get", "1", "-o", output)
        self.wait_file(stages / "exporting")
        observed = self.request(worker, self.job_request(worker, "status", job_id), timeout=1)
        self.assertTrue(observed["ok"], observed)
        self.assertEqual(observed["job"]["state"], "paused")
        (stages / "export-release").touch()
        self.assertEqual(copier.wait(timeout=10), 0, log.read_text())
        self.assertGreater(output.stat().st_size, 8192)
        saved = json.loads(output.read_text())["solution"]
        self.assertEqual((saved["status"], saved["objective"]), ("feasible", 26))
        after = self.wait_state(worker, job_id, "paused")
        self.assertEqual((after["pid"], after["priority"], after["held"]), (pid, 7, True))
        self.assertEqual(after["active_seconds"], paused["active_seconds"])
        stopped = self.cli(worker, "stop", "1", "-o", self.folder / "stopped.json")
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertEqual(json.loads((self.folder / "stopped.json").read_text())["solution"]["objective"], 26)
        self.assert_removed(worker, job_id)

    def test_incumbent_copy_survives_final_delivery_by_another_client(self):
        executable, stages = self.incumbent_executable()
        worker = self.start_worker(self.start_broker(), executable=executable)
        job_id, _, _ = self.submit(worker)
        self.wait_for_pid(stages / "pid")
        output = self.folder / "earlier-copy.json"
        copier, log = self.start_cli(worker, "get", "1", "-o", output)
        self.wait_file(stages / "exporting")
        (stages / "finish").touch()
        self.result(worker, job_id)
        delivered = self.cli(worker, "result", "1", "-o", self.folder / "final-answer.json")
        self.assertEqual(delivered.returncode, 0, delivered.stdout + delivered.stderr)
        self.assert_removed(worker, job_id)
        (stages / "export-release").touch()
        self.assertEqual(copier.wait(timeout=10), 0, log.read_text())
        self.assertEqual(json.loads(output.read_text())["solution"]["objective"], 26)

    def test_live_status_recovers_actual_broker_restart(self):
        executable, stages = self.staged_executable()
        server = self.start_broker()
        worker = self.start_worker(server, executable=executable)
        job_id, _, _ = self.submit(worker, uniqueness=True)
        pid = self.wait_for_pid(stages / "pid")
        observer, log = self.start_cli(worker, "status", "1", "--live")
        self.wait_log(observer, log, "Phase: Solving")
        broker, config, broker_log = self.brokers[server]
        # This test deliberately breaks its private broker connection. Capture
        # those expected diagnostics without changing normal transport logging.
        with self.assertLogs("nats_transport", level="WARNING") as diagnostics:
            try:
                self.stop_process(broker)
                self.wait_log(observer, log, "Monitoring interrupted:", timeout=10)
                replacement = subprocess.Popen([self.broker_binary, "-c", str(config)],
                                               stdout=broker_log, stderr=broker_log)
                self.addCleanup(self.stop_process, replacement)
                self.wait_log(observer, log, "Monitoring resumed:", timeout=15)
                current = self.request(worker, self.job_request(worker, "status", job_id))
                self.assertEqual((current["instance"], current["job"]["pid"]), (worker["instance"], pid))
                self.assertEqual([job["job_id"] for job in self.jobs(worker)], [job_id])
                (stages / "publish-primary").touch()
                (stages / "finish").touch()
                self.assertEqual(observer.wait(timeout=10), 0, log.read_text())
                self.assertEqual(self.jobs(worker)[0]["job_id"], job_id)
            except Exception as error:
                raise AssertionError("Broker restart check failed; captured transport diagnostics:\n" +
                                     "\n".join(diagnostics.output)) from error
            finally:
                # Close this in-process observer before test cleanup stops the
                # replacement broker, so teardown does not emit another outage.
                worker["client"].close()
        expected_prefixes = (f"Broker NATS connection failed for {server}: UnexpectedEOF:",
                             f"Broker TCP connection failed for {server}: ConnectionRefusedError:")
        unexpected = [record.getMessage() for record in diagnostics.records
                      if not record.getMessage().startswith(expected_prefixes)]
        self.assertEqual(unexpected, [], "Unexpected transport diagnostic during broker restart")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux process signals")
    def test_two_attached_clients_receive_success_at_the_same_output(self):
        executable, stages = self.staged_executable()
        worker = self.start_worker(self.start_broker(), executable=executable)
        job_id, _, _ = self.submit(worker)
        self.wait_for_pid(stages / "pid")
        output = self.folder / "shared-answer.json"
        output.write_text("previous answer\n")
        first, first_log = self.start_cli(worker, "result", "1", "-o", output)
        second, second_log = self.start_cli(worker, "result", "1", "-o", output)
        self.wait_log(first, first_log, "Phase: Solving")
        self.wait_log(second, second_log, "Phase: Solving")
        second.send_signal(signal.SIGSTOP)
        try:
            (stages / "publish-primary").touch()
            (stages / "finish").touch()
            self.assertEqual(first.wait(timeout=10), 0, first_log.read_text())
            self.assertEqual(self.jobs(worker), [])
        finally:
            second.send_signal(signal.SIGCONT)
        self.assertEqual(second.wait(timeout=10), 0, second_log.read_text())
        self.assertEqual(json.loads(output.read_text())["solution"]["objective"], 26)
        self.assertNotIn("unknown_job", second_log.read_text())
        self.assertNotIn("Output changed", second_log.read_text())

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux process signals")
    def test_run_and_stop_clients_both_receive_no_answer_outcome(self):
        stages = self.folder / "no-answer"
        stages.mkdir()
        executable = stages / "gated-orcas"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import os, sys, time\nfrom pathlib import Path\n"
            f"folder = Path({str(stages)!r})\n"
            "(folder / 'pid').write_text(str(os.getpid()))\n"
            "while not (folder / 'finish').exists(): time.sleep(0.01)\n"
            "sys.stderr.write('Status: unknown\\nCP-SAT returned UNKNOWN; no definitive solve result\\n')\n"
            "sys.exit(1)\n")
        executable.chmod(0o755)
        worker = self.start_worker(self.start_broker(), executable=executable)
        source = self.folder / "input.json"
        source.write_text(self.camera_text)
        output = self.folder / "keep-existing.json"
        output.write_text("previous answer\n")
        original, original_log = self.start_cli(worker, "run", source, "-o", output)
        self.wait_for_pid(stages / "pid")
        stopping, stopping_log = self.start_cli(worker, "stop", "1", "-o", output)
        self.wait_log(stopping, stopping_log, "State: stopping")
        stopping.send_signal(signal.SIGSTOP)
        try:
            (stages / "finish").touch()
            self.assertEqual(original.wait(timeout=10), 1, original_log.read_text())
            self.assertEqual(self.jobs(worker), [])
        finally:
            stopping.send_signal(signal.SIGCONT)
        self.assertEqual(stopping.wait(timeout=10), 1, stopping_log.read_text())
        for log in (original_log, stopping_log):
            self.assertIn("Stopped before a feasible schedule", log.read_text())
            self.assertNotIn("unknown_job", log.read_text())
        self.assertEqual(output.read_text(), "previous answer\n")

    def test_get_completed_answer_does_not_acknowledge_delivery(self):
        worker = self.start_worker(self.start_broker())
        job_id, _, _ = self.submit(worker)
        self.result(worker, job_id)
        copied = self.cli(worker, "get", "1")
        self.assertEqual(copied.returncode, 0, copied.stdout + copied.stderr)
        output = self.folder / "camera-00001.result.json"
        self.assertEqual(json.loads(output.read_text())["solution"]["objective"], 26)
        self.assertEqual([job["job_id"] for job in self.jobs(worker)], [job_id])
        observed = self.cli(worker, "status", "1", "--live")
        self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
        self.assertEqual([job["job_id"] for job in self.jobs(worker)], [job_id])
        delivered = self.cli(worker, "result", "1")
        self.assertEqual(delivered.returncode, 0, delivered.stdout + delivered.stderr)
        self.assertEqual(self.jobs(worker), [])
        self.assertEqual(len(list(self.folder.glob("*.result.json"))), 2)

    def test_broker_limit_above_one_mib_allows_larger_input_without_extra_option(self):
        worker = self.start_worker(self.start_broker(max_payload=2 * 1024 * 1024))
        source = self.folder / "large.json"
        source.write_text(self.camera_text + " " * (1024 * 1024))
        self.assertGreater(source.stat().st_size, 1024 * 1024)
        output = self.folder / "answer.json"
        result = self.cli(worker, "run", source, "-o", output)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(output.read_text())["solution"]["objective"], 26)
        self.assertEqual(self.jobs(worker), [])

    def test_oversize_request_reports_transport_limit_and_keeps_worker_usable(self):
        worker = self.start_worker(self.start_broker(max_payload=4096))
        source = self.folder / "oversized.json"
        source.write_text(self.camera_text + " " * 10000)
        output = self.folder / "keep.json"
        output.write_text("existing result\n")
        result = self.cli(worker, "run", source, "-o", output)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("too small for file transfer", result.stderr)
        self.assertNotIn("uncertain", result.stderr)
        self.assertEqual(self.jobs(worker), [])
        self.assertEqual(output.read_text(), "existing result\n")
        self.assertTrue(self.request(worker, {"op": "ping"})["ok"])

    def test_result_that_only_overflows_after_encoding_is_transferred_and_acknowledged(self):
        # The raw answer fits; its Messenger-encoded reply exceeds the broker limit.
        worker = self.start_worker(self.start_broker(max_payload=14 * 1024))
        # Compact requirements expand into a large public event timeline.
        problem = {"simulation_duration": 1024,
                   "resource_dictionary": {"resources": []},
                   "event_dictionary": {"events": [
                       {"id": 1, "name": "Signal", "duration": 0, "utility": 1}]},
                   "initial_resource_levels": {}, "event_maximum_occurrences": {"1": 1}}
        job_id, _, _ = self.submit(worker, json.dumps(problem))
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            status = self.request(worker, self.job_request(worker, "status", job_id))
            self.assertTrue(status["ok"], status)
            if status["job"]["state"] in TERMINAL:
                break
            time.sleep(0.04)
        else:
            self.fail("Expanded-timeline solve did not finish")
        self.assertEqual(status["job"]["state"], "succeeded", status)
        # Interrupt the first receiver after one genuine block. Only the final
        # result acknowledgement may retire the job, even with two receivers.
        from nats_file_transfer import NatsFileTransfer, NatsFileTransferCancelled
        raw = worker["client"].messenger
        offer = self.request(worker, self.job_request(worker, "result", job_id), client=raw)
        self.assertEqual(offer["_orcas_file"], "preparing")
        ticket = offer["ticket"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and offer["_orcas_file"] == "preparing":
            offer = self.request(worker, {"_orcas_file": "fetch", "ticket": ticket}, client=raw)
            time.sleep(0.02)
        self.assertEqual(offer["_orcas_file"], "download")
        receiver = NatsFileTransfer(raw.transport, "orcas.files." + uuid.uuid4().hex)
        stopped = threading.Event()
        previous = self.folder / "interrupted.json"
        previous.write_text("keep this file")

        def interrupt(progress):
            if progress.phase == "receiving":
                stopped.set()

        try:
            with self.assertRaises(NatsFileTransferCancelled):
                receiver.receive_file(offer["offer"], previous, block_size=512, overwrite=True,
                                      progress=interrupt, stopped=stopped)
        finally:
            receiver.close()
        self.assertEqual(previous.read_text(), "keep this file")
        self.assertEqual(self.request(worker, self.job_request(worker, "status", job_id))["job"]["state"], "succeeded")
        output = self.folder / "previous.json"
        output.write_text("previous result\n")
        fetched = self.cli(worker, "result", status["job"]["name"], "-o", output)
        self.assertEqual(fetched.returncode, 0, fetched.stdout + fetched.stderr)
        self.assertEqual(json.loads(output.read_text())["solution"]["objective"], 1)
        self.assert_removed(worker, job_id)

    def test_portfolio_requires_integer_certificate_and_pins_the_live_witness(self):
        server = self.start_broker()
        executable, files = self.incumbent_executable()
        (files / "export-release").touch()
        candidate = json.loads(self.candidate_text)
        seed = candidate["settings"]["random_seed"]
        first = self.start_worker(server, executable=executable, name="witness")
        proof_program = self.folder / "proof-solver"
        certificate = self.folder / "certificate"
        match = self.folder / "bound-match"
        proof_program.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys, time\nfrom pathlib import Path\n"
            "path = Path(sys.argv[sys.argv.index('--progress-file') + 1])\n"
            "while True:\n"
            f"    update = {{'best_bound': 26.0 if Path({str(match)!r}).exists() else 27.0}}\n"
            f"    if Path({str(certificate)!r}).exists(): update['exact_upper'] = '26'\n"
            "    tmp = path.with_suffix('.tmp')\n"
            "    tmp.write_text(json.dumps(update))\n"
            "    os.replace(tmp, path)\n"
            "    time.sleep(0.05)\n")
        proof_program.chmod(0o755)
        second = self.start_worker(server, executable=proof_program, name="proof")
        identity = uuid.uuid4().hex
        submission = self.job_request(first, "submit", identity, filename="camera.json",
                          workers=[first["name"], second["name"]], problem_json=self.camera_text,
                          settings={"backend": "cp_sat", "seed": seed, "threads": 1, "time_limit": 20})
        accepted = self.request(first, submission)
        self.assertTrue(accepted["ok"], accepted)
        self.assertEqual(self.request(first, submission)["job"]["number"], accepted["job"]["number"])
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            row = self.request(first, self.job_request(first, "status", identity))["job"]
            if row.get("best_score") == 26 and row["participants"][1]["best_bound"] == 27:
                break
            time.sleep(0.05)
        self.assertEqual(row.get("best_score"), 26, row)
        self.assertEqual(row["state"], "running")
        self.assertNotIn("proof", row)
        status = self.cli(first, "get", str(row["number"]), "-o", self.folder / "copy.json")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertEqual(json.loads((self.folder / "copy.json").read_text())["solution"]["status"], "feasible")
        self.assertTrue(self.request(first, self.job_request(first, "pause", identity))["ok"])
        paused = self.wait_state(first, identity, "paused")
        before = paused["active_seconds"]
        time.sleep(0.45)
        again = self.request(first, self.job_request(first, "status", identity))["job"]
        self.assertAlmostEqual(again["active_seconds"], before, delta=0.15)
        self.assertTrue(self.request(first, self.job_request(first, "priority", identity, priority=9))["ok"])
        self.assertTrue(self.request(first, self.job_request(first, "resume", identity))["ok"])
        match.touch()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            row = self.request(first, self.job_request(first, "status", identity))["job"]
            if row["participants"][1]["checking_bound"]:
                break
            time.sleep(0.05)
        self.assertTrue(row["participants"][1]["checking_bound"], row)
        self.assertNotIn("proof", row)
        certificate.touch()
        final = self.result(first, identity)
        self.assertEqual(final["job"]["state"], "succeeded", final)
        saved = json.loads(final["problem_json"])["solution"]
        self.assertEqual(saved["portfolio"]["proof"], {
            "method": "combined", "schedule_worker": first["name"], "bound_worker": second["name"]})
        self.assertEqual((saved["status"], saved["objective"], saved["best_bound"]), ("optimal", 26, 26))
        self.assertEqual([j["job_id"] for j in self.jobs(first)], [identity])
        self.assertEqual(self.jobs(second), [])
        self.assertTrue(self.request(first, self.job_request(first, "ack", identity))["ok"])
        self.assertEqual(self.result(first, identity)["problem_json"], final["problem_json"])

    def test_portfolio_waits_for_busy_member_and_keeps_identity_through_broker_restart(self):
        server = self.start_broker()
        executable, _ = self.slow_executable(delay=45)
        alpha = self.start_worker(server, executable=executable, name="portfolio-alpha")
        beta = self.start_worker(server, executable=executable, name="portfolio-beta")
        blocker, _, _ = self.submit(beta, priority=8)
        self.wait_state(beta, blocker, "running")
        parent = uuid.uuid4().hex
        submitted = self.request(alpha, self.job_request(alpha, "submit", parent, filename="input.json",
            workers=[alpha["name"], beta["name"]], problem_json=self.camera_text, settings={"threads": 1}))
        self.assertTrue(submitted["ok"], submitted)

        def member(worker, expected):
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                rows = [row for row in self.jobs(worker) if row.get("parent", {}).get("job_id") == parent]
                if rows and rows[0]["state"] == expected:
                    self.assertEqual(len(rows), 1)
                    return rows[0]
                time.sleep(0.08)
            self.fail(f"Participant on {worker['name']} did not become {expected}")

        a = member(alpha, "running")
        b = member(beta, "queued")
        observer, log = self.start_cli(alpha, "status", str(submitted["job"]["number"]), "--live")
        self.wait_log(observer, log, "Phase: Solving")
        broker, config, broker_log = self.brokers[server]
        with self.assertLogs("nats_transport", level="WARNING"):
            try:
                self.stop_process(broker)
                self.wait_log(observer, log, "Monitoring interrupted:", timeout=10)
            finally:
                replacement = subprocess.Popen([self.broker_binary, "-c", str(config)],
                                               stdout=broker_log, stderr=broker_log)
                self.addCleanup(self.stop_process, replacement)
                self.addCleanup(alpha["client"].close)
                self.addCleanup(beta["client"].close)
            self.wait_log(observer, log, "Monitoring resumed:", timeout=20)
        self.assertEqual(member(alpha, "running")["pid"], a["pid"])
        self.assertEqual(member(beta, "queued")["job_id"], b["job_id"])
        self.assertTrue(self.request(alpha, self.job_request(alpha, "priority", parent, priority=12))["ok"])
        self.assertEqual(member(beta, "running")["job_id"], b["job_id"])
        self.wait_state(beta, blocker, "paused")
        self.assertTrue(self.request(alpha, self.job_request(alpha, "cancel", parent))["ok"])
        self.assertEqual(self.result(alpha, parent)["job"]["state"], "cancelled")
        self.wait_state(beta, blocker, "running")
        self.assertEqual([row["job_id"] for row in self.jobs(beta)], [blocker])
        self.assertEqual([row["job_id"] for row in self.jobs(alpha)], [parent])

    def test_portfolio_transfers_large_problem_and_runs_uniqueness(self):
        server = self.start_broker(max_payload=8192)
        first = self.start_worker(server, name="portfolio-a")
        second = self.start_worker(server, name="portfolio-b")
        supervisor = self.start_worker(server, name="portfolio-supervisor")
        problem = self.large_camera()
        source = self.folder / "large.json"
        source.write_text(json.dumps(problem))
        answer = self.folder / "answer.json"
        result = subprocess.run([
            sys.executable, str(REMOTE), "run", str(source), "--workers", first["name"], second["name"],
            "--supervisor", supervisor["name"], "--server", server, "--threads", "2", "--seed", "7",
            "--uniqueness", "--time-limit", "25", "-o", str(answer)],
            cwd=self.folder, env=self.test_env, capture_output=True, text=True, timeout=40)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        saved = json.loads(answer.read_text())
        self.assertEqual(saved["event_dictionary"], problem["event_dictionary"])
        sol = saved["solution"]
        self.assertEqual((sol["status"], sol["objective"], sol["best_bound"]), ("optimal", 26, 26))
        self.assertEqual(sol["uniqueness"]["status"], json.loads(self.final_text)["solution"]["uniqueness"]["status"])
        self.assertEqual([p["seed"] for p in sol["portfolio"]["workers"]], [7, 8])
        self.assertIn(sol["portfolio"]["proof"]["method"], {"native", "integer", "combined"})
        for worker in first, second, supervisor:
            self.assertEqual(self.jobs(worker), [])

    def test_multi_block_model_embedded_hint_and_expanded_answer_on_an_eight_kib_broker(self):
        worker = self.start_worker(self.start_broker(max_payload=8192))
        source = self.folder / "large.json"
        problem = self.large_camera()
        source.write_text(json.dumps(problem))
        answer = self.folder / "answer.json"
        result = self.cli(worker, "run", source, "-o", answer)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        first = json.loads(answer.read_text())
        self.assertGreater(answer.stat().st_size, 8192)
        self.assertEqual(first["event_dictionary"], problem["event_dictionary"])
        self.assertEqual(first["solution"]["objective"], 26)
        again = self.folder / "with-hint.json"
        result = self.cli(worker, "run", answer, "--uniqueness", "-o", again)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        solved = json.loads(again.read_text())
        self.assertEqual(solved["solution"]["objective"], 26)
        self.assertIn("uniqueness", solved["solution"])
        self.assertEqual(self.jobs(worker), [])

    def test_large_queue_and_status_survive_diagnostic_output(self):
        executable = self.folder / "failed-solver"
        executable.write_text(f"#!{sys.executable}\nimport sys\n"
                              "sys.stderr.write('diagnostic line\\n' * 2000)\nsys.exit(1)\n")
        executable.chmod(0o755)
        worker = self.start_worker(self.start_broker(max_payload=8192), executable=executable)
        ids = [self.submit(worker, filename=f"case-{index}.json")[0] for index in range(2)]
        for job_id in ids:
            status = self.wait_state(worker, job_id, "failed")
            self.assertGreater(len(status["stderr"]), 7500)
        self.assertEqual({job["job_id"] for job in self.jobs(worker)}, set(ids))
        listed = self.cli(worker, "list", "--all")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        for index in range(2):
            self.assertIn(f"case-{index}-", listed.stdout)

    def test_corrupt_upload_and_foreign_ticket_do_not_submit_a_job(self):
        from nats_file_transfer import NatsFileTransfer

        worker = self.start_worker(self.start_broker(max_payload=8192))
        raw = worker["client"].messenger
        other = self.client(worker["server"]).messenger
        files = NatsFileTransfer(raw.transport, "orcas.files." + uuid.uuid4().hex)
        self.addCleanup(files.close)
        source = self.folder / "request.json"
        source.write_text(json.dumps(self.job_request(worker, "submit", uuid.uuid4().hex,
                                                     filename="camera.json", problem_json=self.camera_text,
                                                     settings={}, priority=0)) + " " * 20000)
        bad_offer = dict(files.offer_file(source), sha256="0" * 64)
        staged = self.request(worker, {"_orcas_file": "stage", "offer": bad_offer}, client=raw)
        use = {"_orcas_file": "use", "ticket": staged["ticket"]}
        stranger = self.request(worker, use, client=other)
        self.assertFalse(stranger["ok"])
        self.assertIn("Unknown", stranger["message"])
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            rejected = self.request(worker, use, client=raw)
            if "error" in rejected:
                break
            time.sleep(0.05)
        self.assertEqual(rejected.get("error"), "upload_failed", rejected)
        self.assertIn("SHA-256", rejected["message"])
        self.assertEqual(self.jobs(worker), [])


if __name__ == "__main__":
    unittest.main()
