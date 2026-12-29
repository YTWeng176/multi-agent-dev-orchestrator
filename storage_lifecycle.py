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
        "low_disk_gib": max(1, int(configured.get("low_disk_gib", 30))),
        "low_disk_snapshot_hours": max(0.5, float(configured.get("low_disk_snapshot_hours", 0.5))),
    }


def low_disk(root):
    try:
        return shutil.disk_usage(root).free < policy()["low_disk_gib"] * 1024 ** 3
    except OSError:
        return False


def maintenance_interval(root):
    return 900 if low_disk(root) else 86400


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


def ignored_entries(worktree, git):
    # NUL 分隔保留空格、中文和特殊文件名，避免误判 Git 引用格式。
    entries = git(worktree, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching").split("\0")
    paths = []
    for entry in entries:
        if not entry:
            continue
        if not entry.startswith("!! "):
            raise ValueError("存在未提交修改或未跟踪文件")
        relative = Path(entry[3:].rstrip("/"))
        source = worktree / relative
        if relative.is_absolute() or not relative.parts or ".." in relative.parts or source.parent.resolve() != source.parent:
            raise ValueError("忽略文件路径无法安全归档")
        if source.name == ".git":
            raise ValueError("忽略文件中有嵌套 Git 工作区")
        if source.is_dir() and not source.is_symlink():
            for _, dirs, files in os.walk(source):
                if ".git" in dirs or ".git" in files:
                    raise ValueError("忽略目录中有嵌套 Git 工作区")
        paths.append(relative)
    selected = []
    selected_set = set()
    for relative in sorted(set(paths), key=lambda path: (len(path.parts), str(path))):
        if not any(parent in selected_set for parent in relative.parents):
            selected.append(relative)
            selected_set.add(relative)
    return [str(path) for path in selected]


def archive_details(root, state, git, check_worktree, merged_pr=None, unchanged_base=False):
    if not managed_worktree(root, state):
        raise ValueError("工作区路径缺失或不属于本任务")
    repo, worktree = Path(state["repo"]), Path(state["worktree"])
    check_worktree(repo, worktree)
    head = git(worktree, "rev-parse", "HEAD")
    branch = git(worktree, "symbolic-ref", "--quiet", "--short", "HEAD", missing_ok=True)
    verified_merge = False
    if merged_pr and merged_pr.get("state") == "MERGED" and merged_pr.get("mergedAt"):
        merged_head = merged_pr.get("headRefOid")
        verified_merge = merged_head == head
        if not verified_merge and merged_pr.get("headRefName") == branch and merged_head:
            # 历史本地分支可能落后于同一已合并 PR，确认旧快照已包含在合并候选中。
            verified_merge = git(worktree, "merge-base", head, merged_head, missing_ok=True) == head
    if unchanged_base and head != state.get("base_commit"):
        raise ValueError("无新增提交的回收依据已变化")
    if state["read_only"] and branch:
        raise ValueError("只读快照已切换到分支")
    if not state["read_only"]:
        closed = state.get("delivery_closed") or {}
        if not verified_merge and not unchanged_base and (closed.get("head") != head or closed.get("round") != state.get("round", 1)):
            raise ValueError("没有当前候选的交付闭环记录")
        if branch != state.get("branch") and not (
                branch and verified_merge and merged_pr["headRefName"] == branch and merged_head == head):
            raise ValueError("原工作区分支已变更")
    paths = ignored_entries(worktree, git)
    preserve = paths == [".artifacts"] and (worktree / ".artifacts").is_dir() and not (worktree / ".artifacts").is_symlink()
    details = {"head": head, "branch": branch, "ref": f"refs/dev-agents/archives/{state['id']}",
               "artifacts": preserve, "ignored_paths": [] if preserve else paths}
    if unchanged_base:
        details["unchanged_base"] = True
    if merged_pr:
        if not verified_merge:
            raise ValueError("历史 PR 与当前候选提交不一致")
        details["merged_pr"] = {"url": merged_pr["url"], "head": head, "merged_head": merged_pr["headRefOid"],
                                "merged_at": merged_pr["mergedAt"], "base_branch": merged_pr.get("baseRefName")}
    return details


def move_ignored(source, destination, paths, *, require_all=False):
    for relative in paths:
        relative = Path(relative)
        if relative.is_absolute() or not relative.parts or ".." in relative.parts:
            raise ValueError("归档记录包含无效的相对路径")
        old, new = source / relative, destination / relative
        if not old.exists() and not old.is_symlink():
            if require_all:
                raise ValueError(f"归档期间文件发生变化：{relative}")
            continue
        if new.exists() or new.is_symlink():
            raise ValueError(f"归档恢复路径已占用：{relative}")
        if old.parent.resolve() != old.parent or new.parent.resolve() != new.parent:
            raise ValueError("归档路径经过符号链接")
        new.parent.mkdir(parents=True, exist_ok=True)
        old.rename(new)


def remove_empty_archive(path):
    if path.is_dir() and not path.is_symlink():
        for directory, _, _ in os.walk(path, topdown=False):
            Path(directory).rmdir()


def archive_worktree(job, state, details, git, save):
    repo, worktree = Path(state["repo"]), Path(state["worktree"])
    saved_artifacts = job / "archived-artifacts"
    saved_ignored = job / "archived-ignored"
    if saved_artifacts.exists() or saved_ignored.exists():
        raise ValueError("历史验收目录已存在，请先核对")
    git(repo, "update-ref", details["ref"], details["head"])
    record = dict(details, archived_at=dt.datetime.now().astimezone().isoformat(timespec="seconds"))
    if not state["read_only"]:
        state["branch"] = details["branch"]
    state["worktree_archive"] = record
    save(job / "state.json", state)
    try:
        if details["artifacts"]:
            (worktree / ".artifacts").rename(saved_artifacts)
        if details.get("ignored_paths"):
            move_ignored(worktree, saved_ignored, details["ignored_paths"], require_all=True)
        if git(worktree, "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching"):
            raise ValueError("回收前工作区出现新文件或修改")
        # Git 自身拒绝脏目录，避免强制删除。
        git(repo, "worktree", "remove", str(worktree))
    except (OSError, ValueError, subprocess.SubprocessError):
        if worktree.is_dir() and saved_artifacts.is_dir():
            saved_artifacts.rename(worktree / ".artifacts")
        if worktree.is_dir() and saved_ignored.is_dir():
            move_ignored(saved_ignored, worktree, details["ignored_paths"])
            remove_empty_archive(saved_ignored)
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
    saved_ignored = job / "archived-ignored"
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
    if saved_ignored.is_dir():
        move_ignored(saved_ignored, worktree, archive.get("ignored_paths", []))
        remove_empty_archive(saved_ignored)
    archive["restored_at"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    save(job / "state.json", state)


def compress_logs(job, state):
    saved = 0
    compressed = 0
    rounds = [folder for folder in [job, *job.glob("round-*")]
              if folder.is_dir() and not folder.is_symlink()]
    attempts = [attempt for folder in rounds if not (folder / "attempts").is_symlink()
                for attempt in (folder / "attempts").glob("*")]
    for folder in [*rounds, *attempts]:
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


def maintenance_due(marker, root):
    try:
        return time.time() - marker.stat().st_mtime >= maintenance_interval(root)
    except FileNotFoundError:
        return True


def scheduled_maintenance():
    if not policy()["automatic"]:
        return
    marker = STATE_DIR / "storage-maintenance.json"
    if not maintenance_due(marker, STATE_DIR):
        return
    subprocess.Popen([sys.executable, str(SOURCE / "dev-agents"), "storage", "--apply", "--scheduled"],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
