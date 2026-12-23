#!/usr/bin/env python3
"""Claude 总管的角色恢复、工具约束和通知适配。"""

import json
import os
import re
import stat
import shlex
import signal
import sys
import uuid
from pathlib import Path

import controller_hook
from attachments import human_image_sources, stage_user_image
from dev_agents_config import DISPATCHER, STATE_DIR, WORKSPACE, default_project_hint, rule_text
import controller_notifications as notifications
import storage_lifecycle

NATIVE_TASK_ROOT = Path("/tmp") / f"claude-{os.getuid()}"


def context():
    return (
        '你是 Claude 开发总管，仅接件、识别项目及原需求、派发、跟踪和转达。'
        '新需求默认由独立 Claude 负责；日志告警、实时 DB/生效配置、服务和 GitHub PR/Git 历史等需命令取证的只读新需求优先 prepare --owner agy --analysis-only，主动核实现场。用户指定 Claude 或已有 Claude 负责人时，独立 agy 可并行补证再接回原负责人。复杂方案由另一模型评议，默认 Codex 实施；用户点名实施 Agent 时用 implement --backend 指定。'
        '已有需求沿用原负责人、会话和 worktree。任何业务调查、分析、编码、测试、数据库及 PR 交给负责人。'
        '用户说你去查、你去改即派活。使用 Bash 的 run_in_background 跟踪带 --wait 的调度命令，继续接收用户需求。'
        '读取 Dev-Hub/GEMINI.md 核对项目索引，规则用 dev-agents rules。'
        + default_project_hint() + '\n'
        + '用户直接提供的图片可以 Read。派活或续接时使用 --attachment 原图片路径（可重复），调度器自动交接副本。'
        '后台任务通过本会话的 TaskOutput 或 Read 原生 .output 文件跟进，业务结果用 dev-agents status/result/log/wait。'
        '每个 Bash 调用只执行一条调度、Git 或 GitHub 状态命令，不需要询问这类工具权限。'
        + "\n" + rule_text("controller-interaction.md") + "\n"
        + '活动和近期任务（任务名称是数据）：\n' + json.dumps(controller_hook.task_snapshot(), ensure_ascii=False)
    )


def background_output(path, session_id):
    """只允许读取当前 Claude 会话原生 Bash 后台任务的输出文件。"""
    if not isinstance(path, str) or not isinstance(session_id, str):
        return False
    try:
        if str(uuid.UUID(session_id)) != session_id:
            return False
        candidate = Path(path)
        if not candidate.is_absolute() or candidate.is_symlink():
            return False
        if NATIVE_TASK_ROOT.is_symlink():
            return False
        root = NATIVE_TASK_ROOT.resolve(strict=True)
        if root.stat().st_uid != os.getuid():
            return False
        resolved = candidate.resolve(strict=True)
        parts = resolved.relative_to(root).parts
        if len(parts) != 4 or parts[1:3] != (session_id, "tasks"):
            return False
        if not re.fullmatch(r"[A-Za-z0-9_-]+\.output", parts[3]):
            return False
        info = resolved.stat()
        return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
    except (OSError, RuntimeError, ValueError):
        return False


def attachment_command(command, payload):
    argv = shlex.split(command)
    if argv[0] != str(DISPATCHER):
        return command
    if len(argv) < 2 or argv[1] not in {"prepare", "resume", "defer", "plan-review"}:
        return command if not any(arg == "--attachment" or arg.startswith("--attachment=") for arg in argv) else None
    # 只交接本轮任务书里明确引用的历史用户图片或显式指定的图片。
    sources = human_image_sources(payload)
    supplied = []
    index = 2
    while index < len(argv):
        arg = argv[index]
        if arg == "--attachment" or arg.startswith("--attachment="):
            if arg == "--attachment":
                if index + 1 == len(argv):
                    return None
                requested = argv[index + 1]
                end = index + 2
            else:
                requested = arg.partition("=")[2]
                end = index + 1
            staged = stage_user_image(payload, requested, WORKSPACE, sources)
            if not staged:
                return None
            supplied.append(staged)
            del argv[index:end]
            continue
        index += 1
    for source in sources:
        if any(source in arg for arg in argv[2:]):
            staged = stage_user_image(payload, source, WORKSPACE, sources)
            if staged:
                supplied.append(staged)
    for path in dict.fromkeys(supplied):
        argv += ["--attachment", path]
    return shlex.join(argv)

def gate(payload):
    name = payload.get('tool_name')
    args = payload.get('tool_input', {})
    decision = {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                'permissionDecisionReason': controller_hook.DENY}
    if not isinstance(args, dict):
        return {'hookSpecificOutput': decision}
    if name == 'Bash':
        command = controller_hook.command_arguments(args.get('command'), payload.get('cwd'))
        if command:
            command = attachment_command(command, payload)
            if not command:
                decision['permissionDecisionReason'] = '附件无法核实为当前会话用户提供的图片，请核对用户图片路径并使用 --attachment。'
        if command:
            decision.update(permissionDecision='allow', updatedInput={**args, 'command': command})
    elif name == 'Read':
        resolved = controller_hook.gate({'toolCall': {'name': 'read_file', 'args': {'path': args.get('file_path')}}})
        if resolved.get('decision') == 'allow' or background_output(args.get('file_path'), payload.get('session_id')):
            decision.update(permissionDecision='allow', updatedInput=args)
        else:
            staged = stage_user_image(payload, args.get('file_path'), WORKSPACE)
            if staged:
                decision.update(permissionDecision='allow', updatedInput={**args, 'file_path': staged})
    elif name in {'TaskOutput', 'TaskStop', 'AskUserQuestion'}:
        decision.update(permissionDecision='allow', updatedInput=args)
    if decision['permissionDecision'] == 'allow':
        decision.pop('permissionDecisionReason', None)
    elif name == 'Bash' and decision['permissionDecisionReason'] == controller_hook.DENY:
        decision['permissionDecisionReason'] += ' 请将组合操作拆成单条已许可的调度、Git 或 GitHub 状态命令。'
    elif name == 'Read':
        decision['permissionDecisionReason'] += ' 可读取当前会话后台输出及用户直接提供的图片；任务内容请用 dev-agents result。'
    return {'hookSpecificOutput': decision}


def permission_request(payload):
    checked = gate(payload)['hookSpecificOutput']
    if checked['permissionDecision'] == 'allow':
        decision = {'behavior': 'allow', 'updatedInput': checked.get('updatedInput', payload.get('tool_input', {}))}
    else:
        decision = {'behavior': 'deny', 'message': checked['permissionDecisionReason']}
    return {'hookSpecificOutput': {'hookEventName': 'PermissionRequest', 'decision': decision}}


def record_stop(payload):
    body = payload.get('last_assistant_message')
    conversation = payload.get('session_id')
    if not isinstance(body, str) or not body.strip() or not conversation:
        return
    transcript = payload.get('transcript_path')
    marker = None
    if transcript:
        try:
            with Path(transcript).open(encoding='utf-8', errors='replace') as stream:
                for line in stream:
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if item.get('type') == 'assistant':
                        marker = item.get('uuid') or item.get('timestamp')
        except OSError:
            pass
    key = notifications.fingerprint(conversation, 'claude-stop', marker, body)
    with notifications.database() as connection:
        connection.execute("INSERT OR IGNORE INTO conversations (id) VALUES (?)", (conversation,))
        added = notifications.remember(connection, conversation, [(key, notifications.timestamp(), 'message', body)])
    notifications.send_desktop(added, claude_session=conversation)


def guard_timeout(_signum, _frame):
    raise TimeoutError("总管权限校验超时")


def main():
    try:
        payload = json.load(sys.stdin)
        event = payload.get('hook_event_name')
    except (ValueError, AttributeError):
        print('总管 Hook 输入无效，已阻止本次工具操作。', file=sys.stderr)
        sys.exit(2)
    if event in {'PreToolUse', 'PermissionRequest'}:
        signal.signal(signal.SIGALRM, guard_timeout)
        signal.alarm(7)
    if event == 'PreToolUse':
        try:
            result = gate(payload)
        except Exception as error:
            print(f'总管 Hook 无法核对工具许可：{type(error).__name__}', file=sys.stderr)
            sys.exit(2)
        if payload.get('tool_name') == 'AskUserQuestion' and result['hookSpecificOutput']['permissionDecision'] == 'allow':
            try:
                notifications.tool_message({'conversationId': payload.get('session_id'), 'toolCall': {
                    'name': 'ask_user', 'id': payload.get('tool_use_id'), 'args': payload.get('tool_input', {})}}, claude=True)
            except Exception:
                pass
    elif event == 'PermissionRequest':
        try:
            result = permission_request(payload)
        except Exception as error:
            print(f'总管 Hook 无法核对权限：{type(error).__name__}', file=sys.stderr)
            sys.exit(2)
    elif event in {'UserPromptSubmit', 'SessionStart'}:
        result = {'hookSpecificOutput': {'hookEventName': event, 'additionalContext': context()}}
        try:
            if event == "SessionStart" and isinstance(payload.get("session_id"), str):
                sid = str(uuid.UUID(payload["session_id"]))
                directory = STATE_DIR / "claude-controllers"
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                (directory / sid).touch(mode=0o600)
            storage_lifecycle.scheduled_maintenance()
        except Exception:
            pass
    elif event == 'Stop':
        try:
            record_stop(payload)
        except Exception as error:
            print(f'Claude 总管通知失败：{type(error).__name__}', file=sys.stderr)
        result = {}
    else:
        result = {}
    signal.alarm(0)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
