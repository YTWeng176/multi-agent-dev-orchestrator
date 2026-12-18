"""记录总管的可见消息，并发送本机桌面通知。"""

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from contextlib import contextmanager
from pathlib import Path

from dev_agents_config import SETTINGS, STATE_DIR


@contextmanager
def database():
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = STATE_DIR / "notifications.sqlite3"
    connection = sqlite3.connect(path, timeout=2)
    path.chmod(0o600)
    connection.row_factory = sqlite3.Row
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS messages (
            fingerprint TEXT PRIMARY KEY,
            conversation TEXT NOT NULL,
            created_at TEXT NOT NULL,
            kind TEXT NOT NULL,
            body TEXT,
            is_read INTEGER NOT NULL DEFAULT 0
        );
    """)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def timestamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def fingerprint(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def transcript_messages(payload):
    path = payload.get("transcriptPath")
    if not path:
        return []
    messages = []
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if "PLANNER_RESPONSE" not in line:
                    continue
                try:
                    step = json.loads(line)
                except ValueError:
                    continue
                body = step.get("content")
                if (step.get("type") != "PLANNER_RESPONSE" or step.get("source") != "MODEL"
                        or step.get("status") != "DONE" or not isinstance(body, str) or not body.strip()):
                    continue
                created = step.get("created_at") or step.get("step_index")
                key = fingerprint(payload["conversationId"], "message", created, body)
                messages.append((key, str(step.get("created_at") or timestamp()), "message", body.strip()))
    except OSError:
        return []
    return messages


def remember(connection, conversation, messages, *, historical=False):
    added = []
    for key, created, kind, body in messages:
        cursor = connection.execute(
            "INSERT OR IGNORE INTO messages (fingerprint, conversation, created_at, kind, body) VALUES (?, ?, ?, ?, ?)",
            (key, conversation, created, kind, None if historical else body),
        )
        if cursor.rowcount and not historical:
            added.append((kind, body))
    return added


def initialize(payload):
    conversation = payload.get("conversationId")
    path = payload.get("transcriptPath")
    if not conversation or not path or not Path(path).is_file():
        return
    with database() as connection:
        new = connection.execute("INSERT OR IGNORE INTO conversations VALUES (?)", (conversation,))
        if new.rowcount:
            remember(connection, conversation, transcript_messages(payload), historical=True)


def collect(payload):
    conversation = payload.get("conversationId")
    if not conversation:
        return
    messages = transcript_messages(payload)
    if not messages:
        return
    with database() as connection:
        new = connection.execute("INSERT OR IGNORE INTO conversations VALUES (?)", (conversation,))
        if new.rowcount:
            # 安装到已经开始的会话也只通知本次最新消息。
            remember(connection, conversation, messages[:-1], historical=True)
            messages = messages[-1:]
        added = remember(connection, conversation, messages)
    send_desktop(added)


def tool_message(payload):
    tool = payload.get("toolCall", {})
    name = tool.get("name")
    if name not in {"ask_user", "ask_user_question", "request_user_input", "notify_user"}:
        return
    conversation = payload.get("conversationId")
    if not conversation:
        return
    args = tool.get("args", {})
    kind = "message" if name == "notify_user" else "question"
    body = next((value for key, value in args.items()
                 if key.lower() in {"message", "question", "questions", "prompt", "title"} and value), None)
    if not isinstance(body, str):
        body = json.dumps(body, ensure_ascii=False) if body else "总管有新消息，请查看当前会话。"
    key = fingerprint(conversation, name, tool.get("id") or payload.get("stepIdx"), body)
    with database() as connection:
        added = remember(connection, conversation, [(key, timestamp(), kind, body)])
    send_desktop(added)


def send_desktop(messages):
    if not messages or not SETTINGS.get("desktop_notifications", True):
        return
    kind, body = messages[-1]
    title = "开发总管 · 待确认" if kind == "question" else "开发总管 · 新消息"
    preview = " ".join(body.split())[:150] if SETTINGS.get("notification_preview", True) else "请查看总管会话或消息记录"
    if len(messages) > 1:
        preview = f"{len(messages)} 条新消息 · {preview}"
    try:
        if sys.platform == "darwin":
            sound = str(SETTINGS.get("notification_sound", "Glass") or "")
            script = '''
on run argv
    if item 3 of argv is "" then
        display notification (item 2 of argv) with title (item 1 of argv)
    else
        display notification (item 2 of argv) with title (item 1 of argv) sound name (item 3 of argv)
    end if
end run
'''
            subprocess.run(["/usr/bin/osascript", "-e", script, title, preview, sound],
                           capture_output=True, timeout=3, check=True)
        elif shutil.which("notify-send"):
            subprocess.run(["notify-send", title, preview], capture_output=True, timeout=3, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"开发总管桌面通知失败：{type(error).__name__}", file=sys.stderr)


def inbox(limit, unread=False, mark_read=False):
    with database() as connection:
        condition = "AND is_read = 0" if unread else ""
        rows = [dict(row) for row in connection.execute(
            f"SELECT fingerprint, conversation, created_at, kind, body, is_read FROM messages "
            f"WHERE body IS NOT NULL {condition} ORDER BY rowid DESC LIMIT ?", (limit,))]
        if mark_read:
            connection.executemany("UPDATE messages SET is_read = 1 WHERE fingerprint = ?",
                                   [(row["fingerprint"],) for row in rows])
        for row in rows:
            row["is_read"] = bool(row["is_read"] or mark_read)
            row.pop("fingerprint")
        return rows
