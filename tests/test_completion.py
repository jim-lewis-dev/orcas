"""Bash completion stays in sync, quiet, bounded, and strictly read-only."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import pty
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import completion
import install
import remote


class CompletionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="orcas-completion-")
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        environment = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.folder / "config")}, clear=False)
        environment.start()
        self.addCleanup(environment.stop)

    def complete(self, line, point=None):
        command = line.split()[0]
        return completion.complete(line, len(line) if point is None else point, command)[2]

    def test_remote_commands_and_every_flag_follow_the_actual_parser(self):
        parser = remote.parser()
        subparsers = next(action.choices for action in parser._actions
                          if isinstance(action, argparse._SubParsersAction))
        self.assertEqual(set(self.complete("orcas-remote ")), set(subparsers))
        self.assertEqual(set(self.complete("orcas-remote -")), {"-h", "--help"})
        for command, child in subparsers.items():
            with self.subTest(command=command):
                self.assertEqual(set(self.complete(f"orcas-remote {command} -")),
                                 {flag for flag, action in completion.option_map(child).items()
                                  if action.help != argparse.SUPPRESS})
        self.assertNotIn("monitor", self.complete("orcas-remote "))

    def test_remote_backends_follow_parser_choices_in_both_forms(self):
        action = next(action for action in remote.parser()._subparsers._group_actions[0]
                      .choices["run"]._actions if action.dest == "backend")
        self.assertEqual(set(self.complete("orcas-remote run --backend ")), set(action.choices))
        self.assertEqual(self.complete("orcas-remote run --backend=cp"), ["--backend=cp_sat"])
        self.assertEqual(self.complete("orcas-remote run --back h"), ["highs"])

    def test_numeric_arguments_and_server_urls_never_fall_back_to_files(self):
        for line in (
                "orcas-remote run --threads ", "orcas-remote run --time-limit 1",
                "orcas-remote run --seed ", "orcas-remote run --priority ",
                "orcas-remote run --request-timeout ", "orcas-remote worker --max-jobs ",
                "orcas-remote priority 1 ", "orcas-remote list --server "):
            with self.subTest(line=line):
                self.assertEqual(self.complete(line), [])
        self.assertIn("--backend", self.complete("orcas-remote run input.json --threads 16 -"))

    def test_paths_spaces_quotes_and_dash_termination(self):
        path = self.folder / "two words.echo"
        path.touch()
        (self.folder / "directory with spaces").mkdir()
        prefix = str(self.folder) + "/two"
        for line in (f"orcas-remote run {prefix}", f"orcas-remote run '{prefix}",
                     f'orcas-remote run "{prefix}', f"orcas-remote run -- {prefix}",
                     f"orcas-remote result 1 -o {prefix}",
                     f"orcas-remote worker --executable {prefix}"):
            with self.subTest(line=line):
                self.assertEqual(self.complete(line), [str(path)])
        self.assertEqual(self.complete(f"orcas-remote result 1 --output={prefix}"),
                         ["--output=" + str(path)])
        self.assertEqual(self.complete(f"orcas-remote result 1 -o{prefix}"), ["-o" + str(path)])
        self.assertEqual(completion.filenames("~"), ["~/"])
        self.assertEqual(self.complete(f"orcas-remote run {self.folder}/dir"),
                         [str(self.folder / "directory with spaces") + "/"])

    def test_worker_and_job_queries_use_destination_on_either_side_of_cursor(self):
        samples = (
            ("orcas-remote status --worker alpha --server nats://one:4222 cam", None),
            ("orcas-remote status cam --worker alpha --server=nats://one:4222", len("orcas-remote status cam")),
            ("orcas-remote priority --server=nats://one:4222 cam --worker=alpha 9", len("orcas-remote priority --server=nats://one:4222 cam")),
        )
        for line, point in samples:
            with self.subTest(line=line), patch.object(completion, "live_candidates",
                                                       return_value=["camera-00001", "1", "other-00002"]) as query:
                self.assertEqual(self.complete(line, point), ["camera-00001"])
                self.assertEqual(query.call_args.args, ("jobs", {"worker": "alpha", "server": "nats://one:4222"}))
        line = "orcas-remote list --worker al --server nats://one:4222"
        with patch.object(completion, "live_candidates", return_value=["alpha", "beta"]) as query:
            self.assertEqual(self.complete(line, len("orcas-remote list --worker al")), ["alpha"])
            self.assertEqual(query.call_args.args, ("workers", {"server": "nats://one:4222"}))

    def test_all_job_commands_offer_numbers_and_full_names_without_mutation(self):
        commands = ("status", "result", "get", "pause", "resume", "priority", "cancel", "stop")
        for command in commands:
            with self.subTest(command=command), patch.object(completion, "live_candidates",
                                                            return_value=["1", "camera-00001"]):
                self.assertEqual(self.complete(f"orcas-remote {command} "), ["1", "camera-00001"])
                self.assertEqual(self.complete(f"orcas-remote {command} 1"), ["1"])

    def test_supervisor_names_and_parent_jobs_complete(self):
        with patch.object(completion, "live_candidates", return_value=["alpha", "beta"]) as query:
            self.assertEqual(self.complete("orcas-remote run model.json --supervisor al"), ["alpha"])
            self.assertEqual(query.call_args.args[0], "workers")
        for line, point in (
            ("orcas-remote status --supervisor alpha cam", None),
            ("orcas-remote status cam --supervisor=alpha", len("orcas-remote status cam"))
        ):
            with self.subTest(line=line), patch.object(completion, "live_candidates",
                                                       return_value=["camera-00001"]) as query:
                self.assertEqual(self.complete(line, point), ["camera-00001"])
                self.assertEqual(query.call_args.args, ("jobs", {"supervisor": "alpha"}))

    def test_live_parent_job_query_uses_supervisor(self):
        with patch("remote_config.resolve_remote", return_value=("nats://one:4222", "alpha")) as resolve, \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, '["1"]', "")):
            self.assertEqual(completion.live_candidates("jobs", {"supervisor": "alpha"}), ["1"])
        resolve.assert_called_once_with(server=None, worker="alpha")

    def test_space_separated_workers_complete_each_name_without_duplicates(self):
        with patch.object(completion, "live_candidates", return_value=["alpha", "beta", "charlie"]):
            self.assertEqual(self.complete("orcas-remote run model.json --workers "),
                             ["alpha", "beta", "charlie"])
            self.assertEqual(self.complete("orcas-remote run model.json --workers alpha "),
                             ["beta", "charlie"])
            self.assertEqual(self.complete("orcas-remote run model.json --workers alpha b"), ["beta"])
            self.assertEqual(self.complete("orcas-remote run model.json --workers alpha beta "), ["charlie"])
            self.assertEqual(self.complete("orcas-remote run model.json --workers alpha beta --supervisor a"), ["alpha"])

    def test_worker_list_completion_ends_at_next_option(self):
        line = "orcas-remote run model.json --workers alpha beta --threads 8 -"
        options = self.complete(line)
        self.assertIn("--supervisor", options)
        self.assertIn("--cooperative-strategy", options)
        self.assertEqual(self.complete("orcas-remote run model.json --workers alpha beta --cooperative-strategy n"),
                         ["neighborhood"])
        self.assertEqual(self.complete("orcas-remote run model.json --workers alpha beta --cooperative-strategy sh"),
                         ["shared"])
        self.assertEqual(self.complete("orcas-remote run model.json --workers alpha beta --cooperative-strategy po"),
                         ["portfolio"])
        self.assertEqual(self.complete("orcas-remote run model.json --workers alpha beta --cooperative-strategy so"),
                         ["solutions"])
        self.assertEqual(self.complete("orcas-remote run model.json --workers alpha beta --cooperative-strategy bo"),
                         ["bounds"])
        self.assertNotIn("--report-file", options)
        self.assertIn("--threads", self.complete("orcas-remote run model.json --workers alpha beta --t"))

    def test_query_is_read_only_and_targets_one_worker(self):
        messenger = object()
        reply = {"instance": "a" * 32, "jobs": [{"number": 1, "name": "camera-00001"}]}
        with patch.object(remote, "connection", return_value=contextlib.nullcontext((messenger, None))), \
                patch.object(remote, "request", return_value=reply) as request:
            self.assertEqual(completion.query("jobs", "nats://selected:4222", "beta"),
                             ["1", "camera-00001"])
        self.assertEqual([call.args[2] for call in request.call_args_list],
                         [{"op": "ping"}, {"op": "list", "instance": "a" * 32}])
        self.assertTrue(all(call.args[1].worker == "beta" for call in request.call_args_list))
        self.assertTrue(all(call.args[1].server == "nats://selected:4222" for call in request.call_args_list))

    def test_live_query_timeout_is_hard_bounded_and_quiet(self):
        stalled = self.folder / "stalled.py"
        stalled.write_text("import time\nprint('secret credentials', flush=True)\ntime.sleep(30)\n")
        started = time.monotonic()
        with patch.object(completion, "__file__", str(stalled)):
            candidates = completion.live_candidates("jobs", {"worker": "alpha"})
        self.assertEqual(candidates, [])
        self.assertLess(time.monotonic() - started, 1.5)
        with patch.object(completion, "complete", side_effect=ValueError("secret credentials")), \
                contextlib.redirect_stdout(io.StringIO()) as output, \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(completion.main(["orcas-remote status ", "20", "orcas-remote", ""]), 0)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(errors.getvalue(), "")

    def test_saved_worker_is_available_when_discovery_is_offline(self):
        with patch("remote_config.resolve_remote", return_value=("nats://u:secret@one:4222", "alpha")), \
                patch.object(subprocess, "run", side_effect=OSError("secret")):
            self.assertEqual(completion.live_candidates("workers", {}), ["alpha"])

    def test_native_help_derives_options_choices_and_multiple_path_arguments(self):
        help_text = """Usage: orcas INPUT [options]
  --new-flag                          Future flag
  --backend cp_sat|new_solver         Solver
  --count N                          Integer
  --file FILE                        File
  --export-incumbent ORIGINAL CANDIDATE OUTPUT  Export
  -h, --help                         Help
"""
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", help_text)):
            self.assertEqual(set(self.complete("orcas -")),
                             {"--new-flag", "--backend", "--count", "--file", "--export-incumbent", "-h", "--help"})
            self.assertEqual(self.complete("orcas input --backend n"), ["new_solver"])
            self.assertEqual(self.complete("orcas input --count "), [])
            path = self.folder / "candidate.json"
            path.touch()
            for previous in ("", "original ", "original candidate "):
                self.assertEqual(self.complete(f"orcas --export-incumbent {previous}{self.folder}/can"), [str(path)])

    def test_bash_registration_and_wordbreak_replacement(self):
        root = Path(completion.__file__).resolve().parent
        script = root / "completions/orcas.bash"
        cases = [
            ("orcas-remote run --backend=cp", ["orcas-remote", "run", "--backend", "=", "cp"], ["cp_sat"]),
            ("orcas-remote run --backend=", ["orcas-remote", "run", "--backend", "="], ["cbc", "cp_sat", "glpk", "highs", "scip"]),
            ("orcas-remote run --backend c", ["orcas-remote", "run", "--backend", "c"], ["cbc", "cp_sat"]),
        ]
        for line, parts, expected in cases:
            command = (f"source {shlex.quote(str(script))}\n"
                       f"COMP_LINE={shlex.quote(line)}\nCOMP_POINT=${{#COMP_LINE}}\n"
                       f"COMP_WORDS=({shlex.join(parts)})\nCOMP_CWORD={len(parts) - 1}\n"
                       "_orcas_complete\nprintf '%s\\n' \"${COMPREPLY[@]}\"\n")
            result = subprocess.run(["bash", "--noprofile", "--norc", "-c", command],
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.splitlines(), expected)
            self.assertEqual(result.stderr, "")

    def test_real_bash_quotes_job_names_without_completing_local_directories(self):
        root = Path(completion.__file__).resolve().parent
        job = "two words'$()-00001"
        (self.folder / job).mkdir()
        # Keep this integration test independent of a broker: only replace the
        # candidate source, retaining the production quoting and Bash adapter.
        (self.folder / "completion.py").write_text(
            "import sys\n" + f"sys.path.insert(0, {str(root)!r})\n"
            "import completion\n"
            "completion.complete = lambda line, point, command: "
            f"('jobs', completion.context(line, point)[1], [{job!r}])\n"
            "completion.main()\n")
        for prefix in ("two", '"two', "'two", '"two"', "'two'"):
            with self.subTest(prefix=prefix):
                master, slave = pty.openpty()
                process = subprocess.Popen(
                    ["bash", "--noprofile", "--norc", "-i"], cwd=self.folder,
                    stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
                    env={"PATH": os.defpath, "HOME": str(self.folder), "TERM": "dumb", "PS1": "PROMPT> "})
                os.close(slave)

                def receive():
                    output = b""
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        if select.select([master], [], [], 0.1)[0]:
                            output += os.read(master, 65536)
                            if output.endswith(b"PROMPT> "):
                                return output.decode()
                    self.fail("Bash completion did not return promptly: " + repr(output))

                try:
                    receive()
                    setup = (f"source {shlex.quote(str(root / 'completions/orcas.bash'))}; "
                             f"_orcas_completion_root={shlex.quote(str(self.folder))}; "
                             "orcas-remote() { printf '<%s>\\n' \"$@\"; }\n")
                    os.write(master, setup.encode())
                    receive()
                    os.write(master, ("orcas-remote status " + prefix + "\t\n").encode())
                    result = receive()
                    self.assertIn("<status>\r\n<" + job + ">\r\n", result)
                    self.assertNotIn("<" + job + "/>", result)
                finally:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                    os.close(master)


class CompletionInstallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="orcas-completion-install-")
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.root = self.folder / "source tree"
        (self.root / "completions").mkdir(parents=True)
        (self.root / "completions/orcas.bash").write_text("# bash completion\n")
        (self.root / "completion.py").touch()
        environment = patch.dict(os.environ, {"HOME": str(self.folder), "XDG_DATA_HOME": str(self.folder / "data")}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)

    def test_install_is_idempotent_uses_xdg_and_does_not_edit_profiles(self):
        profiles = [self.folder / name for name in (".bashrc", ".profile")]
        for path in profiles:
            path.write_text("preserve me\n")
        paths = install.install_completion(self.root, remote=True)
        self.assertEqual({path.name for path in paths}, {"orcas", "orcas-remote"})
        self.assertTrue(all(path.parent == self.folder / "data/bash-completion/completions" for path in paths))
        before = [path.read_text() for path in paths]
        self.assertEqual(install.install_completion(self.root, remote=True), paths)
        self.assertEqual(before, [path.read_text() for path in paths])
        self.assertIn("source '" + str(self.root), before[0])
        self.assertTrue(all(path.read_text() == "preserve me\n" for path in profiles))

    def test_existing_file_and_symlink_are_preserved_before_any_write(self):
        directory = self.folder / "data/bash-completion/completions"
        directory.mkdir(parents=True)
        occupied = directory / "orcas-remote"
        occupied.write_text("unrelated\n")
        with self.assertRaisesRegex(install.InstallError, "Another completion"):
            install.install_completion(self.root, remote=True)
        self.assertFalse((directory / "orcas").exists())
        self.assertEqual(occupied.read_text(), "unrelated\n")
        occupied.unlink()
        occupied.symlink_to(self.folder / "absent")
        with self.assertRaisesRegex(install.InstallError, "Another completion"):
            install.install_completion(self.root, remote=True)
        self.assertTrue(occupied.is_symlink())

    def test_local_install_leaves_remote_completion_untouched(self):
        directory = self.folder / "data/bash-completion/completions"
        directory.mkdir(parents=True)
        (directory / "orcas-remote").write_text("another remote completion\n")
        paths = install.install_completion(self.root)
        self.assertEqual([path.name for path in paths], ["orcas"])
        self.assertEqual((directory / "orcas-remote").read_text(), "another remote completion\n")


if __name__ == "__main__":
    unittest.main()
