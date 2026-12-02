"""Recover source missing from caches without replacing local edits."""

import contextlib
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import install
import prepare_cp_sat_live as preparation


class LiveSourceInstallTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / "third_party/or-tools/ortools/sat/cp_model_solver.cc"
        self.data = b"reviewed source fixture"
        self.digest = hashlib.sha256(self.data).hexdigest()
        checksum = patch.object(preparation, "SOURCE_SHA256", self.digest)
        checksum.start()
        self.addCleanup(checksum.stop)
        context = contextlib.redirect_stdout(io.StringIO())
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def test_existing_verified_source_needs_no_network(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(self.data)
        with patch.object(preparation.urllib.request, "urlopen") as network:
            self.assertEqual(preparation.ensure_source(self.root), self.path)
        network.assert_not_called()

    def test_missing_source_uses_pinned_commit_and_checksum(self):
        with patch.object(preparation.urllib.request, "urlopen", return_value=io.BytesIO(self.data)) as network:
            preparation.ensure_source(self.root)
        self.assertIn(install.ORTOOLS_COMMIT, network.call_args.args[0])
        self.assertEqual(self.path.read_bytes(), self.data)

    def test_bad_download_is_not_installed(self):
        with patch.object(preparation.urllib.request, "urlopen", return_value=io.BytesIO(b"wrong")):
            with self.assertRaisesRegex(ValueError, "checksum"):
                preparation.ensure_source(self.root)
        self.assertFalse(self.path.exists())

    def test_existing_edits_are_preserved(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b"local edits")
        with patch.object(preparation.urllib.request, "urlopen") as network:
            with self.assertRaisesRegex(ValueError, "not replaced"):
                preparation.ensure_source(self.root)
        self.assertEqual(self.path.read_bytes(), b"local edits")
        network.assert_not_called()


if __name__ == "__main__":
    unittest.main()
