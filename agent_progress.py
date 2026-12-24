"""Extract public progress and session identity from local CLI event streams."""
import json
import os
import re


def deadline(base, adaptive, last, waiting):
    """Seconds from the beginning of the round, including automatic retries."""
    if not adaptive:
        return base
    window = min(base, 1200 if waiting else 600)
    return min(base * 2, max(base, last + window))


class Progress:
    def __init__(self, backend, expected=None):
        self.backend = backend
        self.expected = expected
        self.session = None
        self.conflict = False
        self.last = 0
        self.text = ""
        self.pending = set()
        self.background = False
        self.details = {}
        self.step = None

    @property
    def waiting(self):
        return self.background or bool(self.pending)

    def identify(self, value):
        if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,199}", value):
            return
        if value != (self.expected or self.session or value):
            self.conflict = True
        self.session = None if self.conflict else value

    def note(self, value, append=False):
        if isinstance(value, str) and value.strip():
            self.text = ((self.text if append else "") + value)[-4096:]

    def tool(self, key, done):
        key = str(key)
        if done:
            self.pending.discard(key)
        else:
            self.pending.add(key)

    def feed(self, event, elapsed):
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if self.backend == "codex":
            if kind == "thread.started":
                self.identify(event.get("thread_id"))
            item = event.get("item")
            if kind not in ("item.started", "item.completed", "item.updated") or not isinstance(item, dict):
                return
            if item.get("type") == "agent_message":
                self.note(item.get("text"))
            elif item.get("type") in ("command_execution", "tool_call", "mcp_tool_call", "file_change", "web_search"):
                self.tool(item.get("id"), kind == "item.completed")
            else:
                return
        elif self.backend == "agy":
            if event.get("event") == "init":
                self.identify(event.get("conversation_id"))
            result = event.get("result")
            if event.get("event") == "result" and isinstance(result, dict):
                self.identify(result.get("conversation_id"))
                if result.get("status") == "SUCCESS":
                    self.note(result.get("response"))
                return result
            step = event.get("step_update")
            if not isinstance(step, dict):
                return
            index = step.get("step_index")
            if step.get("step_type") == "tool":
                self.details["tool_started"] = True
                done = step.get("state") == "DONE"
                self.tool(index, done)
                if done and isinstance(step.get("tool_info"), dict) and "output" in step["tool_info"]:
                    self.details["tool_executed"] = True
            elif step.get("step_type") == "agent_response":
                self.note(step.get("text_delta"), index == self.step)
                self.step = index
            else:
                return
        else:
            if kind == "system" and event.get("subtype") == "init":
                self.identify(event.get("session_id"))
                return
            if kind == "result" or "result" in event:
                self.identify(event.get("session_id"))
                if not event.get("is_error"):
                    self.note(event.get("result"))
            elif kind == "system" and event.get("subtype") == "background_tasks_changed":
                self.background = bool(event.get("tasks"))
            elif kind in ("assistant", "user"):
                message = event.get("message")
                blocks = message.get("content") if isinstance(message, dict) else None
                if not isinstance(blocks, list):
                    return
                for block in blocks:
                    if not isinstance(block, dict):
                        continue
                    if kind == "assistant" and block.get("type") == "text":
                        self.note(block.get("text"))
                    elif block.get("type") == "tool_use":
                        self.tool(block.get("id"), False)
                    elif block.get("type") == "tool_result":
                        self.tool(block.get("tool_use_id"), True)
                    else:
                        continue
                    self.last = elapsed
                return
            elif kind != "tool_progress" and not (
                    kind == "system" and event.get("subtype") in ("task_started", "task_notification", "task_updated")):
                return
        self.last = elapsed

    def line(self, line, elapsed):
        try:
            value = json.loads(line)
        except (ValueError, RecursionError):
            return
        for event in value if isinstance(value, list) else [value]:
            result = self.feed(event, elapsed)
            if result is not None:
                return result

    def drain(self, stream, elapsed, eof):
        # Read only bytes present at poll time. A partial record belongs to the next poll.
        end = os.fstat(stream.fileno()).st_size
        while stream.tell() < end:
            offset = stream.tell()
            line = stream.readline()
            if not line or (not eof and not line.endswith(b"\n")):
                stream.seek(offset)
                break
            result = self.line(line, elapsed)
            if result is not None:
                return result
