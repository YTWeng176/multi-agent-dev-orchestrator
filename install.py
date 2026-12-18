#!/usr/bin/env python3
"""安装命令入口及工作台 Hook，保留已有项目索引和私人规则。"""

import argparse
import json
import os
import shlex
import sys

from dev_agents_config import CONFIG_DIR, DISPATCHER, SOURCE, WORKSPACE


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replace", action="store_true", help="切换已有 dev-agents 符号链接")
    args = parser.parse_args()
    target = SOURCE / "dev-agents"
    if DISPATCHER.exists() or DISPATCHER.is_symlink():
        if DISPATCHER.resolve() != target and (not args.replace or not DISPATCHER.is_symlink()):
            parser.error(f"{DISPATCHER} 已存在，已有符号链接可使用 --replace 切换")
    hooks = WORKSPACE / ".agents/hooks.json"
    config = json.loads(hooks.read_text(encoding="utf-8")) if hooks.is_file() else {}
    if not isinstance(config, dict):
        parser.error(f"{hooks} 必须是 JSON 对象")

    os.umask(0o077)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    index = WORKSPACE / "GEMINI.md"
    if not index.exists():
        index.write_text((SOURCE / "GEMINI.example.md").read_text(encoding="utf-8"), encoding="utf-8")

    command = shlex.join([sys.executable, str(SOURCE / "controller_hook.py")])
    handler = {"command": command, "timeout": 5}
    config["dev-agents-controller"] = {
        "PreInvocation": [handler],
        "PreToolUse": [{"matcher": "*", "hooks": [handler]}],
        "PostInvocation": [handler],
        "Stop": [handler],
    }
    hooks.parent.mkdir(parents=True, exist_ok=True)
    temporary = hooks.with_suffix(".tmp")
    temporary.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(hooks)

    DISPATCHER.parent.mkdir(parents=True, exist_ok=True)
    if DISPATCHER.resolve() != target:
        temporary = DISPATCHER.with_name(f".dev-agents-install-{os.getpid()}")
        temporary.symlink_to(target)
        temporary.replace(DISPATCHER)
    print(f"已安装 {DISPATCHER}\n工作台：{WORKSPACE}\n运行该命令即可打开总管。")


if __name__ == "__main__":
    main()
