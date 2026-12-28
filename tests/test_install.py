"""Installer recovery, dependency reuse, and failure ordering."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import install
import native_fixes


class InstallTests(unittest.TestCase):
    def setUp(self):
        resolver = patch.object(install, "latest_native_release", return_value=("v9.15", "a"*40))
        self.latest = resolver.start()
        self.addCleanup(resolver.stop)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "third_party/or-tools"
        self.env = {"PATH": os.environ.get("PATH", "")}
        self.console = io.StringIO()
        self.errors = io.StringIO()
        for redirect in (contextlib.redirect_stdout(self.console),
                         contextlib.redirect_stderr(self.errors)):
            redirect.__enter__()
            self.addCleanup(redirect.__exit__, None, None, None)

    def native_tree(self, version="9.14.6213", missing_flag=None):
        files = ["ortools/sat/cp_model.h", "build/ortools/sat/cp_model.pb.h",
                 "build/_deps/protobuf-src/src/google/protobuf/message.h",
                 "build/_deps/absl-src/absl/base/config.h", "build/lib/libortools.so",
                 "build/_deps/glpk-src/src/glpk.h", "build/lib/libGLPK.so",
                 "build/_deps/highs-src/highs/interfaces/highs_c_api.h",
                 "build/_deps/highs-build/HConfig.h", "build/lib/libhighs.so",
                 "build/_deps/cbc-src/Cbc/src/CbcModel.hpp",
                 "build/_deps/clp-src/Clp/src/ClpSimplex.hpp",
                 "build/_deps/clp-src/Clp/src/OsiClp/OsiClpSolverInterface.hpp",
                 "build/_deps/osi-src/Osi/src/Osi/OsiSolverInterface.hpp",
                 "build/_deps/coinutils-src/CoinUtils/src/CoinModel.hpp",
                 "build/lib/libCbcSolver.so", "build/lib/libCbc.so", "build/lib/libClp.so",
                 "build/lib/libOsiClp.so", "build/lib/libOsi.so", "build/lib/libCoinUtils.so",
                 "build/_deps/scip-src/src/scip/scip.h", "build/_deps/scip-build/scip/config.h",
                 "build/lib/libscip.so"]
        for name in files:
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        cache = [f"CMAKE_PROJECT_VERSION:STATIC={version}",
                 "CMAKE_HOME_DIRECTORY:INTERNAL=/another/computer/or-tools"]
        cache += [f"{flag}:BOOL={'OFF' if flag == missing_flag else 'ON'}"
                  for flag in install.NATIVE_FLAGS]
        (self.source / "build/CMakeCache.txt").write_text("\n".join(cache))
        _, library, stamp = native_fixes.paths(self.source)
        stamp.write_text(json.dumps({"fix": native_fixes.FIX,
                                     "source_sha256": native_fixes.PATCHED_SHA256,
                                     "library_sha256": native_fixes.digest(library)}))

    def source_tree(self):
        (self.source / ".git").mkdir(parents=True)
        (self.source / "CMakeLists.txt").touch()

    def test_reuses_archived_build_without_git_or_original_cmake_location(self):
        self.native_tree()
        with patch.object(install, "run") as run:
            install.ensure_native(2, self.env, self.root)
        run.assert_not_called()

    def test_native_repair_failure_uses_the_installer_error_path(self):
        self.native_tree()
        with patch.object(native_fixes, "ensure_highs_fix", side_effect=
                          native_fixes.NativeFixError("Unknown dependency source")):
            with self.assertRaisesRegex(install.InstallError, "Unknown dependency source"):
                install.ensure_native(2, self.env, self.root)

    def test_requires_compatible_version_all_backends_and_headers(self):
        self.native_tree(version="8.15.0")
        self.assertFalse(install.native_ready(self.source))
        for flag in ("USE_GLPK", "USE_GUROBI", "BUILD_MATH_OPT"):
            with self.subTest(flag=flag):
                self.native_tree(missing_flag=flag)
                self.assertFalse(install.native_ready(self.source))
        self.native_tree()
        self.assertTrue(install.native_ready(self.source))
        for name in ("build/ortools/sat/cp_model.pb.h",
                     "build/_deps/glpk-src/src/glpk.h", "build/lib/libGLPK.so",
                     "build/_deps/highs-src/highs/interfaces/highs_c_api.h",
                     "build/_deps/highs-build/HConfig.h", "build/lib/libhighs.so",
                     "build/_deps/cbc-src/Cbc/src/CbcModel.hpp",
                     "build/_deps/clp-src/Clp/src/ClpSimplex.hpp",
                     "build/_deps/clp-src/Clp/src/OsiClp/OsiClpSolverInterface.hpp",
                     "build/_deps/osi-src/Osi/src/Osi/OsiSolverInterface.hpp",
                     "build/_deps/coinutils-src/CoinUtils/src/CoinModel.hpp",
                     "build/lib/libCbcSolver.so", "build/lib/libCbc.so", "build/lib/libClp.so",
                     "build/lib/libOsiClp.so", "build/lib/libOsi.so", "build/lib/libCoinUtils.so",
                     "build/_deps/scip-src/src/scip/scip.h", "build/_deps/scip-build/scip/config.h",
                     "build/lib/libscip.so"):
            with self.subTest(missing=name):
                self.native_tree()
                (self.source / name).unlink()
                self.assertFalse(install.native_ready(self.source))

    def test_incomplete_archive_is_preserved(self):
        self.source.mkdir(parents=True)
        marker = self.source / "keep.txt"
        marker.write_text("keep")
        with patch.object(install.shutil, "which", return_value="/usr/bin/cmake"), \
                patch.object(install, "run") as run:
            with self.assertRaisesRegex(install.InstallError, "not replaced"):
                install.ensure_native(2, self.env, self.root)
        self.assertEqual(marker.read_text(), "keep")
        run.assert_not_called()

    def test_wrong_revision_is_not_checked_out_over(self):
        self.source_tree()
        with patch.object(install.shutil, "which", return_value="/usr/bin/cmake"), \
                patch.object(install, "run", return_value="other-revision\n") as run:
            with self.assertRaisesRegex(install.InstallError, "differs from"):
                install.ensure_native(2, self.env, self.root)
        self.assertEqual(run.call_count, 1)

    def test_tracked_dependency_edits_are_preserved(self):
        self.source_tree()
        with patch.object(install.shutil, "which", return_value="/usr/bin/cmake"), \
                patch.object(install, "run", side_effect=["a"*40, " M Version.txt\n"]) as run:
            with self.assertRaisesRegex(install.InstallError, "tracked edits"):
                install.ensure_native(2, self.env, self.root)
        self.assertEqual(run.call_count, 2)

    def test_fresh_build_verifies_release_and_enables_all_adapters(self):
        commands = []

        def execute(command, **kwargs):
            commands.append([str(item) for item in command])
            if command[:2] == ["git", "clone"]:
                self.source_tree()
            if command[:3] == ["git", "rev-parse", "HEAD"]:
                return "a"*40
            if command[:2] == ["git", "status"]:
                return ""
            if command[:2] == ["cmake", "--build"]:
                self.native_tree(version="9.15.1234")

        with patch.object(install.shutil, "which", return_value="/usr/bin/cmake"), \
                patch.object(install, "run", side_effect=execute), \
                patch.object(native_fixes, "prepare_highs_fix") as prepare, \
                patch.object(native_fixes, "record_fixed_build") as verify:
            install.ensure_native(3, self.env, self.root)
        prepare.assert_called_once_with(self.source)
        verify.assert_called_once_with(self.source)
        configure = next(command for command in commands if command[:2] == ["cmake", "-S"])
        for backend in ("USE_COINOR", "USE_GLPK", "USE_HIGHS", "USE_SCIP"):
            self.assertIn(f"-D{backend}=ON", configure)
        # Disabling these leaves unresolved Gurobi loader symbols in v9.14.
        self.assertIn("-DUSE_GUROBI=ON", configure)
        self.assertIn("-DBUILD_MATH_OPT=ON", configure)
        self.assertIn("--branch", commands[0])
        self.assertIn("v9.15", commands[0])
        self.assertEqual(commands[-1][-2:], ["--parallel", "3"])

    def test_interrupted_current_build_reuses_source(self):
        self.source_tree()
        commands = []

        def execute(command, **kwargs):
            commands.append(command)
            if command[:3] == ["git", "rev-parse", "HEAD"]:
                return "a"*40
            if command[:2] == ["git", "status"]:
                return ""
            if command[:2] == ["cmake", "--build"]:
                self.native_tree(version="9.15.1234")

        with patch.object(install.shutil, "which", return_value="/usr/bin/cmake"), \
                patch.object(install, "run", side_effect=execute), \
                patch.object(native_fixes, "prepare_highs_fix"), \
                patch.object(native_fixes, "record_fixed_build"):
            install.ensure_native(1, self.env, self.root)
        self.assertFalse(any(command[:2] == ["git", "clone"] for command in commands))

    def test_no_system_packages_never_invokes_package_manager(self):
        with patch.object(install.shutil, "which", return_value="present"), \
                patch.object(install, "missing_packages") as packages, \
                patch.object(install, "run") as run:
            install.ensure_prerequisites(True)
        packages.assert_not_called()
        run.assert_not_called()

    def test_failed_tests_do_not_replace_existing_demo(self):
        demo = self.root / "build/demo/washer.json"
        demo.parent.mkdir(parents=True)
        demo.write_text("existing demo")
        with patch.object(install, "run", side_effect=subprocess.CalledProcessError(2, ["make"])):
            with self.assertRaises(subprocess.CalledProcessError):
                install.build_and_check(2, Path("python"), self.env, self.root)
        self.assertEqual(demo.read_text(), "existing demo")

    def test_demo_compiles_echo_and_wrong_optimum_is_failure(self):
        original = self.root / "problems/washer_problem/problem_statement.echo"
        original.parent.mkdir(parents=True)
        contents = 'simulation duration 5\n'
        original.write_text(contents)

        def execute(command, **kwargs):
            if command[0] == self.root / "bin/echo":
                self.assertEqual(command[1], original)
                Path(command[-1]).write_text(json.dumps({"simulation_duration": 5}))
            if command[0] == self.root / "bin/orcas":
                demo = Path(command[1])
                self.assertNotIn("solution", json.loads(demo.read_text()))
                demo.write_text(json.dumps({"solution": {"status": "feasible", "objective": 200}}))

        with patch.object(install, "run", side_effect=execute):
            with self.assertRaisesRegex(install.InstallError, "expected optimum"):
                install.build_and_check(2, Path("python"), self.env, self.root)
        self.assertEqual(original.read_text(), contents)

    def test_demo_compile_failure_does_not_run_solver_or_report_ready(self):
        commands = []

        def execute(command, **kwargs):
            commands.append(command)
            if command[0] == self.root / "bin/echo":
                raise subprocess.CalledProcessError(1, command)

        with patch.object(install, "run", side_effect=execute), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(subprocess.CalledProcessError):
                install.build_and_check(2, Path("python"), self.env, self.root)
        self.assertNotIn("ORCAS is ready", output.getvalue())
        self.assertFalse(any(command[0] == self.root / "bin/orcas" for command in commands))

    def test_existing_non_venv_directory_is_not_modified(self):
        venv = self.root / ".venv"
        venv.mkdir()
        marker = venv / "keep"
        marker.write_text("keep")
        with patch.object(install, "run") as run:
            with self.assertRaisesRegex(install.InstallError, "not a Python virtual environment"):
                install.ensure_python(self.root)
        run.assert_not_called()
        self.assertEqual(marker.read_text(), "keep")

    def test_fresh_python_environment_is_local_by_default(self):
        commands = []
        venv = self.root / ".venv"
        python = venv / "bin/python"

        def execute(command, **kwargs):
            commands.append(command)
            self.assertEqual(kwargs["cwd"], self.root)
            if command[:3] == [sys.executable, "-m", "venv"]:
                python.parent.mkdir(parents=True)
                python.touch()
                (venv / "pyvenv.cfg").write_text("home = test\n")

        with patch.object(install, "run", side_effect=execute), \
                patch.dict(os.environ, {"PATH": "/original/bin", "MPLBACKEND": "TkAgg"}):
            actual_python, env = install.ensure_python(self.root)
            self.assertEqual(os.environ["MPLBACKEND"], "TkAgg")
        self.assertEqual(actual_python, python)
        self.assertEqual(commands[0], [sys.executable, "-m", "venv", venv])
        installs = [command for command in commands if command[1:4] == ["-m", "pip", "install"]]
        self.assertEqual(len(installs), 1)
        self.assertEqual(installs[0][-2:], ["-r", self.root / "requirements.txt"])
        self.assertNotIn(self.root / "requirements-remote.txt", installs[0])
        self.assertEqual(commands[-1][:2], [python, "-c"])
        self.assertIn("import matplotlib", commands[-1][2])
        self.assertNotIn("agent_messenger", commands[-1][2])
        self.assertNotIn("nats_transport", commands[-1][2])
        self.assertEqual(env["PATH"], str(venv / "bin") + os.pathsep + "/original/bin")
        self.assertEqual(env["MPLBACKEND"], "Agg")

    def test_existing_python_environment_is_reused_for_remote_dependency_upgrade(self):
        venv = self.root / ".venv"
        python = venv / "bin/python"
        python.parent.mkdir(parents=True)
        python.write_text("existing interpreter")
        (venv / "pyvenv.cfg").write_text("existing environment")
        with patch.object(install, "run") as run:
            actual_python, _env = install.ensure_python(self.root, remote=True)
        self.assertEqual(actual_python, python)
        self.assertEqual(run.call_count, 5)
        self.assertTrue(all(call.args[0][0] == python for call in run.call_args_list))
        self.assertEqual(run.call_args_list[0].args[0][-2:], ["-r", self.root / "requirements.txt"])
        self.assertNotIn("--force-reinstall", run.call_args_list[0].args[0])
        self.assertIn("--upgrade", run.call_args_list[0].args[0])
        self.assertIn("--force-reinstall", run.call_args_list[2].args[0])
        self.assertEqual(run.call_args_list[3].args[0], [python, "-m", "pip", "check"])
        self.assertEqual(run.call_args_list[2].args[0][-2:], ["-r", self.root / "requirements-remote.txt"])
        self.assertIn("from agent_messenger import AgentMessenger", run.call_args_list[-1].args[0][2])
        self.assertIn("from nats_transport import NatsTransport", run.call_args_list[-1].args[0][2])
        self.assertEqual(python.read_text(), "existing interpreter")
        self.assertEqual((venv / "pyvenv.cfg").read_text(), "existing environment")

    @staticmethod
    def receipt(repo, revision="a" * 40):
        return {"url": f"https://github.com/jim-lewis-dev/{repo}.git",
                "vcs_info": {"vcs": "git", "commit_id": revision}}

    def test_remote_install_reports_actual_revisions_even_for_identical_versions(self):
        messenger = Mock(version="1")
        messenger.read_text.return_value = json.dumps(self.receipt("agent_messenger"))
        transport = Mock(version="1")
        with patch.object(install.metadata, "distribution", side_effect=lambda name:
                          {"agent-messenger": messenger, "nats-transport-wrapper": transport}[name]), \
                patch.object(install.metadata, "version", return_value="2.17.0"):
            for commit in ("1" * 40, "2" * 40):
                transport.read_text.return_value = json.dumps(self.receipt("nats_transport", commit))
                install.verify_remote_install()
                self.assertIn(commit, self.console.getvalue())
            self.assertIn("nats-py 2.17.0", self.console.getvalue())
            transport.read_text.return_value = json.dumps(self.receipt("wrong"))
            with self.assertRaises(install.InstallError):
                install.verify_remote_install()

    def test_bad_or_pinned_remote_receipts_fail_verification(self):
        pinned = self.receipt("agent_messenger")
        pinned["vcs_info"]["requested_revision"] = "f" * 40
        package = Mock()
        with patch.object(install.metadata, "distribution", return_value=package):
            for receipt in (None, "{", "[]", "null", '{"vcs_info": null}', '{"vcs_info": []}',
                            json.dumps(pinned), json.dumps(self.receipt("agent_messenger", "bad")),
                            json.dumps(self.receipt("agent_messenger", None)), json.dumps(self.receipt("wrong"))):
                with self.subTest(receipt=receipt), self.assertRaises(install.InstallError):
                    package.read_text.return_value = receipt
                    install.verify_remote_install()
            package.read_text.side_effect = OSError("unreadable receipt")
            with self.assertRaises(install.InstallError):
                install.verify_remote_install()
        with patch.object(install.metadata, "distribution",
                          side_effect=install.metadata.PackageNotFoundError("agent-messenger")):
            with self.assertRaises(install.metadata.PackageNotFoundError):
                install.verify_remote_install()

    def test_remote_refresh_includes_same_version_revisions_and_verifies_features(self):
        with patch.object(install, "run") as run:
            install.ensure_remote_python(self.root, Path("python"))
        refresh, check, verify = [call.args[0] for call in run.call_args_list]
        self.assertIn("--upgrade", refresh)
        self.assertIn("--force-reinstall", refresh)
        self.assertEqual(check[1:], ["-m", "pip", "check"])
        self.assertIn("NatsTransport.is_connected", verify[2])
        self.assertIn("NatsTransport.publish_live", verify[2])
        self.assertIn("verify_remote_install()", verify[2])

    def test_remote_install_stops_on_failed_resolution(self):
        with patch.object(install, "run", side_effect=OSError("pip failed")) as run:
            with self.assertRaisesRegex(OSError, "pip failed"):
                install.ensure_remote_python(self.root, Path("python"))
        run.assert_called_once()

    def test_source_preflight_requires_remote_files_before_installation(self):
        actual_is_file = Path.is_file
        for name in ("requirements-remote.txt", "remote.py", "remote_worker.py", "remote_config.py"):
            with self.subTest(name=name), \
                    patch.object(Path, "is_file", autospec=True,
                                 side_effect=lambda path: path != install.ROOT / name and actual_is_file(path)):
                with self.assertRaisesRegex(install.InstallError, "Missing required files") as error:
                    install.require_source_tree(install.ROOT)
                self.assertIn(name, str(error.exception))

    def installed_commands(self):
        (self.root / "completions").mkdir(exist_ok=True)
        (self.root / "completions/orcas.bash").write_text("# completion fixture\n")
        (self.root / "completion.py").write_text("# completion fixture\n")
        venv = self.root / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("home = test\n")
        (venv / "bin/python").symlink_to(sys.executable)
        (self.root / "remote.py").write_text("import os, sys\nprint(os.getcwd(), *sys.argv[1:])\n")
        native = self.root / "bin/orcas"
        native.parent.mkdir()
        native.write_text("#!/bin/sh\nexit 0\n")
        native.chmod(0o755)

    def test_remote_only_installs_links_and_selects_worker_without_native_build(self):
        import remote_config

        self.installed_commands()
        home = self.root / "home"
        home.mkdir()
        environment = {"HOME": str(home), "PATH": os.defpath}
        args = ["--remote-only", "--install-command", "--remote-server", "nats://broker.example:4222",
                "--remote-worker", "worker-1"]
        with patch.dict(os.environ, environment, clear=True), patch.object(install, "ROOT", self.root), \
                patch.object(install, "check_platform"), patch.object(install, "build_resources") as build, \
                patch.object(install, "run") as run, \
                patch("builtins.input", side_effect=AssertionError("interactive prompt")):
            self.assertEqual(install.main(args), 0)
            self.assertEqual(install.main(["--remote-only", "--install-command"]), 0)
            build.assert_not_called()
            self.assertEqual(run.call_count, 6)
            installs = [call.args[0] for call in run.call_args_list
                        if call.args[0][1:4] == ["-m", "pip", "install"]]
            self.assertEqual(len(installs), 2)
            self.assertTrue(all(command[-2:] == ["-r", self.root / "requirements-remote.txt"]
                                for command in installs))
            self.assertEqual(remote_config.resolve_remote(), ("nats://broker.example:4222", "worker-1"))
            command = home / ".local/bin/orcas-remote"
            self.assertEqual(command.resolve(), self.root / ".venv/bin/orcas-remote")
            self.assertEqual((command.parent / "orcas").resolve(), self.root / "bin/orcas")
            result = subprocess.run([str(command), "status", "two words"], cwd=home,
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), f"{home} status two words")

    def test_occupied_link_does_not_create_the_other_link(self):
        self.installed_commands()
        home = self.root / "home"
        local = home / ".local/bin"
        local.mkdir(parents=True)
        other = local / "orcas-remote"
        other.write_text("owned by another project\n")
        with patch.dict(os.environ, {"HOME": str(home)}, clear=True):
            launcher = install.install_remote_launcher(self.root)
            with self.assertRaisesRegex(install.InstallError, "Another command already exists"):
                install.install_command_links(self.root, launcher)
            self.assertEqual(other.read_text(), "owned by another project\n")
            self.assertFalse((local / "orcas").is_symlink())
            launcher.write_text("existing custom launcher")
            with self.assertRaisesRegex(install.InstallError, "Another command already exists"):
                install.install_remote_launcher(self.root)
            self.assertEqual(launcher.read_text(), "existing custom launcher")

    def test_local_command_link_leaves_remote_commands_untouched(self):
        self.installed_commands()
        home = self.root / "home"
        local = home / ".local/bin"
        local.mkdir(parents=True)
        remote = local / "orcas-remote"
        remote.write_text("another remote installation\n")
        with patch.dict(os.environ, {"HOME": str(home)}, clear=True):
            install.install_command_links(self.root)
        self.assertEqual((local / "orcas").resolve(), self.root / "bin/orcas")
        self.assertEqual(remote.read_text(), "another remote installation\n")
        self.assertFalse((self.root / ".venv/bin/orcas-remote").exists())

    def test_remote_only_requires_an_installed_native_project_before_pip(self):
        with patch.object(install, "ROOT", self.root), patch.object(install, "check_platform"), \
                patch.object(install, "run") as run:
            self.assertEqual(install.main(["--remote-only"]), 1)
        run.assert_not_called()

    def test_remote_configuration_requires_explicit_remote_installation(self):
        for args in (["--remote-server", "nats://broker.example:4222"], ["--remote-worker", "worker-1"]):
            with self.subTest(args=args), patch.object(install, "check_platform") as check, \
                    self.assertRaises(SystemExit) as failure:
                install.main(args)
            self.assertEqual(failure.exception.code, 2)
            check.assert_not_called()

    def test_full_install_prompt_is_optional_only_on_first_interactive_install(self):
        import remote_config
        from argparse import Namespace

        self.installed_commands()
        home = self.root / "home"
        home.mkdir()
        args = Namespace(remote_server=None, remote_worker=None, remote_only=False, install_command=False)
        with patch.dict(os.environ, {"HOME": str(home)}, clear=True), \
                patch("sys.stdin.isatty", return_value=True), patch("sys.stdout.isatty", return_value=True):
            with patch("builtins.input", side_effect=["y", "nats://example:4222", "worker-2", "n", "n"]) as ask:
                install.setup_remote(self.root, args, first_install=True)
                self.assertEqual(ask.call_count, 5)
            self.assertEqual(remote_config.resolve_remote(), ("nats://example:4222", "worker-2"))
            with patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
                install.setup_remote(self.root, args, first_install=False)
                with patch.dict(os.environ, {"CI": "1"}):
                    install.setup_remote(self.root, args, first_install=True)
                with patch("sys.stdin.isatty", return_value=False):
                    install.setup_remote(self.root, args, first_install=True)
            self.assertFalse((home / ".local/bin/orcas").exists())
            self.assertEqual(remote_config.resolve_remote(), ("nats://example:4222", "worker-2"))

    def test_first_remote_setup_offers_service_even_with_explicit_client_settings(self):
        from argparse import Namespace

        self.installed_commands()
        args = Namespace(remote_server="nats://example:4222", remote_worker="client-target",
                         remote_only=False, install_command=True)
        with patch.dict(os.environ, {"HOME": str(self.root / "home")}, clear=True), \
                patch("sys.stdin.isatty", return_value=True), patch("sys.stdout.isatty", return_value=True), \
                patch.object(install, "install_worker_service") as service, \
                patch("builtins.input", side_effect=["yes", "this-machine"]):
            install.setup_remote(self.root, args, first_install=True)
        service.assert_called_once_with(self.root, "this-machine", "nats://example:4222",
                                        environment_file=None, no_system_packages=False)

    def test_refused_worker_migration_does_not_change_saved_broker_or_client(self):
        from argparse import Namespace
        import remote_config

        self.installed_commands()
        args = Namespace(remote_server="nats://replacement:4222", remote_worker="replacement-client",
                         remote_only=True, install_command=False, worker_service="this-machine")
        with patch.dict(os.environ, {"HOME": str(self.root / "home")}, clear=True):
            path = remote_config.save_remote("nats://original:4222", "original-client")
            before = path.read_bytes()
            with patch.object(install, "install_worker_service", side_effect=install.InstallError("worker is running")), \
                    self.assertRaisesRegex(install.InstallError, "worker is running"):
                install.setup_remote(self.root, args)
            self.assertEqual(path.read_bytes(), before)

    def test_invalid_client_worker_is_rejected_before_installing_service(self):
        from argparse import Namespace

        args = Namespace(remote_server="nats://example:4222", remote_worker="bad.name",
                         remote_only=True, install_command=False, worker_service="this-machine")
        with patch.object(install, "install_remote_launcher") as launcher, \
                patch.object(install, "install_worker_service") as service, \
                self.assertRaisesRegex(install.InstallError, "Worker names"):
            install.setup_remote(self.root, args)
        launcher.assert_not_called()
        service.assert_not_called()

    def test_service_options_require_explicit_remote_mode_and_service_name(self):
        for args in (["--worker-service", "machine"], ["--worker-service-env-file", "/private/env"],
                     ["--remote", "--worker-service-env-file", "/private/env"]):
            with self.subTest(args=args), patch.object(install, "check_platform") as check, \
                    self.assertRaises(SystemExit) as failure:
                install.main(args)
            self.assertEqual(failure.exception.code, 2)
            check.assert_not_called()

    def test_failure_is_nonzero_and_never_reports_ready(self):
        with patch.object(install, "check_platform", side_effect=install.InstallError("stop")), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            result = install.main([])
        self.assertEqual(result, 1)
        self.assertNotIn("ORCAS is ready", out.getvalue())
        self.assertIn("stop", err.getvalue())

    def test_partial_source_tree_stops_before_mutation_with_full_extraction_steps(self):
        partial = self.root / "partial"
        partial.mkdir()
        script = partial / "install.py"
        script.write_bytes(Path(install.__file__).read_bytes())
        script.chmod(0o755)
        (partial / "my-model.json").write_text('{"keep":"my authored model"}\n')
        home = self.root / "home"
        home.mkdir()
        before = {p.relative_to(partial): (p.read_bytes(), p.stat().st_mode)
                  for p in partial.rglob("*") if p.is_file()}
        result = subprocess.run([str(script)], cwd=self.root, capture_output=True,
                                text=True, timeout=10,
                                env=dict(os.environ, HOME=str(home)))
        self.assertEqual(result.returncode, 1)
        self.assertIn("Missing required files:", result.stderr)
        self.assertIn("source/main.cpp", result.stderr)
        self.assertIn("Makefile", result.stderr)
        self.assertIn("COMPLETE ORCAS-source.tar.gz", result.stderr)
        self.assertIn("that file is not currently there", result.stderr)
        self.assertIn('tar -xzf "$HOME/Downloads/ORCAS-source.tar.gz" -C "$HOME/projects"',
                      result.stderr)
        self.assertIn("Nothing needs to be deleted", result.stderr)
        self.assertNotIn("ORCAS is ready", result.stdout)
        after = {p.relative_to(partial): (p.read_bytes(), p.stat().st_mode)
                 for p in partial.rglob("*") if p.is_file()}
        self.assertEqual(after, before)
        self.assertFalse((partial / "build").exists())
        self.assertFalse((partial / ".venv").exists())
        self.assertFalse((partial / "third_party").exists())

    def test_partial_tree_with_downloaded_archive_points_to_extraction(self):
        archive = self.root / "Downloads/ORCAS-source.tar.gz"
        archive.parent.mkdir()
        archive.write_bytes(b"download already present")
        with patch.object(install.Path, "home", return_value=self.root):
            with self.assertRaises(install.InstallError) as caught:
                install.require_source_tree(self.root)
        self.assertIn("Use the complete source archive in ~/Downloads", str(caught.exception))
        self.assertNotIn("not currently there", str(caught.exception))
        self.assertEqual(archive.read_bytes(), b"download already present")

    def test_complete_project_passes_source_preflight(self):
        install.require_source_tree(install.ROOT)

    def test_auto_jobs_balances_cpu_memory_and_unknown_memory(self):
        for cpus, memory_gib, expected in ((1, 64, 1), (16, 32, 10),
                                           (8, 16, 5), (64, 8, 2),
                                           (8, 3, 1), (8, 0, 1),
                                           (64, None, 2), (1, None, 1)):
            with self.subTest(cpus=cpus, memory_gib=memory_gib):
                memory = memory_gib * install.GIB if memory_gib is not None else None
                jobs = install.default_jobs((cpus, memory))
                self.assertEqual(jobs, expected)
                self.assertLessEqual(jobs, cpus)

    def test_affinity_and_enclosing_cgroup_limits_prevent_host_overallocation(self):
        files = {
            "/proc/meminfo": "MemAvailable: 67108864 kB\n",
            "/proc/self/cgroup": "0::/restricted/session\n",
            "/sys/fs/cgroup/cpu.max": "max 100000\n",
            "/sys/fs/cgroup/restricted/cpu.max": "200000 100000\n",
            "/sys/fs/cgroup/restricted/memory.max": str(8 * install.GIB),
            "/sys/fs/cgroup/restricted/memory.current": str(2 * install.GIB),
            "/sys/fs/cgroup/restricted/memory.stat": f"inactive_file {install.GIB}\n",
        }
        with patch.object(install, "read_system_file", side_effect=lambda p: files.get(str(p), "")), \
                patch.object(install.os, "cpu_count", return_value=32), \
                patch.object(install.os, "sched_getaffinity", return_value=set(range(8))):
            resources = install.build_resources()
        self.assertEqual(resources, (2, 7 * install.GIB))
        self.assertEqual(install.default_jobs(resources), 2)

    def test_affinity_is_used_when_no_cgroup_limits_exist(self):
        with patch.object(install, "read_system_file", return_value=""), \
                patch.object(install.os, "cpu_count", return_value=32), \
                patch.object(install.os, "sched_getaffinity", return_value={0, 1, 2}):
            self.assertEqual(install.build_resources(), (3, None))

    def test_missing_or_malformed_resource_information_is_conservative(self):
        files = {
            "/proc/self/cgroup": "0::/../../outside\n",
            "/sys/fs/cgroup/cpu.max": "100000 0\n",
            "/sys/fs/cgroup/memory.max": "not-a-number",
            "/sys/fs/cgroup/memory.current": "bad",
        }
        with patch.object(install, "read_system_file", side_effect=lambda p: files.get(str(p), "")), \
                patch.object(install.os, "cpu_count", return_value=None), \
                patch.object(install.os, "sched_getaffinity", side_effect=OSError):
            self.assertEqual(install.build_resources(), (1, None))
            self.assertEqual(install.cgroup_directories(), [Path("/sys/fs/cgroup")])
            self.assertEqual(install.default_jobs(), 1)

    def test_explicit_jobs_override_and_log_are_passed_through(self):
        for argv, expected, verbose in (([], 5, False), (["--jobs", "7", "--verbose"], 7, True),
                                         (["--remote"], 5, False)):
            with self.subTest(argv=argv), \
                    patch.object(install, "ROOT", self.root), \
                    patch.object(install, "check_platform"), \
                    patch.object(install, "build_resources", return_value=(8, 16 * install.GIB)), \
                    patch.object(install, "ensure_prerequisites"), \
                    patch.object(install, "ensure_python", return_value=(Path("python"), self.env)) as python, \
                    patch.object(install, "ensure_native") as native, \
                    patch.object(install, "build_and_check") as build, \
                    patch.object(install, "setup_remote") as remote_setup, \
                    patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
                self.assertEqual(install.main(argv), 0)
            python.assert_called_once_with(remote="--remote" in argv)
            if "--remote" in argv:
                remote_setup.assert_called_once()
            else:
                remote_setup.assert_not_called()
            log = self.root / "build/install.log"
            native.assert_called_once_with(expected, self.env, log_path=log, verbose=verbose)
            build.assert_called_once_with(expected, Path("python"), self.env, log_path=log)
            self.assertIn(f"{expected} compile job(s)", log.read_text())

    def test_ready_waits_for_requested_command_or_remote_setup(self):
        cases = ((["--install-command"], "install_command_links"),
                 (["--remote"], "setup_remote"))
        for argv, setup_name in cases:
            for fail in (False, True):
                with self.subTest(argv=argv, fail=fail):
                    self.console.seek(0)
                    self.console.truncate()

                    def finish_setup(*args, **kwargs):
                        self.assertNotIn("ORCAS is ready", self.console.getvalue())
                        if fail:
                            raise install.InstallError("Requested setup failed")
                        print("Requested setup complete")

                    with patch.object(install, "ROOT", self.root), \
                            patch.object(install, "check_platform"), \
                            patch.object(install, "build_resources", return_value=(2, 8 * install.GIB)), \
                            patch.object(install, "ensure_prerequisites"), \
                            patch.object(install, "ensure_python", return_value=(Path("python"), self.env)), \
                            patch.object(install, "ensure_native"), \
                            patch.object(install, "run"), \
                            patch.object(install, "solve_demo", return_value=self.root / "build/demo/washer.json"), \
                            patch.object(install, setup_name, side_effect=finish_setup):
                        self.assertEqual(install.main(argv), 1 if fail else 0)
                    printed = self.console.getvalue()
                    self.assertIn("Saved demonstration:", printed)
                    if fail:
                        self.assertNotIn("ORCAS is ready", printed)
                    else:
                        self.assertLess(printed.index("Requested setup complete"),
                                        printed.index("ORCAS is ready"))

    def test_remote_only_ready_waits_for_setup_and_does_not_claim_full_checks(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                self.console.seek(0)
                self.console.truncate()

                def finish_setup(*args, **kwargs):
                    self.assertNotIn("Remote support is ready", self.console.getvalue())
                    if fail:
                        raise install.InstallError("Worker setup failed")

                with patch.object(install, "ROOT", self.root), \
                        patch.object(install, "check_platform"), \
                        patch.object(install, "install_remote_dependencies"), \
                        patch.object(install, "setup_remote", side_effect=finish_setup):
                    self.assertEqual(install.main(["--remote-only"]), 1 if fail else 0)
                printed = self.console.getvalue()
                self.assertNotIn("ORCAS is ready", printed)
                self.assertNotIn("All checks passed", printed)
                self.assertEqual("Remote support is ready" in printed, not fail)

    def test_quiet_build_keeps_warnings_in_log_and_reports_live_progress(self):
        log = self.root / "build/install.log"
        code = "import time; print('dependency warning: example', flush=True); time.sleep(.12); print('done')"
        with patch.object(install, "BUILD_PROGRESS_SECONDS", 0.02):
            install.run([sys.executable, "-u", "-c", code], cwd=self.root,
                        log_path=log, label="Compiling dependencies")
        self.assertIn("dependency warning: example\ndone\n", log.read_text())
        self.assertNotIn("dependency warning: example", self.console.getvalue())
        self.assertIn("1 warning line(s)", self.console.getvalue())
        self.assertIn("working,", self.console.getvalue())
        self.assertIn("finished", self.console.getvalue())

    def test_verbose_output_is_also_saved_and_multiple_commands_append(self):
        log = self.root / "build/install.log"
        for message in ("first output", "second output"):
            install.run([sys.executable, "-c", f"print({message!r})"], cwd=self.root,
                        log_path=log, verbose=True)
            self.assertIn(message, self.console.getvalue())
        self.assertIn("first output\n", log.read_text())
        self.assertIn("second output\n", log.read_text())

    def test_cmake_percentage_is_shown_without_compiler_line_noise(self):
        command = self.root / "cmake"
        command.write_text(f"#!{sys.executable}\nimport time\n"
                           "print('[ 25%] Building CXX object example.cc.o', flush=True)\n"
                           "time.sleep(.12)\nprint('[100%] Built target example')\n")
        command.chmod(0o755)
        env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ.get("PATH", ""))
        with patch.object(install, "BUILD_PROGRESS_SECONDS", 0.02):
            install.run(["cmake", "--build", str(self.root)], cwd=self.root, env=env,
                        log_path=self.root / "build/install.log", label="Compiling dependencies")
        self.assertIn("25% working", self.console.getvalue())
        self.assertNotIn("example.cc.o", self.console.getvalue())

    def test_build_failure_preserves_full_output_and_displays_error(self):
        log = self.root / "build/install.log"
        code = "import sys; print('compiler error: missing header', file=sys.stderr); sys.exit(7)"
        with self.assertRaisesRegex(install.InstallError, r"exit 7.*install\.log"):
            install.run([sys.executable, "-c", code], cwd=self.root, log_path=log)
        self.assertIn("compiler error: missing header", log.read_text())
        self.assertIn("compiler error: missing header", self.errors.getvalue())
        self.assertNotIn("finished", self.console.getvalue())

    def test_interrupt_stops_the_build_process(self):
        processes = []
        real_popen = subprocess.Popen

        def start(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process

        with patch.object(install.subprocess, "Popen", side_effect=start), \
                patch.object(install.time, "monotonic", side_effect=[0, KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                install.run([sys.executable, "-c", "import time; time.sleep(30)"],
                            cwd=self.root, log_path=self.root / "build/install.log")
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].poll())


class StableSelection(unittest.TestCase):
    def test_reject_preview_and_check_tag_identity(self):
        official = dict(tag_name="v9.15", draft=False, prerelease=False)
        ref = {"object":{"type":"commit","sha":"a"*40}}
        for candidate in [dict(official, draft=True), dict(official, prerelease=True),
                          dict(official, tag_name="v9.16rc1"), official]:
            responses = [contextlib.closing(io.BytesIO(json.dumps(row).encode())) for row in (candidate,ref)]
            with patch.object(install.urllib.request,"urlopen",side_effect=responses):
                if candidate == official:
                    self.assertEqual(install.latest_native_release(), ("v9.15","a"*40))
                else:
                    with self.assertRaises(install.InstallError):
                        install.latest_native_release()

if __name__ == "__main__":
    unittest.main()
