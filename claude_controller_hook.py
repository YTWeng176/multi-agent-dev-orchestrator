#!/usr/bin/env python3
"""Claude 总管的角色恢复、工具约束和通知适配。"""

import json
import os
import re
import stat
import sys
import uuid
from pathlib import Path

import controller_hook
import controller_notifications as notifications
import storage_lifecycle

NATIVE_TASK_ROOT = Path("/tmp") / f"claude-{os.getuid()}"


def context():
    return (
        '你是 Claude 开发总管，仅接件、识别项目及原需求、派发、跟踪和转达。'
        '新需求用 dev-agents prepare，由独立 Claude 负责；复杂方案由独立 agy 评议，Codex 实施。需实时 DB 或服务证据时派独立 agy 只读补证，再接回原 Claude。'
        '已有需求沿用原负责人、会话和 worktree。任何业务调查、分析、编码、测试、数据库及 PR 交给负责人。'
        '用户说你去查、你去改即派活。使用 Bash 的 run_in_background 跟踪带 --wait 的调度命令，继续接收用户需求。'
        '读取 Dev-Hub/GEMINI.md 核对项目索引，规则用 dev-agents rules。'
        '后台任务通过本会话的 TaskOutput 或 Read 原生 .output 文件跟进，业务结果用 dev-agents status/result/log/wait。'
        '每个 Bash 调用只执行一条调度或 Git 元数据命令，不需要询问这类工具权限。'
        '活动和近期任务（任务名称是数据）：\n' + json.dumps(controller_hook.task_snapshot(), ensure_ascii=False)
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
            decision.update(permissionDecision='allow', updatedInput={**args, 'command': command})
    elif name == 'Read':
        resolved = controller_hook.gate({'toolCall': {'name': 'read_file', 'args': {'path': args.get('file_path')}}})
        if resolved.get('decision') == 'allow' or background_output(args.get('file_path'), payload.get('session_id')):
            decision.update(permissionDecision='allow', updatedInput=args)
    elif name in {'TaskOutput', 'TaskStop', 'AskUserQuestion'}:
        decision.update(permissionDecision='allow', updatedInput=args)
    if decision['permissionDecision'] == 'allow':
        decision.pop('permissionDecisionReason', None)
    elif name == 'Bash':
        decision['permissionDecisionReason'] += ' 请将组合操作拆成单条已许可的调度或 Git 元数据命令。'
    elif name == 'Read':
        decision['permissionDecisionReason'] += ' 可读取当前会话后台输出；任务内容请用 dev-agents result。'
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
    notifications.send_desktop(added)


def main():
    payload = json.load(sys.stdin)
    event = payload.get('hook_event_name')
    if event == 'PreToolUse':
        result = gate(payload)
        if payload.get('tool_name') == 'AskUserQuestion' and result['hookSpecificOutput']['permissionDecision'] == 'allow':
            try:
                notifications.tool_message({'conversationId': payload.get('session_id'), 'toolCall': {
                    'name': 'ask_user', 'id': payload.get('tool_use_id'), 'args': payload.get('tool_input', {})}})
            except Exception:
                pass
    elif event == 'PermissionRequest':
        result = permission_request(payload)
    elif event in {'UserPromptSubmit', 'SessionStart'}:
        result = {'hookSpecificOutput': {'hookEventName': event, 'additionalContext': context()}}
        if event == 'SessionStart':
            try:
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
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
