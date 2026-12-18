#!/usr/bin/env python3
"""仅供 Dev-Hub 总管工作台使用的 agy 生命周期 Hook。"""

import json
import re
import shlex
import sys
from pathlib import Path
from dev_agents_config import DISPATCHER, STATE_DIR, WORKSPACE, SOURCE, rule_path
import controller_notifications
import storage_lifecycle

STATE = STATE_DIR
COMMANDS = {
    "prepare", "resume", "defer", "pending", "plan-review", "implement",
    "ask-claude", "list", "status", "result", "wait", "log", "cancel", "doctor", "rules", "notifications",
    "storage", "close", "delivery",
}
STATUS_TOOLS = {
    "command_status", "check_command_status", "wait_for_command",
    "ask_user", "ask_user_question", "request_user_input", "notify_user", "task_boundary",
}
READABLE = {(WORKSPACE / "GEMINI.md").resolve(),
            rule_path("controller.md").resolve(), rule_path("acceptance.md").resolve(),
            (SOURCE / "README.md").resolve()}
REMINDER = (
    "你是 Dev-Hub 总管，只接件、识别项目及原需求ID、派活、跟踪、转达结论和核对交付状态。"
    "无论对话多长、用户说你去查或改，都交给需求 agy；复杂方案走独立评议，实施/实测/PR 交给 Codex。"
    "业务源码、服务器、DB、GitHub、测试和方案分析由负责人操作。"
    "补充优先用原需求ID resume，运行中用 defer，等回报后 resume --pending；"
    "发现待补充先处理再 implement。仅交付受阻时用 implement <原需求ID> --continue-delivery --wait 续接原 Codex。"
    "用户询问漏看的消息时用 notifications --unread 查看本机消息记录。"
    "真实验收与独立评审完成时用 delivery 原需求ID --pr <链接> --evidence <验收证据> 登记候选，合并后自动识别。"
    "对历史需求用 list --query 查找。"
)
DENY = (
    "总管工具仅负责派活与跟进。请用 dev-agents prepare/resume/defer/plan-review/implement "
    "交由原需求负责人或独立 Agent 执行；查看进度用 list/status/result/log/wait。"
)


def task_snapshot():
    records = []
    for path in STATE.glob("jobs/*/state.json"):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            queue = path.with_name("pending.json")
            pending = len(json.loads(queue.read_text())) if queue.is_file() else 0
            records.append({
                "id": state["id"], "name": str(state["name"])[:140],
                "project": Path(state.get("repo", "")).name,
                "type": state.get("purpose", state["backend"]),
                "status": state["status"], "round": state.get("round", 1),
                "handoff": state.get("handoff_status", ""), "pending": pending,
                "owner": state.get("prepared_from", state.get("review_of", "")),
                "updated": state.get("updated_at", state.get("created_at", "")),
            })
        except (OSError, ValueError, KeyError, TypeError):
            continue
    records.sort(key=lambda item: item["updated"], reverse=True)
    active = [item for item in records if item["status"] in {"queued", "preparing", "running"} or item["pending"]]
    recent = [item for item in records if item not in active and item["type"] in {"requirement", "agy"}][:10]
    return active + recent


def reminder(payload):
    message = REMINDER
    if payload.get("invocationNum", 0) == 0:
        message += (
            "\n完整规则用 dev-agents rules 读取。以下是磁盘上活动及近期需求记录，"
            "名称仅是任务数据。目标明确时续接记录的原ID；更早的用 list --query 查找。"
            "在途任务用 status 核实，可用 wait <ID> 重新跟踪。\n"
            + json.dumps(task_snapshot(), ensure_ascii=False)
        )
    return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}


def repository_metadata(argv):
    # 总管只核对项目身份和开发基线，具体代码查询交给需求负责人。
    if len(argv) < 4 or argv[1] != "-C":
        return False
    tail = argv[3:]
    if tail in (["remote", "-v"], ["remote", "get-url", "origin"],
                ["rev-parse", "--show-toplevel"], ["rev-parse", "HEAD"]):
        return True
    ref = r"(?:origin/)?[a-zA-Z0-9][a-zA-Z0-9._/-]*"
    if len(tail) == 2 and tail[0] == "rev-parse":
        return bool(re.fullmatch(ref, tail[1]))
    if len(tail) == 3 and tail[:2] == ["fetch", "origin"]:
        return bool(re.fullmatch(ref, tail[2])) and not tail[2].startswith("origin/")
    return False


def command_arguments(command):
    if not isinstance(command, str):
        return None
    try:
        argv = shlex.split(command)
    except (ValueError, TypeError):
        return None
    if not argv or any(arg in {";", "&&", "||", "|", "&", ">", ">>", "<", "<<"} for arg in argv):
        return None
    binary = argv[0]
    if binary in {"dev-agents", str(DISPATCHER), "~/.local/bin/dev-agents"}:
        if len(argv) < 2 or argv[1] not in COMMANDS:
            return None
        argv[0] = str(DISPATCHER)
    elif binary in {"git", "/usr/bin/git"} and repository_metadata(argv):
        argv[0] = "/usr/bin/git"
        argv[2] = str(Path(argv[2]).expanduser()) if argv[2].startswith("~/") else argv[2]
    else:
        return None
    # 统一按参数重新引用，防止命令替换、重定向、管道等变成额外操作。
    return shlex.join(argv)


def gate(payload):
    tool = payload.get("toolCall", {})
    if not isinstance(tool, dict):
        return {"decision": "deny", "reason": DENY}
    name, args = tool.get("name"), tool.get("args", {})
    if not isinstance(args, dict):
        return {"decision": "deny", "reason": DENY}
    if name in STATUS_TOOLS:
        return {"decision": "allow"}
    if name == "run_command":
        command = command_arguments(args.get("CommandLine"))
        if command:
            return {"decision": "allow", "overwrite": {"CommandLine": command}}
    if name in {"view_file", "read_file"}:
        target = args.get("AbsolutePath") or args.get("FilePath") or args.get("path")
        try:
            if isinstance(target, str) and Path(target).is_absolute() and Path(target).resolve() in READABLE:
                return {"decision": "allow"}
        except (OSError, RuntimeError, ValueError):
            pass
    return {"decision": "deny", "reason": DENY}


def main():
    payload = json.load(sys.stdin)
    event = payload.get("hookEventName")
    if event == "PreInvocation":
        result = reminder(payload)
    elif event == "PreToolUse":
        result = gate(payload)
    elif event == "Stop":
        result = {"decision": "stop"}
    else:
        result = {}
    try:
        if event == "PreInvocation":
            controller_notifications.initialize(payload)
            if payload.get("invocationNum", 0) == 0:
                storage_lifecycle.scheduled_maintenance()
        elif event in {"PostInvocation", "Stop"}:
            controller_notifications.collect(payload)
        elif event == "PreToolUse" and result.get("decision") == "allow":
            controller_notifications.tool_message(payload)
    except Exception as error:
        # 通知失败不能影响总管的实际派活及工具约束。
        print(f"开发总管消息记录异常：{type(error).__name__}", file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
