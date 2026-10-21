"""Installer recovery, dependency reuse, and failure ordering."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import install


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "third_party/or-tools"
        self.env = {"PATH": os.environ.get("PATH", "")}

    def native_tree(self, version="9.14.6213", missing_flag=None):
        files = ["ortools/sat/cp_model.h", "build/ortools/sat/cp_model.pb.h",
                 "build/_deps/protobuf-src/src/google/protobuf/message.h",
                 "build/_deps/absl-src/absl/base/config.h", "build/lib/libortools.so"]
        for name in files:
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        cache = [f"CMAKE_PROJECT_VERSION:STATIC={version}",
                 "CMAKE_HOME_DIRECTORY:INTERNAL=/another/computer/or-tools"]
        cache += [f"{flag}:BOOL={'OFF' if flag == missing_flag else 'ON'}"
                  for flag in install.NATIVE_FLAGS]
        (self.source / "build/CMakeCache.txt").write_text("\n".join(cache))

    def source_tree(self):
        (self.source / ".git").mkdir(parents=True)
        (self.source / "CMakeLists.txt").touch()

    def test_reuses_archived_build_without_git_or_original_cmake_location(self):
        self.native_tree()
        with patch.object(install, "run") as run:
            install.ensure_native(2, self.env, self.root)
        run.assert_not_called()

    def test_requires_compatible_version_all_backends_and_headers(self):
        self.native_tree(version="9.15.0")
        self.assertFalse(install.native_ready(self.source))
        self.native_tree(missing_flag="USE_GLPK")
        self.assertFalse(install.native_ready(self.source))
        self.native_tree()
        self.assertTrue(install.native_ready(self.source))
        (self.source / "build/ortools/sat/cp_model.pb.h").unlink()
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
            with self.assertRaisesRegex(install.InstallError, "not the pinned"):
                install.ensure_native(2, self.env, self.root)
        self.assertEqual(run.call_count, 1)

    def test_tracked_dependency_edits_are_preserved(self):
        self.source_tree()
        with patch.object(install.shutil, "which", return_value="/usr/bin/cmake"), \
                patch.object(install, "run", side_effect=[install.ORTOOLS_COMMIT, " M Version.txt\n"]) as run:
            with self.assertRaisesRegex(install.InstallError, "tracked edits"):
                install.ensure_native(2, self.env, self.root)
        self.assertEqual(run.call_count, 2)

    def test_fresh_build_pins_source_and_enables_all_adapters(self):
        commands = []

        def execute(command, **kwargs):
            commands.append([str(item) for item in command])
            if command[:2] == ["git", "clone"]:
                self.source_tree()
            if command[:3] == ["git", "rev-parse", "HEAD"]:
                return install.ORTOOLS_COMMIT
            if command[:2] == ["git", "status"]:
                return ""
            if command[:2] == ["cmake", "--build"]:
                self.native_tree()

        with patch.object(install.shutil, "which", return_value="/usr/bin/cmake"), \
                patch.object(install, "run", side_effect=execute):
            install.ensure_native(3, self.env, self.root)
        configure = next(command for command in commands if command[:2] == ["cmake", "-S"])
        for backend in ("USE_COINOR", "USE_GLPK", "USE_HIGHS", "USE_SCIP"):
            self.assertIn(f"-D{backend}=ON", configure)
        self.assertIn("--branch", commands[0])
        self.assertIn(install.ORTOOLS_TAG, commands[0])
        self.assertEqual(commands[-1][-2:], ["--parallel", "3"])

    def test_interrupted_pinned_build_reuses_source(self):
        self.source_tree()
        commands = []

        def execute(command, **kwargs):
            commands.append(command)
            if command[:3] == ["git", "rev-parse", "HEAD"]:
                return install.ORTOOLS_COMMIT
            if command[:2] == ["git", "status"]:
                return ""
            if command[:2] == ["cmake", "--build"]:
                self.native_tree()

        with patch.object(install.shutil, "which", return_value="/usr/bin/cmake"), \
                patch.object(install, "run", side_effect=execute):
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

    def test_demo_is_fresh_copy_and_wrong_optimum_is_failure(self):
        original = self.root / "problems/washer_problem/problem_statement.json"
        original.parent.mkdir(parents=True)
        contents = json.dumps({"simulation_duration": 5, "solution": {"objective": 999}})
        original.write_text(contents)

        def execute(command, **kwargs):
            if command[0] == self.root / "bin/orcas":
                demo = Path(command[1])
                self.assertNotIn("solution", json.loads(demo.read_text()))
                demo.write_text(json.dumps({"solution": {"status": "feasible", "objective": 200}}))

        with patch.object(install, "run", side_effect=execute):
            with self.assertRaisesRegex(install.InstallError, "expected optimum"):
                install.build_and_check(2, Path("python"), self.env, self.root)
        self.assertEqual(original.read_text(), contents)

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

    def test_failure_is_nonzero_and_never_reports_ready(self):
        with patch.object(install, "check_platform", side_effect=install.InstallError("stop")), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            result = install.main([])
        self.assertEqual(result, 1)
        self.assertNotIn("ORCAS is ready", out.getvalue())
        self.assertIn("stop", err.getvalue())


if __name__ == "__main__":
    unittest.main()
