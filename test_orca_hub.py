import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().with_name("orca-hub")


class OrcaHubTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.hub = self.home / "Orca-Hub"
        self.env = dict(os.environ, ORCA_CLI_COMMAND="", HOME=tmp.name, DEV_AGENTS_CONFIG_DIR=tmp.name,
                        PATH=tmp.name + os.pathsep + os.environ["PATH"])
        cli = self.home / "orca"
        cli.write_text('#!/usr/bin/env python3\nimport json,sys\nprint(json.dumps([sys.argv[1:],sys.stdin.read()]))\n')
        cli.chmod(0o700)

    def invoke(self, *args, success=True):
        p = subprocess.run([SCRIPT, *args], env=self.env, input="", capture_output=True, text=True)
        self.assertEqual(p.returncode == 0, success, p.stderr)
        return p.stdout

    def test_unmanaged_folder(self):
        self.hub.mkdir()
        path = self.hub / "AGENTS.md"
        path.write_text("私人规则")
        self.invoke("install", success=False)
        self.assertEqual(path.read_text(), "私人规则")

    def test_start_and_restore(self):
        self.invoke("install")
        for path in [self.hub / "projects.md", self.hub / "state/run_1.md"]:
            path.write_text("原记录")
            self.invoke("install")
            self.assertEqual(path.read_text(), "原记录")
        for agent, filename in zip(("claude", "codex", "antigravity"), ("CLAUDE.md", "AGENTS.md", "GEMINI.md")):
            cmd, _ = json.loads(self.invoke("start", agent, "检查恢复"))
            self.assertIn(agent, cmd)
            self.assertIn((self.hub / filename).read_text(), cmd[cmd.index("--prompt")+1])
            self.assertIn("run-current", cmd[cmd.index("--prompt")+1])

    def test_worker_roles(self):
        self.invoke("install")
        brief = self.home / "task"
        brief.write_text("核对本轮")
        for role, expected in [("review", "正式 PR 评审主会话"), ("draft", "PUBLISH_AUTHORIZED=no"),
                               ("analysis", "只读分析"), ("implement", "不自审"), ("verify", "报告测试")]:
            cmd, body = json.loads(self.invoke("worker", role, "codex", "验证", brief, "--worktree", "current"))
            self.assertEqual(cmd[:2], ["orchestration", "worker-start"])
            self.assertIn("--keep-open", cmd)
            self.assertIn(expected, body.split("核对本轮")[0])
            self.assertIn("不代发评论", body)
            self.assertEqual("## 端到端验收" in body, role in ("implement", "verify"))
        self.invoke("worker", "implement", "claude", "开发", brief, "--worktree", "new-top-level", success=False)
