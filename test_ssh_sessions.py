import pathlib
import tempfile
import unittest
from unittest.mock import patch

import ssh_sessions as ssh


class SessionTest(unittest.TestCase):
    settings = {"ssh_targets": {"demo": {"host": "example.invalid", "user": "reader"}}}

    def test_native_ssh_uses_local_config(self):
        for settings in ({}, self.settings):
            self.assertIn("本机 OpenSSH", ssh.guidance(settings, "/tmp"))
            with patch.object(ssh.subprocess, "call", return_value=7) as call:
                self.assertEqual(ssh.run(settings, "/tmp", "ssh", "dev-wyt", ["id", "-un"]), 7)
                call.assert_called_once_with(["/usr/bin/ssh", "-oBatchMode=yes", "--", "dev-wyt", "id", "-un"])
                self.assertFalse(ssh.run(settings, "/tmp", "ssh-status", "dev-wyt", []))
                self.assertIn("check", call.call_args.args[0])
                for invalid in ("-V", "host\nother", ""):
                    with self.assertRaises(ValueError):
                        ssh.run(settings, "/tmp", "ssh", invalid, [])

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

    def test_ready_connected_does_not_launch_or_run_commands(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root, patch.object(pathlib.Path, "is_socket", return_value=True), \
                patch.object(ssh.subprocess, "call", return_value=0) as check, patch.object(ssh.subprocess, "run") as launch:
            self.assertEqual(ssh.run(self.settings, root, "ssh-ready", "demo", []), 0)
            self.assertEqual(check.call_count, 1)
            self.assertEqual(check.call_args.args[0][-3:-1], ["-O", "check"])
            launch.assert_not_called()

    def test_ready_private_terminal_and_cleanup(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root, patch.object(ssh.sys, "platform", "darwin"), \
                patch.object(ssh.subprocess, "run") as launch:
            def inspect(argv, **kw):
                self.assertEqual(kw["env"]["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")
                self.assertFalse(set(kw["env"]) & {"DEV_AGENTS_CONTROLLER", "ORCA_TERMINAL_HANDLE",
                                                  "ORCA_CLI_COMMAND", "TEST_TASK_VALUE"})
                self.assertEqual(argv[:4], ["/usr/bin/open", "-g", "-b", "com.apple.Terminal"])
                script = pathlib.Path(argv[-1])
                self.assertEqual(script.stat().st_mode & 0o777, 0o700)
                self.assertIn("ssh-login demo", script.read_text())
                self.assertNotIn("DEV_AGENTS_CONTROLLER", script.read_text())
                self.assertNotIn("example.invalid", script.read_text())
                (script.parent / "failed").touch()
            launch.side_effect = inspect
            with patch.dict(ssh.os.environ, DEV_AGENTS_CONTROLLER="1", ORCA_TERMINAL_HANDLE="terminal",
                            ORCA_CLI_COMMAND="orca", TEST_TASK_VALUE="example"), self.assertRaisesRegex(ValueError, "登录失败"):
                ssh.run(self.settings, root, "ssh-ready", "demo", [], orca_coordinator=True)
            self.assertEqual(launch.call_count, 1)
            self.assertFalse(pathlib.Path(launch.call_args.args[0][-1]).exists())

    def test_ready_timeout_does_not_retry(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root, patch.object(ssh.sys, "platform", "darwin"), \
                patch.object(ssh.subprocess, "run") as launch, patch.object(ssh.time, "monotonic", side_effect=[0, 1, 302]):
            with self.assertRaisesRegex(ValueError, "超时"):
                ssh.run(self.settings, root, "ssh-ready", "demo", [])
            self.assertEqual(launch.call_count, 1)

    def test_orca_worker_missing_master_never_prompts(self):
        for key in ("ORCA_AGENT_SESSION_ID", "ORCA_TERMINAL_HANDLE", "ORCA_CLI_COMMAND"):
            with patch.dict(ssh.os.environ, {key: "test"}, clear=True), tempfile.TemporaryDirectory(dir="/tmp") as root, \
                    patch.object(ssh.subprocess, "run") as launch:
                for action in ("ssh", "ssh-ready", "ssh-login"):
                    with self.assertRaisesRegex(ValueError, "SSH_WAIT demo"):
                        ssh.run(self.settings, root, action, "demo", [])
                self.assertFalse(ssh.worker_context(orca_coordinator=True))
                launch.assert_not_called()

    def test_ready_worker_only_reports_missing_connection(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root, patch.dict(ssh.os.environ, DEV_AGENTS_WORKER="test"), \
                patch.object(ssh.subprocess, "run") as launch:
            for action in ("ssh", "ssh-ready"):
                with self.assertRaisesRegex(ValueError, "SSH_WAIT demo"):
                    ssh.run(self.settings, root, action, "demo", [])
            launch.assert_not_called()
            self.assertFalse((pathlib.Path(root) / "ssh").exists())

    def test_login_target_drift_blocks_before_authentication(self):
        with patch.dict(ssh.os.environ, DEV_AGENTS_SSH_TARGET="other"), patch.object(ssh, "require_terminal"), \
                patch.object(ssh.subprocess, "call") as call:
            with self.assertRaisesRegex(ValueError, "登录目标已变化"):
                ssh.run(self.settings, "/tmp", "ssh-login", "demo", [])
            call.assert_not_called()
