"""Solver-free functional coverage for `make bin/echo`."""

import copy
import json
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
ECHO = ROOT / "bin/echo"


def normalized(problem):
    """Compare authoring semantics, including explicit zero resource profiles."""
    result = copy.deepcopy(problem)
    result.pop("solution", None)
    for resource in result["resource_dictionary"]["resources"]:
        resource.setdefault("units", "")
    for event in result["event_dictionary"]["events"]:
        event.setdefault("resource_use", {})
        if event.get("max_utility") == -1:
            event.pop("max_utility")

    for field in ("event_minimum_occurrences", "event_maximum_occurrences"):
        counts = {}
        for key, value in result.get(field, {}).items():
            if key.startswith("{"):
                ids = sorted(set(int(part) for part in key[1:-1].split(",")))
                key = "{" + ",".join(map(str, ids)) + "}"
            else:
                key = str(int(key))
            counts[key] = value
        if counts:
            result[field] = counts
        else:
            result.pop(field, None)

    for field, member in (("event_time_restrictions", "forbidden_run_intervals"),
                          ("event_order_precedences", "precedences")):
        entries = {}
        for key, item in result.get(field, {}).items():
            items = item[member]
            if field == "event_order_precedences":
                for rule in items:
                    if not rule.get("one_time_gate", False):
                        rule.pop("one_time_gate", None)
                    if rule.get("delay") == -1:
                        rule.pop("delay")
            if items:
                entries[str(int(key))] = {member: items}
        if entries:
            result[field] = entries
        else:
            result.pop(field, None)

    for field in ("event_batch_starts", "event_batch_ends", "event_batch_sequences"):
        entries = [group for group in result.get(field, []) if group]
        if entries:
            result[field] = entries
        else:
            result.pop(field, None)
    for field in ("final_resource_levels", "final_resource_min_levels",
                  "final_resource_max_levels"):
        if not result.get(field):
            result.pop(field, None)
    locks = {str(int(key)): sorted(times)
             for key, times in result.get("event_start_locks", {}).items() if times}
    if locks:
        result["event_start_locks"] = locks
    else:
        result.pop("event_start_locks", None)
    return result


class EchoTests(unittest.TestCase):
    def cli(self, *args, text=None):
        return subprocess.run([str(ECHO), *map(str, args)], input=text,
                              capture_output=True, text=True, timeout=10)

    def failed(self, result, position=False):
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.strip())
        if position:
            self.assertRegex(result.stderr, r"\b[1-9]\d*:[1-9]\d*:")

    def parse(self, text):
        result = self.cli("-", text=text)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def write(self, problem):
        result = self.cli("--from-json", "-", text=json.dumps(problem))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def roundtrip(self, source):
        text = self.write(source)
        converted = self.parse(text)
        self.assertEqual(normalized(converted), normalized(source))
        self.assertEqual(self.write(converted), text)
        return text, converted

    @staticmethod
    def tiny():
        return {"simulation_duration": 3,
                "resource_dictionary": {"resources": []},
                "event_dictionary": {"events": []},
                "initial_resource_levels": {}}

    @staticmethod
    def complete():
        return {
            "simulation_duration": 6,
            "resource_dictionary": {"resources": [
                {"id": 8, "name": "Power", "min": -10, "max": 10, "units": "W"},
                {"id": -3, "name": "Count", "min": -10, "max": 10},
            ]},
            "initial_resource_levels": {"8": 0, "-3": 0},
            "event_dictionary": {"events": [
                {"id": 40, "name": "Collect", "duration": 2, "utility": 3,
                 "max_utility": 5, "resource_use": {"8": [-1, 0, 1], "-3": [0, 0, 0]}},
                {"id": 2, "name": "Instant", "duration": 0, "utility": 0,
                 "resource_use": {"8": [0]}},
                {"id": 11, "name": "Free", "duration": 1, "utility": -1},
            ]},
            "event_minimum_occurrences": {"40": 1, "2": 0, "11": 1, "{11,2}": 1},
            "event_maximum_occurrences": {"40": 2, "2": 0, "{2,11}": 2, "{40}": 4},
            "event_time_restrictions": {
                "40": {"forbidden_run_intervals": [[1, 2], [3, 4]]},
                "11": {"forbidden_run_intervals": []}},
            "event_order_precedences": {
                "40": {"precedences": [
                    {"antecedent": 2, "delay": 0, "one_time_gate": True},
                    {"antecedent": 11},
                    {"antecedent": 2, "delay": 3, "one_time_gate": False}]},
                "2": {"precedences": []}},
            "event_batch_starts": [[40, 2], []],
            "event_batch_ends": [[2, 11]],
            "event_batch_sequences": [[11, 40, 11]],
            "event_start_locks": {"40": [2, 4], "2": [6]},
            "final_resource_levels": {"8": 5},
            "final_resource_min_levels": {"8": 3, "-3": -1},
            "final_resource_max_levels": {"8": 7, "-3": 2},
            "solution": {"objective_value": 999, "event_timeline": "discarded"},
        }

    def test_every_model_feature_roundtrips_with_semantic_assertions(self):
        text, converted = self.roundtrip(self.complete())
        self.assertEqual([r["id"] for r in converted["resource_dictionary"]["resources"]], [8, -3])
        self.assertEqual([e["id"] for e in converted["event_dictionary"]["events"]], [40, 2, 11])
        self.assertEqual(converted["event_dictionary"]["events"][0]["resource_use"]["-3"], [0, 0, 0])
        self.assertIn('occurrences "Instant" exactly 0', text)
        self.assertIn('require "Collect" after "Instant" starts delay 0 once', text)
        self.assertIn('require "Collect" after "Free" finishes', text)
        self.assertIn('sequence {"Free", "Collect", "Free"}', text)
        self.assertIn('lock "Collect" at 2', text)
        self.assertIn('lock "Instant" at 6', text)
        self.assertEqual(converted["event_start_locks"], {"2": [6], "40": [2, 4]})
        self.assertNotIn("solution", converted)

    def test_existing_fixture_families_roundtrip_without_solver(self):
        paths = [path for directory in ("problems", "psplib", "tests/AI")
                 for path in sorted((ROOT / directory).rglob("problem_statement.json"))
                 if directory == "tests/AI" or path.with_suffix(".echo").is_file()]
        # Exercise maintained model pairs and dedicated test fixtures, not
        # arbitrary local JSON inputs that may deliberately be invalid.
        self.assertGreaterEqual(len(paths), 15)
        for path in paths:
            with self.subTest(fixture=str(path.relative_to(ROOT))):
                source = json.loads(path.read_text())
                if path.parent.name in ("test04", "test05") and path.parent.parent.name == "AI":
                    # These two existing fixtures deliberately contain invalid models.
                    self.failed(self.cli("--from-json", "-", text=json.dumps(source)))
                else:
                    self.roundtrip(source)

    def test_empty_resource_free_and_zero_duration_models(self):
        self.roundtrip(self.tiny())
        problem = self.parse('simulation duration 1 add event "Tick" id 0 duration 0 utility 1')
        self.assertEqual(problem["resource_dictionary"]["resources"], [])
        self.assertEqual(problem["event_dictionary"]["events"][0]["resource_use"], {})
        self.roundtrip(problem)

    def test_forward_references_comments_case_and_sparse_offsets(self):
        problem = self.parse('''
            /* References can precede declarations. */
            OCCURRENCES "Work" EXACTLY 1
            final level "Energy" is 0
            simulation duration = 4
            add event "Work" duration 2 utility 7
            using resources "Energy" -2 at start "Energy" +1 at time 1 "Energy" +1 at end
            // Resource declared after its use.
            add resource "Energy" minimum 0 maximum 4 initial level 2
        ''')
        event = problem["event_dictionary"]["events"][0]
        resource = problem["resource_dictionary"]["resources"][0]
        self.assertEqual(event["resource_use"][str(resource["id"])], [-2, 1, 1])
        self.assertEqual(problem["event_minimum_occurrences"][str(event["id"])], 1)
        self.assertEqual(problem["event_maximum_occurrences"][str(event["id"])], 1)
        self.roundtrip(problem)

    def test_start_locks_support_forward_names_ids_and_horizon(self):
        problem = self.parse('''
            LOCK "Work" AT 3
            lock 9 at 5
            simulation duration 5
            add event "Work" id 4 duration 2 utility 0
            add event "Instant" id 9 duration 0 utility 0
        ''')
        self.assertEqual(problem["event_start_locks"], {"4": [3], "9": [5]})
        self.assertNotIn("event_maximum_occurrences", problem)
        self.roundtrip(problem)

    def test_invalid_start_locks_fail_at_source_position(self):
        base = 'simulation duration 5\nadd event "Work" id 4 duration 2 utility 0\n'
        for rule in ('lock "Missing" at 0', 'lock 404 at 0',
                     'lock "Work" at -1', 'lock "Work" at 4',
                     'lock "Work" at 1.5', 'lock "Work" at 2147483648',
                     'lock "Work" at 1\nlock 4 at 1'):
            with self.subTest(rule=rule):
                self.failed(self.cli("-", text=base + rule), position=True)

    def test_contradictory_lock_is_a_valid_model_for_solver_infeasibility(self):
        # Syntax/model validation must not mistake contradictory constraints
        # for malformed input. ORCAS's solver establishes infeasibility.
        problem = self.parse('''simulation duration 5
            add event "Work" id 4 duration 2 utility 0
            lock "Work" at 1
            forbid "Work" during [0,5)
            occurrences "Work" exactly 0
        ''')
        self.assertEqual(problem["event_start_locks"], {"4": [1]})
        self.roundtrip(problem)

    def test_json_lock_validation_rejects_invalid_ids_times_and_duplicates(self):
        for locks in ({"404": [0]}, {"40": [-1]}, {"40": [5]},
                      {"40": [1, 1]}, {"40": [True]}, {"40": [1.5]},
                      {"40": 1}, {"40": [2147483648]}):
            problem = self.complete()
            problem["event_start_locks"] = locks
            with self.subTest(locks=locks):
                self.failed(self.cli("--from-json", "-", text=json.dumps(problem)))

    def test_explicit_ids_are_reserved_before_automatic_assignment(self):
        problem = self.parse('''simulation duration 2
            add resource "Automatic" minimum 0 maximum 1 initial level 0
            add resource "Explicit" id 1 minimum 0 maximum 1 initial level 0
            add event "Automatic" duration 0 utility 0
            add event "Explicit" id 1 duration 0 utility 0
        ''')
        self.assertEqual([r["id"] for r in problem["resource_dictionary"]["resources"]], [2, 1])
        self.assertEqual([e["id"] for e in problem["event_dictionary"]["events"]], [2, 1])

    def test_strings_preserve_quotes_controls_unicode_and_comment_markers(self):
        problem = self.tiny()
        problem["resource_dictionary"]["resources"] = [
            {"id": 7, "name": 'Tank "A" \\ / /* literal */\n\té🚀',
             "min": 0, "max": 1, "units": '\t"liters"\n'}]
        problem["initial_resource_levels"] = {"7": 0}
        problem["event_dictionary"]["events"] = [
            {"id": 9, "name": 'Task // {name}\n', "duration": 0, "utility": 1,
             "resource_use": {"7": [0]}}]
        self.roundtrip(problem)

    def test_duplicate_names_preserve_numeric_references(self):
        problem = self.parse('''simulation duration 2
            add resource "Same" id 1 minimum 0 maximum 2 initial level 0
            add resource "Same" id 2 minimum 0 maximum 2 initial level 0
            add event "Task" id 1 duration 0 utility 0 using resources 1 0 at start
            add event "Task" id 2 duration 0 utility 0 using resources 2 0 at start
            occurrences 1 exactly 1 forbid 2 during [0,1)
        ''')
        text, converted = self.roundtrip(problem)
        self.assertIn("occurrences 1 exactly 1", text)
        self.assertIn("forbid 2 during", text)
        self.assertEqual(converted["event_dictionary"]["events"][0]["resource_use"], {"1": [0]})
        for extra in ('occurrences "Task" exactly 1',
                      'add event "Ambiguous" duration 0 utility 0 using resources "Same" 1 at start'):
            self.failed(self.cli("-", text=text + extra), position=True)

    def test_integer_limits_preserve_values(self):
        problem = self.tiny()
        problem["resource_dictionary"]["resources"] = [
            {"id": 2147483647, "name": "Limits", "min": -2147483648,
             "max": 2147483647, "units": ""}]
        problem["initial_resource_levels"] = {"2147483647": -2147483648}
        problem["event_dictionary"]["events"] = [
            {"id": -2147483648, "name": "Negative", "duration": 0,
             "utility": -2147483648, "resource_use": {}}]
        self.roundtrip(problem)

    def test_fractional_out_of_range_and_huge_echo_numbers_fail(self):
        for number in ("1.5", "2147483648", "-2147483649", "999999999999999999999999999999"):
            with self.subTest(number=number):
                self.failed(self.cli("-", text='simulation duration 3 add event "A" duration 0 utility ' + number),
                            position=True)

    def test_json_rejects_fractional_large_and_boolean_integer_fields(self):
        for value in (1.5, 2147483648, -2147483649, 1e300, True):
            problem = self.tiny()
            problem["event_dictionary"]["events"] = [
                {"id": 1, "name": "A", "duration": 0, "utility": value, "resource_use": {}}]
            with self.subTest(value=value):
                self.failed(self.cli("--from-json", "-", text=json.dumps(problem)))

    def test_json_integer_validation_covers_nested_model_fields(self):
        paths = [
            ("simulation_duration",),
            ("resource_dictionary", "resources", 0, "id"),
            ("resource_dictionary", "resources", 0, "min"),
            ("resource_dictionary", "resources", 0, "max"),
            ("initial_resource_levels", "8"),
            ("event_dictionary", "events", 0, "id"),
            ("event_dictionary", "events", 0, "duration"),
            ("event_dictionary", "events", 0, "max_utility"),
            ("event_dictionary", "events", 0, "resource_use", "8", 0),
            ("event_minimum_occurrences", "40"),
            ("event_maximum_occurrences", "{2,11}"),
            ("event_time_restrictions", "40", "forbidden_run_intervals", 0, 0),
            ("event_order_precedences", "40", "precedences", 0, "antecedent"),
            ("event_order_precedences", "40", "precedences", 0, "delay"),
            ("event_batch_starts", 0, 0),
            ("event_batch_ends", 0, 0),
            ("event_batch_sequences", 0, 0),
            ("event_start_locks", "40", 0),
            ("final_resource_levels", "8"),
            ("final_resource_min_levels", "8"),
            ("final_resource_max_levels", "8"),
        ]
        for path in paths:
            problem = self.complete()
            target = problem
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = 1.5
            with self.subTest(path=path):
                result = self.cli("--from-json", "-", text=json.dumps(problem))
                self.failed(result)
                self.assertIn("$", result.stderr)

    def test_repeated_deltas_accumulate_and_preserve_cancellation(self):
        problem = self.parse('''simulation duration 2
            add resource "R" id 1 minimum 0 maximum 5 initial level 0
            add event "A" duration 1 utility 0 using resources
                "R" +2 at start "R" -2 at 0 "R" +1 at end "R" +2 at time 1
        ''')
        self.assertEqual(problem["event_dictionary"]["events"][0]["resource_use"], {"1": [0, 3]})
        self.roundtrip(problem)
        # Narrow only the final sum; intermediate terms can cancel exactly.
        base = '''simulation duration 2
            add resource "R" id 1 minimum 0 maximum 1 initial level 0
            add event "A" duration 0 utility 0 using resources '''
        for effects, expected in [
            ('"R" +2147483647 at start "R" +1 at start "R" -1 at start', 2147483647),
            ('"R" -2147483648 at start "R" +1 at start', -2147483647),
        ]:
            with self.subTest(effects=effects):
                event = self.parse(base + effects)["event_dictionary"]["events"][0]
                self.assertEqual(event["resource_use"]["1"], [expected])

    def test_repeated_delta_overflow_and_int_min_coefficient_fail(self):
        base = '''simulation duration 2
            add resource "R" minimum 0 maximum 1 initial level 0
            add event "A" duration 0 utility 0 using resources '''
        for effects in ('"R" +2147483647 at start "R" +1 at start',
                        '"R" -2147483647 at start "R" -2 at start',
                        '"R" -2147483648 at start'):
            with self.subTest(effects=effects):
                self.failed(self.cli("-", text=base + effects), position=True)

    def test_parse_errors_have_positions_and_no_partial_output(self):
        cases = [
            'simulation duration 3\noccurrences "Missing" at most 1',
            'simulation duration 3\nadd event "A" duration 1 utility 0 using resources "Missing" 0 at start',
            'simulation duration 3\nadd event "A" duration 1 utility 0 using resources 1 0 at time 2',
            'simulation duration 3\nadd event "unterminated',
            'simulation duration 3\n/* unterminated',
            'simulation duration 3\nunknown statement',
            'simulation duration 3\nadd event "A" id 1 id 2 duration 0 utility 0',
            'simulation duration 3\noccurrences {} exactly 1',
        ]
        for text in cases:
            with self.subTest(text=text):
                self.failed(self.cli("-", text=text), position=True)

    def test_empty_and_reversed_forbidden_intervals_are_rejected(self):
        base = 'simulation duration 5 add event "A" duration 0 utility 1 '
        for interval in ("[0,0)", "[1,1)", "[5,5)", "[5,3)"):
            with self.subTest(interval=interval):
                result = self.cli("-", text=base + 'forbid "A" during ' + interval)
                self.failed(result, position=True)
                self.assertIn("start < end", result.stderr)

    def test_instantaneous_final_tick_forbidden_windows_roundtrip(self):
        for horizon in (4, 5):
            with self.subTest(horizon=horizon):
                problem = self.tiny()
                problem["simulation_duration"] = horizon
                problem["event_dictionary"]["events"] = [
                    {"id": 1, "name": "A", "duration": 0, "utility": 1}]
                problem["event_time_restrictions"] = {"1": {"forbidden_run_intervals": [[2, 5]]}}
                _text, converted = self.roundtrip(problem)
                self.assertEqual(converted["event_time_restrictions"]["1"]
                                 ["forbidden_run_intervals"], [[2, 5]])

    def test_forbidden_window_limits_distinguish_points_from_running_events(self):
        for duration, interval in ((0, [3, 6]), (1, [3, 5]), (1, [4, 5])):
            with self.subTest(duration=duration, interval=interval):
                problem = self.tiny()
                problem["simulation_duration"] = 4
                problem["event_dictionary"]["events"] = [
                    {"id": 1, "name": "A", "duration": duration, "utility": 1}]
                problem["event_time_restrictions"] = {"1": {"forbidden_run_intervals": [interval]}}
                self.failed(self.cli("--from-json", "-", text=json.dumps(problem)))
                text = (f'simulation duration 4 add event "A" duration {duration} utility 1 '
                        f'forbid "A" during [{interval[0]},{interval[1]})')
                self.failed(self.cli("-", text=text))

    def test_unknown_json_model_fields_and_comments_fail(self):
        for location in ("root", "resource", "event"):
            problem = self.complete()
            target = problem if location == "root" else problem[location + "_dictionary"][location + "s"][0]
            target["misspelled_field"] = 1
            with self.subTest(location=location):
                self.failed(self.cli("--from-json", "-", text=json.dumps(problem)))
        self.failed(self.cli("--from-json", "-", text='/* JSON comments unsupported */' + json.dumps(self.tiny())))

    def test_exact_final_level_accepts_consistent_bounds_and_rejects_conflicts(self):
        problem = self.complete()
        _text, converted = self.roundtrip(problem)
        self.assertEqual(converted["final_resource_levels"]["8"], 5)
        self.assertEqual(converted["final_resource_min_levels"]["8"], 3)
        self.assertEqual(converted["final_resource_max_levels"]["8"], 7)
        for exact in (2, 8):
            problem["final_resource_levels"]["8"] = exact
            with self.subTest(exact=exact):
                self.failed(self.cli("--from-json", "-", text=json.dumps(problem)))
        text = self.write(self.complete())
        for exact in (2, 8):
            self.failed(self.cli("-", text=text.replace('final level "Power" = 5',
                                                       'final level "Power" = ' + str(exact))))

    def test_check_mode_is_silent_in_both_directions(self):
        for args, text in ((["--check", "-"], 'simulation duration 2 add event "A" duration 0 utility 0'),
                           (["--from-json", "--check", "-"], json.dumps(self.complete()))):
            result = self.cli(*args, text=text)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")

    def test_file_conversion_and_failure_preserve_existing_output(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.echo"
            output = Path(directory) / "output.json"
            source.write_text('simulation duration 2 add event "A" duration 0 utility 0')
            output.write_text("old output")
            output.chmod(0o640)
            result = self.cli(source, "-o", output)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(json.loads(output.read_text())["simulation_duration"], 2)
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o640)
            before = output.read_bytes()
            source.write_text('simulation duration 2\nnot valid')
            self.failed(self.cli(source, "-o", output), position=True)
            self.assertEqual(output.read_bytes(), before)
            source.write_text(json.dumps({**self.tiny(), "unknown": 1}))
            self.failed(self.cli("--from-json", source, "-o", output))
            self.assertEqual(output.read_bytes(), before)

    def test_output_cannot_overwrite_input_or_follow_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.echo"
            source.write_text("simulation duration 2")
            before = source.read_bytes()
            self.failed(self.cli(source, "-o", source))
            self.assertEqual(source.read_bytes(), before)
            alias = Path(directory) / "alias.echo"
            alias.symlink_to(source)
            self.failed(self.cli(source, "-o", alias))
            self.assertTrue(alias.is_symlink())
            self.assertEqual(source.read_bytes(), before)
            other = Path(directory) / "other.json"
            other.write_text("keep")
            alias.unlink()
            alias.symlink_to(other)
            self.failed(self.cli(source, "-o", alias))
            self.assertTrue(alias.is_symlink())
            self.assertEqual(other.read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
