"""Optional user service installation without contacting real systemd services."""

import contextlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import install
from remote_config import RemoteConfigError, config_path, read_config, resolve_remote, save_remote


class WorkerServiceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.unit = "orcas-worker-this-machine.service"
        self.path = self.home / ".config/systemd/user" / self.unit
        self.console = io.StringIO()
        self.commands = []
        self.linger = "yes"
        self.properties = {"LoadState": "not-found", "ActiveState": "inactive",
                           "FragmentPath": "", "DropInPaths": ""}
        self.status_code = 0
        self.uid = os.getuid()
        self.context = contextlib.ExitStack()
        self.addCleanup(self.context.close)
        self.context.enter_context(contextlib.redirect_stdout(self.console))
        self.context.enter_context(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))
        # Use the fixture owner's identity. All session commands stay mocked.
        self.context.enter_context(patch.object(install, "worker_service_user", return_value=self.uid))
        self.context.enter_context(patch.object(install.shutil, "which", return_value="/usr/bin/present"))
        self.status = self.context.enter_context(patch.object(install.subprocess, "run", side_effect=self.query))
        self.run = self.context.enter_context(patch.object(install, "run", side_effect=self.execute))

    def query(self, command, **kwargs):
        self.assertEqual(command[:4], ["systemctl", "--user", "show", self.unit])
        return subprocess.CompletedProcess(command, self.status_code,
                                           "\n".join(f"{key}={value}" for key, value in self.properties.items()), "")

    def execute(self, command, **kwargs):
        self.commands.append(command)
        if command[:2] == ["loginctl", "show-user"]:
            return self.linger + "\n"
        if command[:3] == ["sudo", "loginctl", "enable-linger"]:
            self.linger = "yes"
        return ""

    def install(self, **kwargs):
        return install.install_worker_service(self.root, "this-machine", **kwargs)

    def existing(self, contents):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(contents)

    def running(self):
        self.properties.update(LoadState="loaded", ActiveState="active", FragmentPath=str(self.path))

    def test_start_pins_worker_and_paths_but_reads_the_saved_broker(self):
        save_remote("nats://saved:4222", "different-client-target")
        self.assertEqual(self.install(), self.path)
        text = self.path.read_text()
        self.assertIn(f'WorkingDirectory={self.root}', text)
        self.assertIn(f'ExecStart="{self.root}/.venv/bin/python" "{self.root}/remote.py"', text)
        self.assertIn('"--name" "this-machine"', text)
        self.assertNotIn('"--server"', text)
        self.assertNotIn("nats://saved:4222", text)
        self.assertIn(f'"--executable" "{self.root}/bin/orcas"', text)
        self.assertNotIn("different-client-target", text)
        for setting in ("Restart=on-failure", "StartLimitIntervalSec=0", "WantedBy=default.target",
                        "Environment=NATS_TOKEN= NATS_CREDS=", "KillMode=control-group",
                        "UnsetEnvironment=ORCAS_NATS_SERVER ORCAS_WORKER"):
            self.assertIn(setting, text)
        self.assertIn(f'Environment="XDG_CONFIG_HOME={self.home}/.config"', text)
        self.assertIn(["systemctl", "--user", "daemon-reload"], self.commands)
        self.assertIn(["systemctl", "--user", "enable", str(self.path)], self.commands)
        self.assertIn(["systemctl", "--user", "start", self.unit], self.commands)
        self.assertFalse(any("sudo" in command for command in self.commands))
        self.assertIn("Start requested", self.console.getvalue())
        self.assertIn("Saved changes do not move a running worker or its queue", self.console.getvalue())

    def test_explicit_server_is_saved_without_freezing_it_in_the_unit(self):
        save_remote("nats://saved:4222", "client")
        with patch.dict(os.environ, {"ORCAS_NATS_SERVER": "nats://environment:4222", "ORCAS_WORKER": "bad.name"}):
            self.install(server="nats://explicit:4222")
        self.assertNotIn('"--server"', self.path.read_text())
        self.assertEqual(read_config()["server"], "nats://explicit:4222")
        self.assertEqual(read_config()["worker"], "client")

    def test_service_uses_saved_broker_instead_of_transient_environment(self):
        save_remote("nats://saved:4222", "client")
        with patch.dict(os.environ, {"ORCAS_NATS_SERVER": "nats://environment:4222", "ORCAS_WORKER": "bad.name"}):
            self.install()
        self.assertEqual(read_config()["server"], "nats://saved:4222")
        self.assertNotIn("nats://environment", self.path.read_text())
        self.assertIn("UnsetEnvironment=ORCAS_NATS_SERVER ORCAS_WORKER", self.path.read_text())

    def test_custom_configuration_directory_is_pinned_for_boot(self):
        custom = self.root / "custom config%$"
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(custom)}):
            self.path = custom / "systemd/user" / self.unit
            self.install(server="nats://saved:4222")
            self.assertEqual(config_path(), custom / "orcas/remote.json")
            self.assertEqual(read_config()["server"], "nats://saved:4222")
        self.assertIn('Environment=' + install.systemd_quote("XDG_CONFIG_HOME=" + str(custom)),
                      self.path.read_text())

    def test_saved_broker_change_is_used_at_next_start_without_rewriting_unit(self):
        self.install(server="nats://original:4222")
        before = self.path.read_bytes()
        self.running()
        self.commands.clear()
        save_remote(server="nats://replacement:4222")
        self.install()
        self.assertEqual(resolve_remote(worker="this-machine")[0], "nats://replacement:4222")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(any(set(command) & {"start", "restart", "stop", "daemon-reload"}
                             for command in self.commands))

    def test_unchanged_running_worker_is_never_restarted_or_rewritten(self):
        self.install()
        before = self.path.stat().st_mtime_ns
        self.running()
        self.commands.clear()
        self.install()
        self.assertEqual(self.path.stat().st_mtime_ns, before)
        self.assertFalse(any(set(command) & {"start", "restart", "stop", "daemon-reload"}
                             for command in self.commands))
        self.assertIn("Existing worker left running", self.console.getvalue())

    def test_changed_running_configuration_is_refused_before_any_mutation(self):
        self.install(server="nats://original:4222")
        before = self.path.read_bytes()
        saved_before = config_path().read_bytes()
        self.running()
        for state in ("active", "activating", "deactivating", "reloading"):
            with self.subTest(state=state):
                self.properties["ActiveState"] = state
                self.commands.clear()
                with self.assertRaisesRegex(install.InstallError, "in-memory queue"):
                    self.install(server="nats://new:4222")
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(config_path().read_bytes(), saved_before)
                self.assertEqual(self.commands, [])

    def test_stopped_owned_unit_can_be_reconfigured(self):
        self.install(server="nats://original:4222")
        self.properties.update(LoadState="loaded", ActiveState="inactive", FragmentPath=str(self.path))
        self.commands.clear()
        self.install(server="nats://new:4222")
        self.assertEqual(read_config()["server"], "nats://new:4222")
        self.assertNotIn("nats://", self.path.read_text())
        self.assertIn(["systemctl", "--user", "start", self.unit], self.commands)

    def test_legacy_embedded_server_requires_stop_before_migration(self):
        self.install(server="nats://old.local:4222")
        old_unit = self.path.read_text().replace('"--executable"',
                                                '"--server" "nats://old.local:4222" "--executable"')
        self.path.write_text(old_unit)
        save_remote(server="nats://192.0.2.10:4222")
        self.running()
        self.commands.clear()
        with self.assertRaisesRegex(install.InstallError, "in-memory queue"):
            self.install()
        self.assertEqual(self.path.read_text(), old_unit)
        self.assertEqual(self.commands, [])
        self.properties["ActiveState"] = "inactive"
        self.install()
        self.assertNotIn('"--server"', self.path.read_text())
        self.assertNotIn("old.local", self.path.read_text())
        self.assertEqual(read_config()["server"], "nats://192.0.2.10:4222")
        self.assertIn(["systemctl", "--user", "daemon-reload"], self.commands)
        self.assertIn(["systemctl", "--user", "start", self.unit], self.commands)

    def test_unrelated_unit_symlink_and_other_installation_are_preserved(self):
        for contents in ("someone else's unit", "# Generated by ORCAS install.py\n# Installation: /elsewhere\n"):
            with self.subTest(contents=contents):
                self.existing(contents)
                with self.assertRaisesRegex(install.InstallError, "Another service"):
                    self.install()
                self.assertEqual(self.path.read_text(), contents)
        self.path.unlink()
        target = self.root / "custom.service"
        target.write_text("preserve")
        self.path.symlink_to(target)
        with self.assertRaisesRegex(install.InstallError, "Another service"):
            self.install()
        self.assertEqual(target.read_text(), "preserve")
        self.status.assert_not_called()
        self.run.assert_not_called()

    def test_shadowed_units_and_dropins_are_not_overwritten(self):
        for properties in ({"LoadState": "loaded", "FragmentPath": "/etc/systemd/user/custom.service"},
                           {"LoadState": "masked"}, {"DropInPaths": "/some/override.conf"},
                           {"LoadState": "loaded", "FragmentPath": ""}):
            with self.subTest(properties=properties):
                self.properties.update(LoadState="not-found", FragmentPath="", DropInPaths="")
                self.properties.update(properties)
                with self.assertRaisesRegex(install.InstallError, "unrelated, overridden, or masked"):
                    self.install()
                self.assertFalse(self.path.exists())
        self.run.assert_not_called()

    def test_missing_session_and_missing_systemd_tools_do_not_write_unit(self):
        with patch.object(install.shutil, "which", return_value=None), \
                self.assertRaisesRegex(install.InstallError, "running systemd user session"):
            self.install()
        self.properties.clear()
        self.status_code = 1
        with self.assertRaisesRegex(install.InstallError, "Cannot contact"):
            self.install()
        self.assertFalse(self.path.exists())
        self.run.assert_not_called()

    def test_linger_is_enabled_only_for_explicit_service_and_no_sudo_is_respected(self):
        self.linger = "no"
        with self.assertRaisesRegex(install.InstallError, "No sudo was invoked"):
            self.install(no_system_packages=True)
        self.assertFalse(self.path.exists())
        self.assertFalse(any("sudo" in command for command in self.commands))
        self.commands.clear()
        self.install()
        self.assertIn(["sudo", "loginctl", "enable-linger", str(self.uid)], self.commands)
        self.assertEqual(self.linger, "yes")

    def test_failed_linger_enable_does_not_claim_boot_success_or_write_unit(self):
        self.linger = "no"
        with patch.object(install, "run", side_effect=["no\n", subprocess.CalledProcessError(1, ["loginctl"])]), \
                self.assertRaises(subprocess.CalledProcessError):
            self.install()
        self.assertFalse(self.path.exists())
        self.assertNotIn("enabled for boot", self.console.getvalue())

    def test_shell_credentials_are_not_copied_or_printed(self):
        for key in ("NATS_TOKEN", "NATS_CREDS"):
            with self.subTest(key=key), patch.dict(os.environ, {key: "secret-content"}), \
                    self.assertRaisesRegex(install.InstallError, "never copied automatically") as caught:
                self.install()
            self.assertNotIn("secret-content", str(caught.exception) + self.console.getvalue())
        self.assertFalse(self.path.exists())
        self.run.assert_not_called()

    def test_protected_environment_file_is_referenced_without_reading_or_copying_secrets(self):
        environment = self.root / 'worker auth%".env'
        environment.write_text("NATS_TOKEN=secret-content\n")
        environment.chmod(0o600)
        with patch.dict(os.environ, {"NATS_TOKEN": "shell-secret"}):
            self.install(environment_file=environment)
        text = self.path.read_text()
        self.assertIn("EnvironmentFile=" + install.systemd_path(environment), text)
        self.assertNotIn("secret-content", text + self.console.getvalue())
        self.assertNotIn("shell-secret", text + self.console.getvalue())

    def test_world_readable_symlink_and_wrong_owner_environment_files_are_refused(self):
        environment = self.root / "worker.env"
        environment.write_text("NATS_TOKEN=secret\n")
        environment.chmod(0o644)
        with self.assertRaisesRegex(install.InstallError, "chmod 600"):
            self.install(environment_file=environment)
        environment.chmod(0o000)
        with self.assertRaisesRegex(install.InstallError, "chmod 600"):
            self.install(environment_file=environment)
        environment.chmod(0o600)
        link = self.root / "link.env"
        link.symlink_to(environment)
        with self.assertRaisesRegex(install.InstallError, "symlinks"):
            self.install(environment_file=link)
        with patch.object(install, "worker_service_user", return_value=self.uid + 1), \
                self.assertRaisesRegex(install.InstallError, "owned by you"):
            self.install(environment_file=environment)
        self.assertFalse(self.path.exists())
        self.run.assert_not_called()

    def test_invalid_names_and_credential_broker_urls_fail_before_system_calls(self):
        for name in ("", "two words", "bad.name", "../other", "a" * 201):
            with self.subTest(name=name), self.assertRaises((RemoteConfigError, install.InstallError)):
                install.install_worker_service(self.root, name)
        for server in ("nats://user:secret@host:4222", "nats://host:4222?token=secret", "nats://host:4222#secret"):
            with self.subTest(server=server), self.assertRaises(RemoteConfigError):
                self.install(server=server)
        self.assertFalse(self.path.exists())
        self.status.assert_not_called()
        self.run.assert_not_called()

    def test_systemd_values_escape_specifiers_quotes_backslashes_and_command_dollars(self):
        value = '/path with spaces/percent%/"quoted"/\\/${VAR}'
        self.assertEqual(install.systemd_quote(value), '"/path with spaces/percent%%/\\"quoted\\"/\\\\/${VAR}"')
        self.assertIn("$${VAR}", install.systemd_quote(value, command=True))
        with self.assertRaisesRegex(install.InstallError, "control characters"):
            install.systemd_quote("/path\nExecStart=bad")
        with self.assertRaisesRegex(install.InstallError, "end with whitespace"):
            install.systemd_path("/path ending in space ")

    def test_unsupported_executable_path_characters_are_refused(self):
        for character in ('"', "'", "\\"):
            with self.subTest(character=character), self.assertRaisesRegex(install.InstallError, "quotes or backslashes"):
                install.install_worker_service(self.root / ("project" + character), "this-machine")
        self.status.assert_not_called()


class WorkerServiceIdentityTests(unittest.TestCase):
    def test_service_cannot_be_installed_as_root_or_a_different_effective_user(self):
        for uid, effective in ((0, 0), (1000, 0), (1000, 1001)):
            with self.subTest(uid=uid, effective=effective), patch.object(install.os, "getuid", return_value=uid), \
                    patch.object(install.os, "geteuid", return_value=effective), \
                    self.assertRaisesRegex(install.InstallError, "normal user"):
                install.worker_service_user()

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd static parser is unavailable")
    def test_generated_unit_passes_the_systemd_parser_without_starting_services(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "project with spaces%$"
            (root / ".venv/bin").mkdir(parents=True)
            (root / ".venv/bin/python").symlink_to(sys.executable)
            environment = root / 'authentication spaces%$".env'
            environment.write_text("NATS_CREDS=/absolute/private.creds\n")
            environment.chmod(0o600)
            status = subprocess.CompletedProcess([], 0,
                "LoadState=not-found\nActiveState=inactive\nFragmentPath=\nDropInPaths=\n", "")
            with patch.dict(os.environ, {"HOME": temporary}, clear=True), \
                    patch.object(install, "worker_service_user", return_value=os.getuid()), \
                    patch.object(install.shutil, "which", return_value="present"), \
                    patch.object(install.subprocess, "run", return_value=status), \
                    patch.object(install, "run", return_value="yes\n"), \
                    contextlib.redirect_stdout(io.StringIO()):
                unit = install.install_worker_service(root, "verify", "nats://broker:4222",
                                                      environment_file=environment)
            result = subprocess.run(["systemd-analyze", "verify", str(unit)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("ignoring:", result.stderr)


if __name__ == "__main__":
    unittest.main()
