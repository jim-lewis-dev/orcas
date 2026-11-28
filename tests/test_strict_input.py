"""Adversarial input checks through the actual command-line entry points."""

import json
from pathlib import Path
import resource
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def encoded(value):
    return json.dumps(value, separators=(",", ":")).encode()


class StrictInputTests(unittest.TestCase):
    @staticmethod
    def problem():
        return {
            "simulation_duration": 2,
            "resource_dictionary": {"resources": [
                {"id": 1, "name": "Stock", "min": 0, "max": 10}]},
            "event_dictionary": {"events": [
                {"id": 1, "name": "Work", "duration": 1, "utility": 1,
                 "resource_use": {"1": [1, 0]}}]},
            "initial_resource_levels": {"1": 0},
            "solution": {"objective": 777, "sentinel": "previous result"},
        }

    @staticmethod
    def parameters():
        return {"grid": {"rows": 1, "cols": 1}, "cell_weight": [1],
                "simulation": {"simulation_duration": 2, "starting_cell_number": 0}}

    def run_file(self, tool, data, *args, limit_memory=False):
        def limits():
            # A regression must fail instead of allocating a multi-GB profile.
            resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.json"
            path.write_bytes(data)
            result = subprocess.run([str(ROOT / "bin" / tool), *map(str, args), str(path)],
                                    cwd=ROOT, capture_output=True, timeout=10,
                                    preexec_fn=limits if limit_memory else None)
            after = path.read_bytes()
        return result, after

    def reject_model(self, data):
        for tool, args in (("orcas", ()), ("echo", ("--from-json", "--check"))):
            with self.subTest(tool=tool):
                result, after = self.run_file(tool, data, *args)
                self.assertGreater(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(result.stderr.strip())
                self.assertEqual(after, data, "rejected input must retain the previous saved result")
                if tool == "echo":
                    self.assertEqual(result.stdout, b"")

    def reject_parameters(self, data):
        result, after = self.run_file("wayfinder", data)
        self.assertGreater(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(result.stderr.strip())
        self.assertEqual(result.stdout, b"", "invalid parameters must not emit a partial model")
        self.assertEqual(after, data)
        return result

    def test_unknown_model_fields_are_not_silently_ignored(self):
        paths = [(), ("resource_dictionary",), ("resource_dictionary", "resources", 0),
                 ("event_dictionary",), ("event_dictionary", "events", 0)]
        for path in paths:
            value = self.problem()
            target = value
            for key in path:
                target = target[key]
            target["misspelled_requirement"] = 1
            with self.subTest(path=path):
                self.reject_model(encoded(value))
        for field, entry in (
            ("event_order_precedences", {"1": {"precedences": [
                {"antecedent": 1, "delai": 1}]}}),
            ("event_time_restrictions", {"1": {"forbidden_run_intervals": [], "window": [0, 1]}}),
        ):
            value = self.problem()
            value[field] = entry
            with self.subTest(field=field):
                self.reject_model(encoded(value))

    def test_null_optional_model_fields_are_not_treated_as_absent(self):
        fields = ("event_minimum_occurrences", "event_maximum_occurrences",
                  "event_time_restrictions", "event_order_precedences", "event_start_locks",
                  "event_batch_starts", "event_batch_ends", "event_batch_sequences",
                  "final_resource_levels", "final_resource_min_levels", "final_resource_max_levels")
        for field in fields:
            value = self.problem()
            value[field] = None
            with self.subTest(field=field):
                self.reject_model(encoded(value))
        for field in ("resource_use", "max_utility"):
            value = self.problem()
            value["event_dictionary"]["events"][0][field] = None
            with self.subTest(event_field=field):
                self.reject_model(encoded(value))

    def test_references_and_alias_keys_cannot_discard_requirements(self):
        changes = [
            ("initial_resource_levels", {"1": 0, "01": 1}),
            ("event_maximum_occurrences", {"+1": 0}),
            ("event_minimum_occurrences", {"999": 1}),
            ("event_maximum_occurrences", {"{1}": 0, "{1,1}": 1}),
            ("event_minimum_occurrences", {"{1,}": 1}),
            ("event_start_locks", {"999": [0]}),
            ("final_resource_levels", {"999": 0}),
            ("event_batch_ends", [[1, 999]]),
        ]
        for field, replacement in changes:
            value = self.problem()
            value[field] = replacement
            with self.subTest(field=field, replacement=replacement):
                self.reject_model(encoded(value))

    def test_empty_and_reversed_forbidden_intervals_are_invalid(self):
        for interval in ([0, 0], [1, 1], [2, 2], [2, 1]):
            with self.subTest(interval=interval):
                value = self.problem()
                value["event_time_restrictions"] = {
                    "1": {"forbidden_run_intervals": [interval]}}
                self.reject_model(encoded(value))

    def test_over_horizon_batches_keep_optional_events_and_enforce_requirements(self):
        for field in ("event_batch_starts", "event_batch_ends", "event_batch_sequences"):
            for inactive in (1, 2, 3):
                for required in (None, inactive, 1 if inactive != 1 else 2):
                    with self.subTest(field=field, inactive=inactive, required=required):
                        value = self.problem()
                        value["simulation_duration"] = 4
                        value["event_dictionary"]["events"] = [
                            {"id": identifier, "name": f"Member {identifier}",
                             "duration": 2147483646 if identifier == inactive else 1,
                             "utility": 10, "resource_use": {}}
                            for identifier in (1, 2, 3)
                        ]
                        value["event_dictionary"]["events"].append({
                            "id": 4, "name": "Unrelated work", "duration": 1,
                            "utility": 2, "resource_use": {"1": [1, 0]}
                        })
                        value[field] = [[1, 2, 3]]
                        value["event_maximum_occurrences"] = {"4": 1}
                        value["final_resource_levels"] = {"1": 1}
                        if required is not None:
                            value["event_minimum_occurrences"] = {str(required): 1}
                        data = encoded(value)
                        result, after = self.run_file(
                            "orcas", data, "--threads", "1", limit_memory=True)
                        if required is not None:
                            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                            self.assertIn(b"Status: infeasible", result.stderr)
                            self.assertEqual(after, data)
                        else:
                            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                            saved = json.loads(after)
                            self.assertEqual(saved["solution"]["status"], "optimal")
                            self.assertEqual(saved["solution"]["objective"], 2)
                            starts = saved["solution"]["event_timeline"]["starts"]
                            self.assertEqual([event for row in starts for event in row], [4])
                            del saved["solution"]
                            del value["solution"]
                            self.assertEqual(saved, value, "expansion must not alter saved requirements")

    def test_fractional_overflow_boolean_and_rounded_numbers_fail(self):
        original = encoded(self.problem())
        for number in (b"true", b"1.5", b"2147483648", b"-2147483649", b"1e999",
                       b"1.0000000001", b"1.0000000000000000001", b"-1e-999"):
            with self.subTest(number=number):
                self.reject_model(original.replace(b'"utility":1', b'"utility":' + number))

    def test_duplicate_json_keys_fail_in_all_entrypoints(self):
        for data in (
            encoded(self.problem())[:-1] + b',"simulation_duration":2}',
            encoded(self.problem())[:-1] + b',"sim\\u0075lation_duration":2}',
            encoded(self.problem()).replace(b'"utility":1', b'"utility":1,"utility":0'),
        ):
            with self.subTest(model=data):
                self.reject_model(data)
        original = encoded(self.parameters())
        for replacement in (b'"rows":1,"rows":2', b'"rows":1,"r\\u006fws":1'):
            with self.subTest(generator=replacement):
                result = self.reject_parameters(original.replace(b'"rows":1', replacement))
                self.assertIn(b"JSON parse error", result.stderr)

    def test_malformed_utf8_and_surrogates_fail_in_all_entrypoints(self):
        for invalid_string in (b'"\xff"', b'"\xc0\xaf"', b'"\xed\xa0\x80"',
                               b'"\\ud800"', b'"\\udc00"'):
            with self.subTest(string=invalid_string):
                self.reject_model(encoded(self.problem()).replace(b'"Work"', invalid_string))
                # Require a parser error, not merely the later unknown-field
                # check: Wayfinder has no arbitrary string-valued parameters.
                params = encoded(self.parameters()).replace(b'"rows"', invalid_string)
                result = self.reject_parameters(params)
                self.assertIn(b"JSON parse error", result.stderr)

    def test_wayfinder_rejects_fractional_null_and_unknown_parameters(self):
        original = encoded(self.parameters())
        for number in (b"1.0000000001", b"1.0000000000000000001", b"-1e-999",
                       b"true", b"null", b"2147483648", b"1e999"):
            with self.subTest(number=number):
                self.reject_parameters(original.replace(b'"rows":1', b'"rows":' + number))
                self.reject_parameters(original.replace(b'"cell_weight":[1]', b'"cell_weight":[' + number + b']'))
        for field, replacement in (("simulation", {"simulation_duration": 2, "start_cell": 0}),
                                   ("connected_cells", {"orthoganal": True}),
                                   ("cell_constraints", [{"cell_number": 0, "min_stay": 1}]),
                                   ("minimum_visits", None), ("connected_cells", None)):
            params = self.parameters()
            params[field] = replacement
            with self.subTest(field=field):
                self.reject_parameters(encoded(params))

    def test_wayfinder_rejects_lost_limits_and_utility_overflow(self):
        for field in ("minimum_visits", "maximum_visits", "minimum_entries", "maximum_entries"):
            params = self.parameters()
            params[field] = []
            with self.subTest(field=field):
                self.reject_parameters(encoded(params))
        params = self.parameters()
        params["cell_constraints"] = [{"cell_number": 0, "max_stays": 0},
                                      {"cell_number": 0, "max_stays": 2}]
        self.reject_parameters(encoded(params))
        for weight, cost in ((2147483647, 1), (-2147483648, -1)):
            params = self.parameters()
            params["cell_weight"] = [weight]
            params["simulation"]["move_cost"] = cost
            with self.subTest(weight=weight, cost=cost):
                self.reject_parameters(encoded(params))

    def test_invalid_lock_files_preserve_saved_problem(self):
        inputs = (b'[{"event_id":1,"time":0,"tiem":0}]',
                  b'[{"event_id":1.0000000000000000001,"time":0}]',
                  b'[{"event_id":1,"time":-1e-999}]',
                  b'[{"event_id":1,"time":0,"time":1}]',
                  b'[{"event_id":1,"time":null}]')
        with tempfile.TemporaryDirectory() as directory:
            model = Path(directory) / "model.json"
            guidance = Path(directory) / "starts.json"
            before = encoded(self.problem())
            for data in inputs:
                model.write_bytes(before)
                guidance.write_bytes(data)
                with self.subTest(data=data):
                    result = subprocess.run([str(ROOT / "bin/orcas"), str(model), "--lock", str(guidance)],
                                            cwd=ROOT, capture_output=True, timeout=10)
                    self.assertGreater(result.returncode, 0, result.stdout + result.stderr)
                    self.assertTrue(result.stderr.strip())
                    self.assertEqual(model.read_bytes(), before)
                    self.assertEqual(guidance.read_bytes(), data)

    def test_exact_integer_spellings_and_generated_models_remain_accepted(self):
        for number in (b"1.0", b"10e-1", b"0e999"):
            data = encoded(self.problem()).replace(b'"utility":1', b'"utility":' + number)
            with self.subTest(number=number):
                result, after = self.run_file("echo", data, "--from-json", "--check")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(after, data)
        generated, after = self.run_file("wayfinder", encoded(self.parameters()))
        self.assertEqual(generated.returncode, 0, generated.stderr)
        self.assertEqual(after, encoded(self.parameters()))
        accepted, _ = self.run_file("echo", generated.stdout, "--from-json", "--check")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        solved, saved = self.run_file("orcas", encoded(self.problem()))
        self.assertEqual(solved.returncode, 0, solved.stderr)
        self.assertEqual(json.loads(saved)["solution"]["objective"], 2)

    def test_close_integer_utilities_remain_distinguishable(self):
        # Enumerate all subsets independently of the solver formulation. Each
        # competing event is feasible alone, but every pair exceeds a resource.
        demands = ((5, 7), (11, 2), (6, 6))
        cases = (
            ((43, 77, 69), 0),
            ((1000000043, 1000000077, 1000000069), 0),
            ((2147483646, 2147483647, 2147483645), 0),
            ((2147483646, 2147483647, 2147483645), 1000)
        )
        for utilities, bonus_count in cases:
            feasible = []
            for mask in range(8):
                chosen = [i for i in range(3) if mask & (1 << i)]
                if all(sum(demands[i][r] for i in chosen) <= 12 for r in range(2)):
                    feasible.append((sum(utilities[i] for i in chosen), chosen))
            best, chosen = max(feasible)
            expected = best + bonus_count * 2000000000
            events = [
                {"id": i + 1, "name": f"Choice {i + 1}", "duration": 1,
                 "utility": utility,
                 "resource_use": {str(r + 1): [-amount, 0]
                                  for r, amount in enumerate(demands[i])}}
                for i, utility in enumerate(utilities)
            ]
            events.extend(
                {"id": i + 4, "name": f"Bonus {i + 1}", "duration": 1,
                 "utility": 2000000000}
                for i in range(bonus_count)
            )
            problem = {
                "simulation_duration": 1,
                "resource_dictionary": {"resources": [
                    {"id": r, "name": f"Resource {r}", "min": 0, "max": 12}
                    for r in (1, 2)]},
                "initial_resource_levels": {"1": 12, "2": 12},
                "event_dictionary": {"events": events},
                "event_maximum_occurrences": {"1": 1, "2": 1, "3": 1}
            }
            # The close INT_MAX and trillion-scale cases target the GLPK
            # tolerance specifically; retain cross-backend coverage below it.
            backends = ("glpk",) if utilities[0] == 2147483646 else (
                "cp_sat", "cbc", "highs", "glpk", "scip")
            for backend in backends:
                with self.subTest(backend=backend, utilities=utilities, bonus_count=bonus_count):
                    result, saved = self.run_file("orcas", encoded(problem), "--backend", backend)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    solution = json.loads(saved)["solution"]
                    self.assertEqual(solution["status"], "optimal")
                    self.assertEqual(solution["objective"], expected)
                    self.assertEqual(set(solution["event_timeline"]["starts"][0]),
                                     {i + 1 for i in chosen} | set(range(4, bonus_count + 4)))


if __name__ == "__main__":
    unittest.main()
