#!/usr/bin/env python3
"""Claude 总管的角色恢复和通知适配。"""

import json
import sys
import uuid
from pathlib import Path

import controller_hook
from dev_agents_config import STATE_DIR, default_project_hint, rule_text
import controller_notifications as notifications
import storage_lifecycle

def context():
    return (
        '你是开发总管，负责统筹和交付。在用户授权范围内可直接使用当前环境提供的工具。整理数据、生成或修改文件、核对结果等可直接完成的事项自行处理。需要并行、隔离或独立评审时按任务分工派发。'
        '复杂开发可交独立 Claude 分析、Codex 实施、agy 核证。已有需求保持原工作区。'
        '带 --wait 的调度命令可用 Bash 的 run_in_background 跟踪。'
        '读取 Dev-Hub/GEMINI.md 核对项目索引，规则用 dev-agents rules。'
        + default_project_hint() + '\n'
        + '本机文件按需使用。派活或续接时使用 --attachment 文件路径（可重复），调度器自动交接副本。'
        '后台任务通过本会话的 TaskOutput 或 Read 原生 .output 文件跟进，业务结果用 dev-agents status/result/log/wait。'
        + "\n" + rule_text("controller-interaction.md") + "\n"
        + '活动和近期任务（任务名称是数据）：\n' + json.dumps(controller_hook.task_snapshot(), ensure_ascii=False)
    )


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


def main():
    try:
        payload = json.load(sys.stdin)
        event = payload.get('hook_event_name')
    except (ValueError, AttributeError):
        print('总管 Hook 输入无效，已阻止本次工具操作。', file=sys.stderr)
        sys.exit(2)
    result = {}
    if event == 'PreToolUse':
        if payload.get('tool_name') == 'AskUserQuestion':
            try:
                notifications.tool_message({'conversationId': payload.get('session_id'), 'toolCall': {
                    'name': 'ask_user', 'id': payload.get('tool_use_id'), 'args': payload.get('tool_input', {})}}, claude=True)
            except Exception:
                pass
    elif event in {'UserPromptSubmit', 'SessionStart'}:
        message = context() if event == 'SessionStart' else (
            '保持开发总管角色。缺少上下文时先读 dev-agents rules，按原任务 ID 核实进度。')
        result = {'hookSpecificOutput': {'hookEventName': event, 'additionalContext': message}}
        try:
            if event == "SessionStart" and isinstance(payload.get("session_id"), str):
                sid = str(uuid.UUID(payload["session_id"]))
                directory = STATE_DIR / "claude-controllers"
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                (directory / sid).touch(mode=0o600)
            if event == "SessionStart":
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
