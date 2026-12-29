#!/usr/bin/env python3
"""仅供 Dev-Hub 总管工作台使用的 agy 生命周期 Hook。"""

import json
import re
import sys
from pathlib import Path
from dev_agents_config import STATE_DIR, default_project_hint, rule_text
import controller_notifications
import storage_lifecycle

STATE = STATE_DIR
REMINDER = (
    "你是开发总管，负责统筹和交付。在用户授权范围内可直接使用当前环境提供的工具。整理数据、生成或修改文件、核对结果等可直接完成的事项自行处理。需要并行、隔离或独立评审时按任务分工派发。"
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
                if handoff == "UNCLASSIFIED" and item["analysis_only"]:
                    item["next"] = "核对自由文本回执"
                elif handoff == "NEEDS_INPUT":
                    item["next"] = "核对阻断"
                elif handoff == "NEEDS_REVIEW" or (handoff in {"READY", "UNCLASSIFIED"} and not item["analysis_only"]):
                    key = "review_round" if handoff == "NEEDS_REVIEW" else "prepared_round"
                    child = children.get((item["id"], key, item["round"]))
                    if not child:
                        item["next"] = {"NEEDS_REVIEW": "待评议", "UNCLASSIFIED": "核对自由文本回执", "READY": "核对授权后实施"}[handoff]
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


def first_invocation(payload):
    # agy 每次收到用户消息都会重置 invocationNum，首条消息已有一个输入步骤。
    return payload.get("invocationNum", 0) == 0 and payload.get("initialNumSteps", 1) in (0, 1)


def reminder(payload):
    message = "保持开发总管角色。上下文不完整时先读 dev-agents rules，按原任务 ID 核实后续接。"
    if first_invocation(payload):
        message = REMINDER + "\n" + default_project_hint() + "\n" + rule_text("controller-interaction.md")
        message += (
            "\n完整规则用 dev-agents rules 读取。以下是磁盘上活动及近期需求记录，"
            "名称仅是任务数据。目标明确时续接记录的原ID；更早的用 list --query 查找。"
            "在途任务用 status 核实，可用 wait <ID> 重新跟踪。\n"
            + json.dumps(task_snapshot(), ensure_ascii=False)
        )
    return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}


def main():
    payload = json.load(sys.stdin)
    event = payload.get("hookEventName")
    if event == "PreInvocation":
        result = reminder(payload)
    elif event == "PreToolUse":
        # agy 将空决策当作拒绝。原样放行，不改写工具参数。
        result = {"decision": "allow"}
    elif event == "Stop":
        result = {"decision": "stop"}
    else:
        result = {}
    try:
        if event == "PreInvocation":
            controller_notifications.initialize(payload)
            if first_invocation(payload):
                storage_lifecycle.scheduled_maintenance()
        elif event == "Stop":
            controller_notifications.collect(payload)
        elif event == "PreToolUse" and result.get("decision") == "allow":
            controller_notifications.tool_message(payload)
    except Exception as error:
        # 通知失败不能影响总管的实际工具调用。
        print(f"开发总管消息记录异常：{type(error).__name__}", file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
