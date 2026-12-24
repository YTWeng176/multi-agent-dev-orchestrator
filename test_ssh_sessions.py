import pathlib
import tempfile
import unittest
from unittest.mock import patch

import ssh_sessions as ssh


class SessionTest(unittest.TestCase):
    settings = {"ssh_targets": {"demo": {"host": "example.invalid", "user": "reader"}}}

    def test_secret_and_option_rejected(self):
        for extra in ({"password": "test"}, {"host": "-V"}, {"user": "a@b"}, {"port": True}):
            with self.assertRaises(ValueError):
                ssh.targets({"ssh_targets": {"demo": {**self.settings["ssh_targets"]["demo"], **extra}}}, "/tmp")

    def test_destination_change_does_not_reuse_login(self):
        a = ssh.targets(self.settings, "/tmp")["demo"][2]
        b = ssh.targets({"ssh_targets": {"demo": {"user": "other", "host": "example.invalid"}}}, "/tmp")
        self.assertNotEqual(a, b["demo"][2])

    def test_missing_socket_never_authenticates(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root, patch.object(ssh.subprocess, "call") as call:
            with self.assertRaisesRegex(ValueError, "ssh-login"):
                ssh.run(self.settings, root, "ssh", "demo", [])
            call.assert_not_called()

    def test_worker_cannot_prompt(self):
        with patch.object(ssh.sys.stdin, "isatty", return_value=False), self.assertRaisesRegex(ValueError, "交互终端"):
            ssh.run(self.settings, "/tmp", "ssh-login", "demo", [])

    def test_no_network_fallback_on_disconnect(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root, patch.object(pathlib.Path, "is_socket", return_value=True):
            for command in ([], ["true"]):
                with patch.object(ssh.subprocess, "call", side_effect=[0, 255]) as call:
                    self.assertEqual(ssh.run(self.settings, root, "ssh", "demo", command), 255)
                    argv = call.call_args.args[0]
                    self.assertIn("-oProxyCommand=/usr/bin/false", argv)
                    self.assertIn("-oBatchMode=yes", argv)
                    self.assertIn("-T" if command else "-tt", argv)

    def test_login_is_foreground_only(self):
        settings = {"terminal_logins": {"example": ["/usr/bin/tty"]}}
        with patch.dict(ssh.os.environ, DEV_AGENTS_WORKER="demo"), patch.object(ssh.subprocess, "call") as call:
            with self.assertRaises(ValueError):
                ssh.terminal_login(settings, "example")
            call.assert_not_called()

    def test_login_argv(self):
        settings = {"terminal_logins": {"example": ["/usr/bin/tty", "a b"]}}
        with patch.object(ssh, "require_terminal"), patch.object(ssh.subprocess, "call") as call:
            ssh.terminal_login(settings, "example")
            call.assert_called_once_with(["/usr/bin/tty", "a b"], cwd=pathlib.Path.home())
        for invalid in ("cli login", ["cli"], [], ["/bin/cli", "x\ny"]):
            with self.assertRaises(ValueError):
                ssh.login_commands({"terminal_logins": {"example": invalid}})

    def test_keychain_is_opt_in(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root, patch.object(ssh, "require_terminal"), \
                patch.object(ssh.sys, "platform", "darwin"):
            for enabled in [True, False]:
                with patch.object(ssh.subprocess, "call", return_value=0) as call:
                    ssh.run(self.settings, root, "ssh-login", "demo", [], enabled)
                    argv = call.call_args_list[0].args[0]
                    self.assertEqual("-oUseKeychain=yes" in argv, enabled)
                    self.assertIn("-oStrictHostKeyChecking=yes", argv)

    def test_tty_and_login_separation(self):
        import subprocess
        script = pathlib.Path(__file__).with_name("dev-agents")
        def invoke(*args):
            return subprocess.run([script, "tty", *args], stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=10)
        self.assertEqual(invoke("/bin/sh", "-c", "test -t 0 && exit 7").returncode, 7)
        self.assertNotEqual(invoke(script, "auth-login", "unknown").returncode, 0)

    def test_only_remove_abandoned_socket(self):
        import socket
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path = pathlib.Path(root) / "test"
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(path))
                server.listen()
                with self.assertRaises(ValueError):
                    ssh.clear_stale_socket(path)
                self.assertTrue(path.is_socket())
            ssh.clear_stale_socket(path)
            self.assertFalse(path.exists())
            path.touch()
            with self.assertRaises(ValueError):
                ssh.clear_stale_socket(path)
            self.assertTrue(path.is_file())
