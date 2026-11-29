"""Per-user default selection and persistence without a live message broker."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import remote_config as config


class ConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        env = patch.dict(os.environ, {"HOME": str(self.home)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_paths_and_default_resolution_do_not_write_files(self):
        path = self.home / ".config/orcas/remote.json"
        self.assertEqual(config.config_path(), path)
        self.assertEqual(config.resolve_remote(), ("nats://127.0.0.1:4222", "orcas-dibbles"))
        self.assertFalse(path.parent.exists())
        os.environ["XDG_CONFIG_HOME"] = "relative"
        self.assertEqual(config.config_path(), path)
        os.environ["XDG_CONFIG_HOME"] = str(self.home / "custom")
        self.assertEqual(config.config_path(), self.home / "custom/orcas/remote.json")

    def test_explicit_environment_saved_precedence_for_each_setting(self):
        path = config.save_remote("nats://saved:4333", "saved")
        self.assertEqual(config.resolve_remote(), ("nats://saved:4333", "saved"))
        with patch.dict(os.environ, {"ORCAS_WORKER": "env"}):
            self.assertEqual(config.resolve_remote(), ("nats://saved:4333", "env"))
            self.assertEqual(config.resolve_remote(worker="cli"), ("nats://saved:4333", "cli"))
        with patch.dict(os.environ, {"ORCAS_NATS_SERVER": "nats://env:4321"}):
            self.assertEqual(config.resolve_remote(), ("nats://env:4321", "saved"))
            self.assertEqual(config.resolve_remote("nats://cli:4333"), ("nats://cli:4333", "saved"))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_updates_preserve_unknown_fields_and_other_processes_settings(self):
        path = config.save_remote(worker="old")
        existing = config.read_config()
        existing["extra"] = {"value": True}
        path.write_text(json.dumps(existing))
        with ThreadPoolExecutor(2) as pool:
            one = pool.submit(config.save_remote, server="nats://new:4222")
            two = pool.submit(config.save_remote, worker="other")
            one.result()
            two.result()
        self.assertEqual(config.read_config(), {"version": 1, "server": "nats://new:4222",
                                               "worker": "other", "extra": {"value": True}})

    def test_never_saves_credentials_or_an_environment_override(self):
        secret = "sentinel-secret"
        url = "wss://user:" + secret + "@example:4321/socket?token=" + secret + "#fragment"
        with patch.dict(os.environ, {"ORCAS_NATS_SERVER": url, "NATS_TOKEN": secret, "NATS_CREDS": secret}):
            path = config.save_remote(worker="new")
            self.assertEqual(config.resolve_remote(), (url, "new"))
        self.assertEqual(config.display_server(url), "wss://example:4321/socket")
        self.assertNotIn(secret, path.read_text())
        for unsafe in (url, "nats://host:4222?token=" + secret, "nats://host#" + secret):
            with self.subTest(url=unsafe), self.assertRaises(config.RemoteConfigError) as error:
                config.save_remote(unsafe)
            self.assertNotIn(secret, str(error.exception))
        self.assertEqual(config.read_config(), {"worker": "new", "version": 1})

    def test_rejects_malformed_file_version_and_values_without_overwriting(self):
        path = config.save_remote(worker="original")
        for text in ("{", "[]", '{"version":2}', '{"version":true}', '{"server":null}', '{"worker":""}',
                     '{"extra":NaN}', '{"worker":"old","worker":"new"}'):
            with self.subTest(text=text):
                path.write_text(text)
                with self.assertRaises(config.RemoteConfigError):
                    config.save_remote(worker="changed")
                self.assertEqual(path.read_text(), text)
        for server in ("", "http://host", "nats://", "nats://host:65536", "nats://host\n"):
            with self.subTest(server=server), self.assertRaises(config.RemoteConfigError):
                config.checked_server(server)
        for worker in ("", "foo bar", "foo.*", "foo>", "foo/bar", "foo:bar", "caf\u00e9"):
            with self.subTest(worker=worker), self.assertRaises(config.RemoteConfigError):
                config.checked_worker(worker)

    def test_failed_replace_preserves_current_config(self):
        path = config.save_remote(worker="original")
        with patch.object(config.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(config.RemoteConfigError):
                config.save_remote(worker="changed")
        self.assertEqual(config.resolve_remote()[1], "original")
        self.assertEqual(list(path.parent.iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
