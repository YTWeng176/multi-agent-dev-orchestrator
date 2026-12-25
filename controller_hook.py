#!/usr/bin/env python3
"""仅供 Dev-Hub 总管工作台使用的 agy 生命周期 Hook。"""

import json
import re
import shlex
import shutil
import sys
from pathlib import Path
from urllib.parse import urlsplit
from dev_agents_config import DISPATCHER, STATE_DIR, WORKSPACE, SOURCE, rule_path, default_project_hint, rule_text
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
            rule_path("controller-interaction.md").resolve(),
            (SOURCE / "README.md").resolve()}
REMINDER = (
    "你是 Dev-Hub 总管，只接件、识别项目及原需求ID、派活、跟踪、转达结论和核对交付状态。"
    "无论对话多长、用户说你去查或改，新需求交给独立 agy；已有需求按原负责人续接；复杂方案走独立评议，实施/实测/PR 默认交给 Codex；用户点名 Claude、agy 或 Codex 时用 implement --backend 指定。"
    "业务源码、服务器、DB、GitHub 写操作、测试和方案分析由负责人操作。"
    "补充优先用原需求ID resume，运行中用 defer，等回报后 resume --pending；"
    "发现待补充先处理再 implement。仅交付受阻时用 implement <原需求ID> --continue-delivery --wait 续接原实施 Agent。"
    "用户询问漏看的消息时用 notifications --unread 查看本机消息记录。"
    "真实验收与独立评审完成时用 delivery 原需求ID --pr <链接> --evidence <验收证据> 登记候选，合并后自动识别。"
    "对历史需求用 list --query 查找。"
    "无工具的实施任务和失败的本机 Claude 方案评议由调度器自动恢复，"
    "用 status 查看 recovery 和当前 backend；原历史失败按原需求ID续接。"
    "用户要求查看报告、任务或验收文件时可直接用 code 打开已有文件，"
    "用 open 打开 GitHub PR 链接。"
)
DENY = (
    "总管工具仅负责派活与跟进。请用 dev-agents prepare/resume/defer/plan-review/implement "
    "交由原需求负责人或独立 Agent 执行；查看进度用 list/status/result/log/wait。"
    "打开已有文件用 code，打开 GitHub PR 用 open。"
)


def task_snapshot(actionable=False):
    records = []
    for path in STATE.glob("jobs/*/state.json"):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            queue = path.with_name("pending.json")
            pending = len(json.loads(queue.read_text())) if queue.is_file() else 0
            if state.get("handoff_status") == "INVALID" and state["status"] == "done":
                state["status"] = "failed"
            records.append({
                "id": state["id"], "name": str(state["name"])[:140],
                "delivery_policy": state.get("delivery_policy") or 0,
                "project": Path(state.get("repo", "")).name,
                "type": state.get("purpose", state["backend"]),
                "status": state["status"], "round": state.get("round", 1),
                "handoff": state.get("handoff_status", ""), "pending": pending,
                "owner": state.get("prepared_from", state.get("review_of", "")),
                "review_round": state.get("review_round"), "prepared_round": state.get("prepared_round"),
                "closed": bool(state.get("delivery_closed") or state.get("delivery_verified")),
                "failure": state.get("failure_kind"), "analysis_only": state.get("analysis_only", False),
                "updated": state.get("updated_at", state.get("created_at", "")),
            })
        except (OSError, ValueError, KeyError, TypeError):
            continue
    records.sort(key=lambda item: item["updated"], reverse=True)
    children = {}
    for item in records:
        for key in ("review_round", "prepared_round"):
            if item[key] is not None:
                children.setdefault((item["owner"], key, item[key]), item)
    active, follow, recent = [], [], []
    for item in records:
        if item["status"] in {"queued", "preparing", "running"}:
            active.append(item)
            continue
        if item["pending"]:
            item["next"] = "核对补充后续接"
        elif item["type"] == "requirement" and not item["closed"]:
            if item["status"] in {"interrupted", "failed"}:
                item["next"] = "核对失败现场"
            elif item["status"] == "done":
                handoff = item["handoff"]
                if handoff == "NEEDS_INPUT":
                    item["next"] = "核对阻断"
                elif handoff == "NEEDS_REVIEW" or (handoff == "READY" and not item["analysis_only"]):
                    key = "review_round" if handoff == "NEEDS_REVIEW" else "prepared_round"
                    child = children.get((item["id"], key, item["round"]))
                    if not child:
                        item["next"] = "待评议" if key == "review_round" else "核对授权后实施"
                    elif not child["closed"] and child["status"] not in {"queued", "preparing", "running"}:
                        item["child"] = child["id"]
                        item["updated"] = max(item["updated"], child["updated"])
                        item["next"] = ("接回意见" if key == "review_round" else "核对交付") if child["status"] == "done" else "核对子任务失败"
        if "next" in item:
            follow.append(item)
        elif item["type"] in {"requirement", "agy"}:
            recent.append(item)
    for item in records:
        for key in ("review_round", "prepared_round", "closed", "analysis_only"):
            item.pop(key)
        if not item["failure"]:
            item.pop("failure")
    follow.sort(key=lambda item: item["updated"], reverse=True)
    if actionable:
        return follow
    queued = [item for item in follow if item["pending"]]
    others = [item for item in follow if not item["pending"]]
    return active + queued + others[:8] + recent[:4]


def reminder(payload):
    message = REMINDER + "\n" + default_project_hint() + "\n" + rule_text("controller-interaction.md")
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


def editor_binary():
    return shutil.which("code") or (
        "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"
        if sys.platform == "darwin" and Path(
            "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"
        ).is_file() else None
    )


def browser_opener():
    return "/usr/bin/open" if sys.platform == "darwin" else shutil.which("xdg-open")


def matches_binary(requested, name, executable):
    if requested == name:
        return True
    try:
        return bool(executable and Path(requested).is_absolute()
                    and Path(requested).resolve() == Path(executable).resolve())
    except (OSError, RuntimeError, ValueError):
        return False


def open_files(args, cwd):
    editor = editor_binary()
    if not editor:
        return None
    options = []
    if args and args[0] in {"-r", "--reuse-window"}:
        options = [args[0]]
        args = args[1:]
    if not args or any(arg.startswith("-") for arg in args):
        return None
    files = []
    try:
        base = Path(cwd).expanduser() if isinstance(cwd, str) else WORKSPACE
        if not base.is_absolute():
            return None
        for arg in args:
            path = (base / Path(arg).expanduser()).resolve(strict=True)
            if not path.is_file() or path.suffix.lower() == ".code-workspace":
                return None
            files.append(str(path))
    except (OSError, RuntimeError, ValueError):
        return None
    return [editor, *options, *files]


def github_pr_url(value):
    if any(character.isspace() or ord(character) < 32 for character in value):
        return False
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    return (url.scheme == "https" and url.netloc.lower() == "github.com"
            and bool(re.fullmatch(
                r"/[a-zA-Z0-9-]+/(?!\.{1,2}/)[a-zA-Z0-9_.-]+/pull/[1-9][0-9]*(?:/(?:files|checks|commits))?/?",
                url.path)))


def github_metadata(argv):
    # 仅接受显式仓库和结构化状态字段，不允许正文、评论、日志、别名或任意 API。
    action = tuple(argv[1:3])
    fields = {
        "pr": {"number", "title", "url", "state", "isDraft", "mergedAt", "mergeable", "mergeStateStatus",
               "headRefName", "baseRefName", "headRefOid", "reviewDecision", "statusCheckRollup", "updatedAt"},
        "issue": {"number", "title", "url", "state", "updatedAt"},
        "run": {"databaseId", "status", "conclusion", "url", "headSha", "workflowName", "createdAt", "updatedAt"},
    }
    if len(action) != 2 or action[0] not in fields or action[1] not in {"list", "view", "checks"}:
        return False
    allowed = fields[action[0]]
    if action[1] == "checks":
        if action[0] != "pr":
            return False
        allowed = {"name", "state", "bucket", "link", "workflow", "startedAt", "completedAt"}
    options = {}
    for arg in argv[3:]:
        if arg in {"-R", "--repo", "--json", "--limit", "--state"}:
            if options.get("waiting"):
                return False
            options["waiting"] = "--repo" if arg == "-R" else arg
        else:
            key = options.pop("waiting", "number")
            if key in options:
                return False
            options[key] = arg
    if "waiting" in options or not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*", options.get("--repo", "")):
        return False
    if "--json" in options and not set(options["--json"].split(",")) <= allowed:
        return False
    if action[1] == "list":
        return ("number" not in options and bool(re.fullmatch(r"[1-9][0-9]?|100", options.get("--limit", "30")))
                and options.get("--state", "all") in {"all", "open", "closed", "merged"})
    return ("--state" not in options and "--limit" not in options and
            bool(re.fullmatch("[1-9][0-9]*", options.get("number", ""))) and
            ("--json" in options or action[1] == "checks"))


def command_arguments(command, cwd=None):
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
        if len(argv) < 2 or (argv[1] not in COMMANDS and argv[1:] not in (["--help"], ["-h"])):
            return None
        argv[0] = str(DISPATCHER)
    elif matches_binary(binary, "gh", shutil.which("gh")) and github_metadata(argv) and shutil.which("gh"):
        argv[0] = shutil.which("gh")
    elif binary in {"git", "/usr/bin/git"} and repository_metadata(argv):
        argv[0] = "/usr/bin/git"
        argv[2] = str(Path(argv[2]).expanduser()) if argv[2].startswith("~/") else argv[2]
    elif matches_binary(binary, "code", editor_binary()):
        argv = open_files(argv[1:], cwd)
    elif matches_binary(binary, "open", browser_opener()) or (sys.platform != "darwin" and binary == "xdg-open"):
        if argv[1:3] == ["-a", "Visual Studio Code"]:
            argv = open_files(argv[3:], cwd)
        elif len(argv) == 2 and github_pr_url(argv[1]) and browser_opener():
            argv = [browser_opener(), argv[1]]
        else:
            return None
    else:
        return None
    if not argv:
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
        command = command_arguments(args.get("CommandLine"), args.get("Cwd") or payload.get("cwd"))
        if command and not any(arg == "--attachment" or arg.startswith("--attachment=") for arg in shlex.split(command)):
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
