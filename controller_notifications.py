"""记录总管的可见消息，并发送本机桌面通知。"""

import base64
import hashlib
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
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
    for table, column, definition in (
        ("conversations", "expired_before", "REAL NOT NULL DEFAULT 0"),
        ("messages", "read_at", "TEXT"),
    ):
        if column not in {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}:
            try:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            except sqlite3.OperationalError:
                if column not in {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}:
                    raise
    connection.execute("UPDATE messages SET read_at = ? WHERE is_read = 1 AND read_at IS NULL", (timestamp(),))
    connection.commit()
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def timestamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def as_epoch(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return 0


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
    row = connection.execute("SELECT expired_before FROM conversations WHERE id = ?", (conversation,)).fetchone()
    expired_before = row[0] if row else 0
    for key, created, kind, body in messages:
        if expired_before and as_epoch(created) <= expired_before:
            continue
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
        new = connection.execute("INSERT OR IGNORE INTO conversations (id) VALUES (?)", (conversation,))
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
        new = connection.execute("INSERT OR IGNORE INTO conversations (id) VALUES (?)", (conversation,))
        if new.rowcount:
            # 安装到已经开始的会话也只通知本次最新消息。
            remember(connection, conversation, messages[:-1], historical=True)
            messages = messages[-1:]
        added = remember(connection, conversation, messages)
    send_desktop(added)


def tool_message(payload, *, claude=False):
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
    send_desktop(added, claude_session=conversation if claude else None)


def detached_result(folder, state):
    try:
        with (folder / "watch.lock").open("a") as watch:
            try:
                fcntl.flock(watch, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            if (folder / "watched").exists():
                return
            conversation = "job-" + state["id"]
            key = fingerprint(conversation, state["round"], "terminal")
            status = state.get("handoff_status") or state.get("review_verdict") or state["status"]
            if state["status"] != "done":
                status = state["status"]
            kind = ("question" if status == "NEEDS_INPUT" else "failed" if state["status"] != "done"
                    else "stage" if status in {"NEEDS_REVIEW", "UNCLASSIFIED"} else "task")
            body = f'{state["name"]}（{state["id"]}）第 {state["round"]} 轮回执 {status}，请核对后续步骤。'
            with database() as connection:
                added = remember(connection, conversation, [(key, timestamp(), kind, body)])
        send_desktop(added, detached=True)
    except (OSError, sqlite3.Error) as exc:
        print(f"离线回执通知失败：{type(exc).__name__}", file=sys.stderr)


def attached_iterm(session):
    """Claude 后台进程的伪终端不是用户窗口。每次按会话重新找前台 attach。"""
    if not isinstance(session, str) or not re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", session):
        return None
    rows = subprocess.check_output(
        ["/bin/ps", "-ww", "-U", str(os.getuid()), "-o", "pid=,pgid=,tpgid=,tty=,args="],
        timeout=1, text=True, errors="replace")
    matches = []
    for line in rows.splitlines():
        fields = line.split(None, 4)
        if len(fields) != 5:
            continue
        pid, group, foreground, tty, command = fields
        if group != foreground or not re.fullmatch(r"ttys[0-9]+", tty):
            continue
        match = re.fullmatch(r"(?:/[^\n]*/)?claude attach ([0-9a-f-]+)", command.strip())
        if match and match[1] in (session, session[:8]):
            matches.append((pid, tty, match[1]))
    if len(matches) != 1:
        return None
    pid, tty, target = matches[0]
    if target != session:
        # 旧快捷入口使用短 ID，同前缀不能推断归属。
        cli = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
        agents = json.loads(subprocess.check_output([cli, "agents", "--json", "--all"], timeout=2,
                                                    stderr=subprocess.DEVNULL))
        if [row.get("sessionId") for row in agents if isinstance(row, dict) and row.get("id") == target] != [session]:
            return None
    # 只核对目标进程，不记录其环境。再次确认终端和前台进程组。
    client = subprocess.check_output(["/bin/ps", "eww", "-p", pid, "-o", "pgid=,tpgid=,tty=,args="],
                                     timeout=1, text=True, errors="replace").split(None, 3)
    if (len(client) == 4 and client[0] == client[1] and client[2] == tty
            and " TERM_PROGRAM=iTerm.app " in client[3] and " ITERM_SESSION_ID=" in client[3]):
        return "/dev/" + tty
    return None


def iterm_target(session):
    if session:
        attached = attached_iterm(session)
        if attached or os.environ.get("CLAUDE_BG_BACKEND"):
            return attached
    if os.environ.get("TERM_PROGRAM") == "iTerm.app" and os.environ.get("ITERM_SESSION_ID"):
        return os.environ.get("DEV_AGENTS_CONTROLLER_TTY") or "/dev/tty"
    return None


def send_desktop(messages, *, detached=False, claude_session=None):
    if not messages or not SETTINGS.get("desktop_notifications", True):
        return
    kind, body = messages[-1]
    label = {"question": "待确认", "failed": "任务异常", "task": "任务完成", "stage": "阶段结果"}.get(kind, "新消息")
    title = "开发总管 · " + label
    preview = " ".join(body.split())[:150] if SETTINGS.get("notification_preview", True) else "请查看总管会话或消息记录"
    if len(messages) > 1:
        preview = f"{len(messages)} 条新消息 · {preview}"
    try:
        if sys.platform == "darwin":
            try:
                tty = None if detached else iterm_target(claude_session)
                if tty:
                    title_encoded = base64.b64encode(title.encode("utf-8"))
                    message_encoded = base64.b64encode(preview.encode("utf-8"))
                    sequence = b"\x1b]1337;Notification=title=" + title_encoded + b";message=" + message_encoded + b"\x07"
                    # 写入总管自己的终端，由 iTerm 发送并关联通知；Hook 的 stdout 仍供协议使用。
                    fd = os.open(tty, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK | os.O_NOFOLLOW)
                    with os.fdopen(fd, "wb", buffering=0) as terminal:
                        if not terminal.isatty() or terminal.write(sequence) != len(sequence):
                            raise OSError("无法向总管 iTerm 会话发送完整通知")
                    return
            except (OSError, ValueError, TypeError, subprocess.SubprocessError):
                pass  # 客户端退出或终端不可写时，仍投递系统提醒。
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
            connection.executemany("UPDATE messages SET is_read = 1, read_at = COALESCE(read_at, ?) WHERE fingerprint = ?",
                                   [(timestamp(), row["fingerprint"]) for row in rows])
        for row in rows:
            row["is_read"] = bool(row["is_read"] or mark_read)
            row.pop("fingerprint")
        return rows


def expire_messages(days, apply=False):
    if not (STATE_DIR / "notifications.sqlite3").is_file():
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with database() as connection:
        rows = connection.execute("""
            SELECT fingerprint, conversation, created_at FROM messages
            WHERE (body IS NULL AND julianday(created_at) < julianday(?))
               OR (is_read = 1 AND julianday(read_at) < julianday(?))
        """, (cutoff, cutoff)).fetchall()
        if not apply:
            return len(rows)
        for row in rows:
            connection.execute("INSERT OR IGNORE INTO conversations (id) VALUES (?)", (row["conversation"],))
            connection.execute("UPDATE conversations SET expired_before = MAX(expired_before, ?) WHERE id = ?",
                               (as_epoch(row["created_at"]), row["conversation"]))
            connection.execute("DELETE FROM messages WHERE fingerprint = ?", (row["fingerprint"],))
    # SQLite 的空闲页可以复用，空闲时主动收缩文件。
    if rows:
        try:
            with sqlite3.connect(STATE_DIR / "notifications.sqlite3", timeout=2) as connection:
                connection.execute("VACUUM")
        except sqlite3.OperationalError:
            pass
    return len(rows)
