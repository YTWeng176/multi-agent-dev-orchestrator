"""任务存储保留、工作区回收及恢复。"""

import datetime as dt
import gzip
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from dev_agents_config import SETTINGS, SOURCE, STATE_DIR


def policy():
    configured = SETTINGS.get("storage_retention", {})
    return {
        "automatic": bool(configured.get("automatic", True)),
        "snapshot_hours": max(1, int(configured.get("snapshot_hours", 24))),
        "closed_hours": max(1, int(configured.get("closed_hours", 24))),
        "log_days": max(1, int(configured.get("log_days", 7))),
        "notification_days": max(1, int(configured.get("notification_days", 30))),
    }


def age_hours(value):
    if not value:
        return 0
    try:
        date = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (dt.datetime.now(dt.timezone.utc) - date.astimezone(dt.timezone.utc)).total_seconds() / 3600
    except (ValueError, AttributeError):
        return 0


def managed_worktree(root, state):
    path = Path(state.get("worktree") or "")
    return path == root / "worktrees" / state["id"] and path.is_dir() and not path.is_symlink()


def archive_details(root, state, git, check_worktree):
    if not managed_worktree(root, state):
        raise ValueError("工作区路径缺失或不属于本任务")
    repo, worktree = Path(state["repo"]), Path(state["worktree"])
    check_worktree(repo, worktree)
    head = git(worktree, "rev-parse", "HEAD")
    branch = git(worktree, "symbolic-ref", "--quiet", "--short", "HEAD", missing_ok=True)
    if state["read_only"] and branch:
        raise ValueError("只读快照已切换到分支")
    if not state["read_only"]:
        closed = state.get("delivery_closed") or {}
        if closed.get("head") != head or closed.get("round") != state.get("round", 1):
            raise ValueError("没有当前候选的交付闭环记录")
        if branch != state.get("branch"):
            raise ValueError("原工作区分支已变更")
    changes = git(worktree, "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching").splitlines()
    artifacts = worktree / ".artifacts"
    preserve = changes == ["!! .artifacts/"] and artifacts.is_dir() and not artifacts.is_symlink()
    if preserve:
        # 嵌套 Git 工作区不能直接移动，它自身还有 Git 元数据引用。
        for _, dirs, files in os.walk(artifacts):
            if ".git" in dirs or ".git" in files:
                raise ValueError("验收目录中有嵌套 Git 工作区")
    elif changes:
        raise ValueError("存在修改、未跟踪文件或其他忽略文件")
    return {"head": head, "branch": branch, "ref": f"refs/dev-agents/archives/{state['id']}",
            "artifacts": preserve}


def archive_worktree(job, state, details, git, save):
    repo, worktree = Path(state["repo"]), Path(state["worktree"])
    saved_artifacts = job / "archived-artifacts"
    if saved_artifacts.exists():
        raise ValueError("历史验收目录已存在，请先核对")
    git(repo, "update-ref", details["ref"], details["head"])
    record = dict(details, archived_at=dt.datetime.now().astimezone().isoformat(timespec="seconds"))
    state["worktree_archive"] = record
    save(job / "state.json", state)
    try:
        if details["artifacts"]:
            (worktree / ".artifacts").rename(saved_artifacts)
        if git(worktree, "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching"):
            raise ValueError("回收前工作区出现新文件或修改")
        # Git 自身拒绝脏目录，避免强制删除。
        git(repo, "worktree", "remove", str(worktree))
    except (OSError, ValueError, subprocess.SubprocessError):
        if worktree.is_dir() and saved_artifacts.is_dir():
            saved_artifacts.rename(worktree / ".artifacts")
        raise
    return record


def restore_worktree(job, state, git, check_worktree, save):
    archive = state.get("worktree_archive")
    if not archive or archive.get("restored_at"):
        return
    repo, worktree = Path(state["repo"]), Path(state["worktree"])
    if (worktree != job.parent.parent / "worktrees" / state["id"]
            or archive.get("ref") != f"refs/dev-agents/archives/{state['id']}"):
        raise ValueError("归档路径或引用不属于原任务")
    saved_artifacts = job / "archived-artifacts"
    if not worktree.exists():
        if worktree.is_symlink() or git(repo, "rev-parse", "--verify", archive["ref"]) != archive["head"]:
            raise ValueError("工作区归档引用已变更")
        if archive["branch"]:
            branch_head = git(repo, "rev-parse", "--verify", "--quiet", "refs/heads/" + archive["branch"], missing_ok=True)
            if not branch_head:
                git(repo, "worktree", "add", "-b", archive["branch"], str(worktree), archive["ref"])
            elif branch_head != archive["head"]:
                raise ValueError("归档后原任务分支已变更，需核对后续接")
            else:
                git(repo, "worktree", "add", str(worktree), archive["branch"])
        else:
            git(repo, "worktree", "add", "--detach", str(worktree), archive["ref"])
    check_worktree(repo, worktree)
    if git(worktree, "rev-parse", "HEAD") != archive["head"]:
        raise ValueError("原工作区提交已变更，需核对后恢复")
    if saved_artifacts.is_dir():
        saved_artifacts.rename(worktree / ".artifacts")
    archive["restored_at"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    save(job / "state.json", state)


def compress_logs(job, state):
    saved = 0
    compressed = 0
    for folder in [job, *job.glob("round-*")]:
        if folder.is_symlink() or not folder.is_dir():
            continue
        for name in ("events.log", "stderr.log"):
            path = folder / name
            if not path.is_file() or path.is_symlink() or not path.stat().st_size:
                continue
            destination = path.with_suffix(".log.gz")
            temporary = destination.with_suffix(".tmp")
            original_size = path.stat().st_size
            with path.open("rb") as source, gzip.open(temporary, "wb", compresslevel=6) as output:
                shutil.copyfileobj(source, output)
            temporary.replace(destination)
            path.unlink()
            if state.get("log") == str(path):
                state["log"] = str(destination)
            saved += original_size - destination.stat().st_size
            compressed += 1
    return compressed, saved


def open_log(path):
    if not path.is_file():
        path = path.with_suffix(".log.gz")
    if not path.is_file():
        return None
    return gzip.open(path, "rt", encoding="utf-8", errors="replace") if path.suffix == ".gz" else path.open(
        encoding="utf-8", errors="replace")


def scheduled_maintenance():
    if not policy()["automatic"]:
        return
    marker = STATE_DIR / "storage-maintenance.json"
    try:
        if time.time() - marker.stat().st_mtime < 86400:
            return
    except FileNotFoundError:
        pass
    subprocess.Popen([sys.executable, str(SOURCE / "dev-agents"), "storage", "--apply", "--scheduled"],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
