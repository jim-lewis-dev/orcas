"""Lifecycle and wire-size boundaries for large remote documents."""

import json
from pathlib import Path
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from remote_transfer import MARKER, WorkerDocuments, decode, encode, fits


class RemoteTransferTests(unittest.TestCase):
    def setUp(self):
        self.worker = WorkerDocuments(SimpleNamespace(max_payload=8192), "worker", "a" * 32)
        self.addCleanup(self.worker.close)
        self.handle = Mock(return_value={"ok": True, "instance": self.worker.instance})
        self.offer = {"subject": "orcas.files." + "a" * 32}
        self.peer = "client"

    def call(self, message, peer=None):
        return decode(self.worker.reply(peer or self.peer, message, self.handle))

    def test_slow_upload_leaves_controls_responsive_and_runs_once_after_verification(self):
        started, finish = Event(), Event()

        def receive(_offer, _folder, stopped):
            started.set()
            if not finish.wait(4) or stopped.is_set():
                raise ValueError("Interrupted transfer")
            return encode({"op": "submit"})

        with patch.object(self.worker.files, "receive", side_effect=receive):
            staged = self.call({MARKER: "stage", "offer": self.offer})
            self.assertTrue(started.wait(2))
            use = {MARKER: "use", "ticket": staged["ticket"]}
            try:
                self.assertEqual(self.call(use), staged)
                self.assertTrue(self.call({"op": "ping"})["ok"])
                self.assertFalse(self.call(use, peer="other")["ok"])
                self.handle.assert_called_once_with({"op": "ping"})
            finally:
                finish.set()
            self.worker.entries[staged["ticket"]].future.result(timeout=2)
            self.assertTrue(self.call(use)["ok"])
            self.assertFalse(self.call(use)["ok"])
            self.assertEqual(self.handle.call_count, 2)
            self.handle.assert_called_with({"op": "submit"})

    def test_expired_staging_does_not_accept_a_job_or_leave_files(self):
        with patch.object(self.worker.files, "receive", return_value=encode({"op": "submit"})):
            staged = self.call({MARKER: "stage", "offer": self.offer})
            entry = self.worker.entries[staged["ticket"]]
            entry.future.result(timeout=2)
            folder = Path(entry.folder.name)
            entry.touched = time.monotonic() - 3600
            self.worker.expire()
        self.assertFalse(folder.exists())
        self.assertFalse(self.call({MARKER: "use", "ticket": staged["ticket"]})["ok"])
        self.handle.assert_not_called()

    def test_download_lease_can_be_renewed_and_expiry_revokes_only_the_offer(self):
        self.handle.return_value = {"ok": True, "problem_json": "x" * 16000}
        with patch.object(self.worker.files, "offer", return_value=self.offer), \
                patch.object(self.worker.files, "service") as service:
            pending = self.call({"op": "result"})
            ticket = pending["ticket"]
            entry = self.worker.entries[ticket]
            entry.future.result(timeout=2)
            self.assertEqual(self.call({MARKER: "fetch", "ticket": ticket})["offer"], self.offer)
            entry.touched -= 3600
            self.assertEqual(self.call({MARKER: "touch", "ticket": ticket})[MARKER], "touched")
            self.worker.expire()
            service.return_value.revoke_file.assert_not_called()
            self.assertFalse(self.call({MARKER: "release", "ticket": ticket}, peer="other")["ok"])
            entry.touched -= 3600
            self.worker.next_expiry = 0
            self.worker.expire()
            service.return_value.revoke_file.assert_called_once_with(self.offer)
            self.handle.assert_called_once_with({"op": "result"})

    def test_wire_budget_counts_nested_quotes_backslashes_and_escaped_unicode(self):
        text = encode({"op": "example", "value": ('"\\\n' + chr(0x1f40b)) * 800})
        actual = len(json.dumps({"type": "request", "sender": "sender", "recipient": "peer",
                                 "payload": text, "request_id": "e" * 32,
                                 "timeout": 4.999999999999999}, separators=(",", ":")).encode())
        self.assertFalse(fits(text, actual - 1, "sender", "peer"))
        self.assertTrue(fits(text, actual + 256, "sender", "peer"))


if __name__ == "__main__":
    unittest.main()
