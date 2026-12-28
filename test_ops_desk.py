import concurrent.futures
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ops_desk as desk

ITEM = dict(identity="reader@app01", project="reports", service="api")
SETTINGS = {"ssh_targets": {"lab": {"host": "example.invalid", "user": "reader"}}}


class OpsTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.config = self.root / "ops-desks.json"
        self.config.write_text(json.dumps(dict(lab=ITEM)))
        (self.root / "settings.json").write_text(json.dumps(SETTINGS))
        patcher = patch.multiple(desk, CONFIG_DIR=self.root, STATE_DIR=self.root, SETTINGS=SETTINGS)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_registered_target_and_drift(self):
        path = desk.profile("lab")[2]
        for change in [dict(identity="x@host"), dict(service="other")]:
            self.config.write_text(json.dumps(dict(lab=dict(ITEM, **change))))
            self.assertNotEqual(path, desk.profile("lab")[2])
        for change in [dict(project="x;date"), dict(service="x\n"), dict(identity="x y"), dict(extra="other")]:
            self.config.write_text(json.dumps(dict(lab=dict(ITEM, **change))))
            with self.assertRaises(ValueError):
                desk.profile("lab")

    def test_offline_and_invalid_probe_do_not_launch(self):
        with patch.object(desk.ssh_sessions, "open_terminal") as launch:
            with self.assertRaisesRegex(ValueError, "OPS_WAIT"):
                desk.evidence("lab", "identity")
            with self.assertRaisesRegex(ValueError, "指标"):
                desk.evidence("lab", "id;date", launch=True)
            with self.assertRaisesRegex(ValueError, "未登记"):
                desk.evidence("unknown", "logs", launch=True)
            launch.assert_not_called()

    def test_duplicate_owner(self):
        path = self.root / "owner"
        with desk.lock(path):
            with self.assertRaises(ValueError), desk.lock(path):
                pass

    def test_query_deny_wrong_target_and_aggregate_only(self):
        docker = self.root / "docker"
        docker.write_text("""#!/bin/sh
case "$1" in
ps) echo abc;;
inspect) echo 'running healthy 0';;
logs) echo 'ERROR timeout'; echo 'private AGENT_INCOMPLETE';;
esac
""")
        docker.chmod(0o700)
        env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        user = subprocess.check_output(["id", "-un"], text=True).strip()
        current = dict(ITEM, identity=user + "@" + socket.gethostname())
        def run(profile, probe):
            return subprocess.run(["sh", "-c", desk.remote_probe(profile, probe)], env=env, text=True, capture_output=True)
        self.assertEqual(run(dict(ITEM, identity="wrong@invalid"), "logs").returncode, 41)
        self.assertEqual(run(current, "status").stdout.strip(), "running healthy 0")
        self.assertEqual(run(current, "logs").stdout.strip(), "2 1 1 1")
        docker.write_text("#!/bin/sh\necho 'a b'\n")
        self.assertEqual(run(current, "logs").returncode, 43)
        with self.assertRaisesRegex(ValueError, "格式异常"):
            desk.parse_result("status", "arbitrary raw output")

    def test_orca_all_models_receive_only_evidence(self):
        hub = self.root / "Orca-Hub"
        hub.mkdir()
        (hub / "delivery-policy.md").write_text("test")
        brief = self.root / "brief"
        brief.write_text("运维验收")
        orca = self.root / "orca"
        orca.write_text('#!/usr/bin/env python3\nimport sys,json\nprint(json.dumps([sys.argv[1:],sys.stdin.read()]))\n')
        orca.chmod(0o700)
        env = dict(os.environ, HOME=str(self.root), DEV_AGENTS_CONFIG_DIR=str(self.root),
                   DEV_AGENTS_STATE_DIR=str(self.root), ORCA_CLI_COMMAND=str(orca))
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(desk.profile("lab")[2]))
            server.listen()
            server.settimeout(8)
            def respond():
                for probe in [b"ping", b"identity"] * 3:
                    with server.accept()[0] as c:
                        self.assertEqual(c.recv(128), probe)
                        c.sendall(b'{"verified":true}')
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                future = pool.submit(respond)
                for agent in ("codex", "claude", "antigravity"):
                    args = [desk.SOURCE / "orca-hub", "worker", "ops", agent, "核对", brief,
                            "--worktree", "current", "--ops", "lab", "identity", "--model", "selected"]
                    cmd, body = json.loads(subprocess.check_output(args, env=env, text=True))
                    self.assertEqual(cmd[cmd.index("--agent") + 1], agent)
                    self.assertEqual(cmd[cmd.index("--model") + 1], "selected")
                    self.assertIn("verified", body)
                    self.assertNotIn("example.invalid", body)
                    self.assertNotIn("ssh-login", body)
                future.result()
