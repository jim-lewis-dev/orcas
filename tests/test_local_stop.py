"""Real SIGINT requests during native search retain a validated local answer."""

import json
import os
from pathlib import Path
import queue
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
ORCAS = ROOT / "bin/orcas"
BACKENDS = ("cp_sat", "cbc", "highs", "glpk", "scip")


def independent_events(count=260):
    """One event per vertex; each edge's unit resource prevents both endpoints."""
    events = [{"id": i + 1, "name": f"Event {i + 1}", "duration": 1,
               "utility": 1, "resource_use": {}} for i in range(count)]
    resources, levels, edges = [], {}, []
    state = 9137
    for i in range(count):
        for j in range(i):
            state = (state * 1664525 + 1013904223) & 0xffffffff
            if state % 5:
                continue
            identifier = len(resources) + 1
            key = str(identifier)
            resources.append({"id": identifier, "name": f"Pair {identifier}", "min": 0, "max": 1})
            levels[key] = 1
            events[i]["resource_use"][key] = [-1, 0]
            events[j]["resource_use"][key] = [-1, 0]
            edges.append((i + 1, j + 1))
    return {
        "simulation_duration": 1,
        "resource_dictionary": {"resources": resources},
        "event_dictionary": {"events": events},
        "initial_resource_levels": levels,
        "event_maximum_occurrences": {str(i + 1): 1 for i in range(count)},
        "solution": {"event_timeline": {"simulation_duration": 1, "starts": [[], []]}}
    }, edges


@unittest.skipUnless(os.name == "posix" and shutil.which("stdbuf"), "requires POSIX signals and stdbuf")
class LocalStopTests(unittest.TestCase):
    def test_ctrl_c_during_native_search_saves_a_validated_answer_on_all_backends(self):
        source, edges = independent_events()
        # Read actual backend progress rather than guessing a delay before SIGINT.
        # CBC's LP relaxation and GLPK's integer phase are both inside native search.
        markers = {
            "cp_sat": "Starting search",
            "cbc": "Continuous objective value",
            "highs": "Solving MIP model",
            "glpk": "Integer optimization begins",
            "scip": "time | node"
        }
        with tempfile.TemporaryDirectory(prefix="orcas-local-stop-") as directory:
            for backend in BACKENDS:
                with self.subTest(backend=backend):
                    path = Path(directory) / f"{backend}.json"
                    path.write_text(json.dumps(source))
                    arguments = [shutil.which("stdbuf"), "-oL", "-eL", str(ORCAS), str(path),
                                 "--backend", backend, "--log", "--uniqueness", "--time-limit", "30"]
                    if backend in {"cp_sat", "highs", "scip"}:
                        arguments.extend(["--threads", "1"])
                    process = subprocess.Popen(arguments, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                               text=True, start_new_session=True)
                    lines, received = [], queue.Queue()

                    def collect():
                        for line in process.stdout:
                            lines.append(line)
                            received.put(line)
                        received.put(None)

                    reader = threading.Thread(target=collect)
                    reader.start()
                    try:
                        deadline = time.monotonic() + 20
                        while True:
                            remaining = deadline - time.monotonic()
                            self.assertGreater(remaining, 0, "native search did not begin:\n" + "".join(lines))
                            try:
                                line = received.get(timeout=remaining)
                            except queue.Empty:
                                self.fail("native search did not begin:\n" + "".join(lines))
                            self.assertIsNotNone(line, "solver ended before interruption:\n" + "".join(lines))
                            if markers[backend] in line:
                                break
                        stopped = time.monotonic()
                        process.send_signal(signal.SIGINT)
                        process.wait(timeout=10)
                        reader.join(timeout=2)
                        output = "".join(lines)
                        self.assertEqual(process.returncode, 0, output)
                        self.assertLess(time.monotonic() - stopped, 10, output)
                        saved = json.loads(path.read_text())["solution"]
                        self.assertEqual(saved["status"], "feasible", output)
                        self.assertEqual(saved["uniqueness"]["status"], "not_checked", output)
                        timeline = saved["event_timeline"]
                        self.assertEqual(timeline["simulation_duration"], 1)
                        self.assertEqual(timeline["starts"][1], [])
                        selected = timeline["starts"][0]
                        self.assertEqual(len(selected), len(set(selected)))
                        self.assertTrue(all(type(event) is int and 1 <= event <= 260 for event in selected))
                        chosen = set(selected)
                        self.assertTrue(all(left not in chosen or right not in chosen for left, right in edges))
                        self.assertEqual(saved["objective"], len(selected))
                        if saved["best_bound"] is not None:
                            self.assertGreaterEqual(saved["best_bound"], saved["objective"])
                        self.assertIn("with validated solution", output)
                    finally:
                        if process.poll() is None:
                            process.kill()
                            process.wait(timeout=5)
                        reader.join(timeout=5)
                        process.stdout.close()


if __name__ == "__main__":
    unittest.main()
