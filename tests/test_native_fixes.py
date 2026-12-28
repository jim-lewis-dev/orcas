"""Native repair ordering, verified reuse, and preservation of unknown files."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import native_fixes


class NativeFixTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.source = Path(self.temporary.name) / "third_party/or-tools"
        self.target, self.library, self.stamp = native_fixes.paths(self.source)
        self.target.parent.mkdir(parents=True)
        self.library.parent.mkdir(parents=True)
        self.original = b"pinned source\n" + native_fixes.PATCH_BEFORE
        self.corrected = b"pinned source\n" + native_fixes.PATCH_AFTER
        self.target.write_bytes(self.original)
        self.library.write_bytes(b"old library")
        (self.source / "CMakeLists.txt").write_text("project(test)\n")
        (self.source / "build/CMakeCache.txt").write_text(
            f"CMAKE_HOME_DIRECTORY:INTERNAL={self.source}\n")
        self.output = io.StringIO()
        for manager in (
                patch.object(native_fixes, "ORIGINAL_SHA256", hashlib.sha256(self.original).hexdigest()),
                patch.object(native_fixes, "PATCHED_SHA256", hashlib.sha256(self.corrected).hexdigest()),
                contextlib.redirect_stdout(self.output)):
            manager.__enter__()
            self.addCleanup(manager.__exit__, None, None, None)
        self.run = Mock(side_effect=self.build)
        self.probe = patch.object(native_fixes.subprocess, "run", return_value=
                                  subprocess.CompletedProcess([], 0, "", ""))
        self.probe_mock = self.probe.start()
        self.addCleanup(self.probe.stop)

    def build(self, command, **kwargs):
        self.assertEqual(self.target.read_bytes(), self.corrected)
        self.assertFalse(native_fixes.fixed_library_ready(self.source))
        self.assertEqual(command[:3], ["cmake", "--build", self.source / "build"])
        self.assertEqual(command[-4:], ["--target", "highs", "--parallel", 2])
        self.library.write_bytes(b"corrected library")

    def ensure(self):
        native_fixes.ensure_highs_fix(self.source, 2, {}, self.run)

    def test_repairs_before_build_and_verifies_before_stamp(self):
        self.ensure()
        self.run.assert_called_once()
        self.probe_mock.assert_called_once()
        self.assertTrue(native_fixes.fixed_library_ready(self.source))
        command = self.probe_mock.call_args.args[0]
        self.assertEqual(command[-2:], ["--verify-library", str(self.library.resolve())])
        self.assertEqual(json.loads(self.stamp.read_text())["library_sha256"],
                         native_fixes.digest(self.library))

    def test_reuse_is_quiet_and_never_rebuilds_or_rechecks_native_model(self):
        self.ensure()
        self.run.reset_mock()
        self.probe_mock.reset_mock()
        self.output.seek(0)
        self.output.truncate()
        self.ensure()
        self.run.assert_not_called()
        self.probe_mock.assert_not_called()
        self.assertEqual(self.output.getvalue(), "")

    def test_library_replacement_invalidates_stamp_even_with_corrected_source(self):
        self.ensure()
        self.library.write_bytes(b"restored old library")
        self.assertFalse(native_fixes.fixed_library_ready(self.source))
        self.ensure()
        self.assertEqual(self.run.call_count, 2)
        self.assertTrue(native_fixes.fixed_library_ready(self.source))

    def test_failed_build_leaves_patch_rerunnable_without_stamp(self):
        self.run.side_effect = subprocess.CalledProcessError(2, ["cmake"])
        with self.assertRaises(subprocess.CalledProcessError):
            self.ensure()
        self.assertEqual(self.target.read_bytes(), self.corrected)
        self.assertFalse(self.stamp.exists())
        self.probe_mock.assert_not_called()
        self.run.side_effect = self.build
        self.ensure()
        self.assertTrue(native_fixes.fixed_library_ready(self.source))

    def test_restored_newer_library_forces_verified_source_recompilation(self):
        native_fixes.prepare_highs_fix(self.source)
        os.utime(self.target, (100, 100))
        os.utime(self.library, (200, 200))

        def rebuilt(command, **kwargs):
            self.assertGreater(self.target.stat().st_mtime_ns, self.library.stat().st_mtime_ns)
            self.build(command, **kwargs)

        self.run.side_effect = rebuilt
        self.ensure()
        self.assertTrue(native_fixes.fixed_library_ready(self.source))

    def test_failed_native_probe_never_marks_build_corrected(self):
        self.probe_mock.return_value = subprocess.CompletedProcess([], 1, "", "bad native answer")
        with self.assertRaisesRegex(native_fixes.NativeFixError, "bad native answer"):
            self.ensure()
        self.assertFalse(self.stamp.exists())

    def test_library_change_during_probe_does_not_get_stamped(self):
        def changed(*args, **kwargs):
            self.library.write_bytes(b"another writer")
            return subprocess.CompletedProcess([], 0, "", "")
        self.probe_mock.side_effect = changed
        with self.assertRaisesRegex(native_fixes.NativeFixError, "changed during verification"):
            self.ensure()
        self.assertFalse(self.stamp.exists())

    def test_second_supported_source_has_distinct_receipt(self):
        source = b"other release\n" + native_fixes.PATCH_BEFORE
        corrected = b"other release\n" + native_fixes.PATCH_AFTER
        self.target.write_bytes(source)
        with patch.object(native_fixes, "ORIGINAL_112", hashlib.sha256(source).hexdigest()), \
                patch.object(native_fixes, "PATCHED_112", hashlib.sha256(corrected).hexdigest()):
            self.assertTrue(native_fixes.prepare_highs_fix(self.source))
            self.assertEqual(self.target.read_bytes(), corrected)
            self.assertFalse(native_fixes.prepare_highs_fix(self.source))
            native_fixes.record_fixed_build(self.source)
            self.assertTrue(native_fixes.fixed_library_ready(self.source))
            self.assertNotEqual(json.loads(self.stamp.read_text())["fix"], native_fixes.FIX)

    def test_unknown_source_is_preserved(self):
        self.target.write_bytes(b"local edits")
        with self.assertRaisesRegex(native_fixes.NativeFixError, "leaving it unchanged"):
            self.ensure()
        self.assertEqual(self.target.read_bytes(), b"local edits")
        self.run.assert_not_called()

    def test_stale_cache_is_rejected_before_patching_source(self):
        (self.source / "build/CMakeCache.txt").write_text(
            "CMAKE_HOME_DIRECTORY:INTERNAL=/different/computer/or-tools\n")
        with self.assertRaisesRegex(native_fixes.NativeFixError, "another location"):
            self.ensure()
        self.assertEqual(self.target.read_bytes(), self.original)
        self.run.assert_not_called()

    def test_corrected_archive_reuses_stamp_without_source_or_local_cache(self):
        self.ensure()
        self.target.unlink()
        (self.source / "CMakeLists.txt").unlink()
        (self.source / "build/CMakeCache.txt").write_text(
            "CMAKE_HOME_DIRECTORY:INTERNAL=/different/computer/or-tools\n")
        self.run.reset_mock()
        self.ensure()
        self.run.assert_not_called()

    def test_uncorrected_archive_is_preserved_with_clear_error(self):
        self.target.unlink()
        with self.assertRaisesRegex(native_fixes.NativeFixError, "no buildable HiGHS source"):
            self.ensure()
        self.assertEqual(self.library.read_bytes(), b"old library")
        self.run.assert_not_called()

    def test_patch_is_idempotent_and_preserves_source_mode(self):
        self.target.chmod(0o640)
        self.assertTrue(native_fixes.prepare_highs_fix(self.source))
        timestamp = self.target.stat().st_mtime_ns
        self.assertFalse(native_fixes.prepare_highs_fix(self.source))
        self.assertEqual(self.target.stat().st_mtime_ns, timestamp)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o640)

    def test_changed_correction_is_rejected_before_writing(self):
        with patch.object(native_fixes, "PATCH_AFTER", b"wrong correction"):
            with self.assertRaisesRegex(native_fixes.NativeFixError, "checksum"):
                native_fixes.prepare_highs_fix(self.source)
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_build_helper_reports_installer_failure_without_a_traceback(self):
        import install
        error_output = io.StringIO()
        with patch.object(native_fixes.sys, "argv", ["native_fixes.py"]), \
                patch.object(install, "default_jobs", return_value=2), \
                patch.object(native_fixes, "ensure_highs_fix", side_effect=
                             install.InstallError("Native compilation failed")), \
                contextlib.redirect_stderr(error_output):
            self.assertEqual(native_fixes.main(), 1)
        self.assertEqual(error_output.getvalue(),
                         "Native dependency check: Native compilation failed\n")


if __name__ == "__main__":
    unittest.main()
