#!/usr/bin/env python3
"""Shared host admission control for resource-intensive local commands."""

import fcntl
import json
import os
import platform
import re
import select
import signal
import stat
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
GIB = 1024 ** 3
DEFAULTS = {
    "enabled": True,
    "max_heavy_jobs": 2,
    "min_memory_gib": 3,
    "min_disk_gib": 8,
    "dual_memory_gib": 7,
    "dual_disk_gib": 15,
}
OWNER = "DEV_AGENTS_HEAVY_OWNER"


def limits(settings):
    config = settings.get("resource_limits", {})
    if not isinstance(config, dict):
        raise ValueError("resource_limits 必须是 JSON 对象")
    result = {**DEFAULTS, **config}
    if type(result["enabled"]) is not bool or type(result["max_heavy_jobs"]) is not int or result["max_heavy_jobs"] not in (1, 2):
        raise ValueError("resource_limits.enabled 必须为布尔值，max_heavy_jobs 必须为 1 或 2")
    for key in ("min_memory_gib", "min_disk_gib", "dual_memory_gib", "dual_disk_gib"):
        if type(result[key]) not in (int, float) or not 0 <= result[key] < 10000:
            raise ValueError(f"resource_limits.{key} 必须为非负数")
    return result


def environment(state_dir, settings, base=None):
    env = dict(os.environ if base is None else base)
    config = limits(settings)
    preload = "--require=" + json.dumps(str(SOURCE / "resource_preload.cjs"))
    shim = str(SOURCE / "resource_shims")
    if not config["enabled"]:
        for key in ("DEV_AGENTS_RESOURCE_ROOT", "DEV_AGENTS_RESOURCE_LIMITS", "DEV_AGENTS_RESOURCE_PYTHON", "DEV_AGENTS_RESOURCE_RUNNER", "DEV_AGENTS_REAL_GIT", OWNER):
            env.pop(key, None)
        if "NODE_OPTIONS" in env:
            env["NODE_OPTIONS"] = env["NODE_OPTIONS"].replace(preload, "").strip()
        env["PATH"] = os.pathsep.join(p for p in env.get("PATH", os.defpath).split(os.pathsep) if p != shim)
        return env
    root = Path(state_dir) / "resources"
    if not root.is_dir():
        root.mkdir(parents=True, exist_ok=True)
    for name in ("admission", "heavy-0", "heavy-1"):
        lock = root / name
        if not lock.is_file():
            lock.touch(exist_ok=True)
    env["DEV_AGENTS_RESOURCE_ROOT"] = str(root)
    env["DEV_AGENTS_RESOURCE_LIMITS"] = json.dumps(config)
    env["DEV_AGENTS_RESOURCE_PYTHON"] = sys.executable
    env["DEV_AGENTS_RESOURCE_RUNNER"] = str(SOURCE / "resource_gate.py")
    options = env.get("NODE_OPTIONS", "")
    if preload not in options:
        env["NODE_OPTIONS"] = (options + " " + preload).strip()
    path = os.pathsep.join(p for p in env.get("PATH", os.defpath).split(os.pathsep) if p != shim)
    env["DEV_AGENTS_REAL_GIT"] = shutil.which("git", path=path) or "/usr/bin/git"
    env["PATH"] = shim + os.pathsep + path
    return env


def command_output(*args):
    try:
        return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=3).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def memory_status():
    if platform.system() == "Darwin":
        output = command_output("/usr/bin/memory_pressure", "-Q")
        pages = re.search(r"system has (\d+) \(", output, re.I)
        percent = re.search(r"free percentage:\s*(\d+)%", output, re.I)
        level = command_output("/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level")
        available = int(pages[1]) * int(percent[1]) / 100 / GIB if pages and percent else None
        return available, level == "1", level in {"4", "8"}
    try:
        data = Path("/proc/meminfo").read_text()
        available = re.search(r"^MemAvailable:\s*(\d+) kB", data, re.M)
        if available:
            return int(available[1]) / 1024 ** 2, True, False
    except OSError:
        pass
    return None, False, False


def snapshot(root):
    while not root.exists():
        root = root.parent
    memory, normal, critical = memory_status()
    disk = min(shutil.disk_usage(root).free, shutil.disk_usage(Path.cwd()).free) / GIB
    return {"memory_gib": memory, "disk_gib": disk, "normal_pressure": normal, "critical_pressure": critical}


def capacity(config, resources):
    memory = resources["memory_gib"]
    if resources["critical_pressure"] or resources["disk_gib"] < config["min_disk_gib"]:
        return 0
    if memory is not None and memory < config["min_memory_gib"]:
        return 0
    if (config["max_heavy_jobs"] == 2 and resources["normal_pressure"] and memory is not None
            and memory >= config["dual_memory_gib"] and resources["disk_gib"] >= config["dual_disk_gib"]):
        return 2
    return 1


def process_alive(pid):
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def held_by_parent(env):
    try:
        return process_alive(int(env.get(OWNER, "0")))
    except ValueError:
        return False


@contextmanager
def acquire(root, config, label, owner=None):
    """Hold one shared flock until the admitted process exits (including after exec)."""
    last_notice = 0
    while True:
        if owner is not None and os.getppid() != owner:
            raise InterruptedError("等待资源的 Node 进程已退出")
        with ExitStack() as stack:
            admission = stack.enter_context((root / "admission").open("rb"))
            fcntl.flock(admission, fcntl.LOCK_EX)
            free = []
            for index in range(2):
                slot = stack.enter_context((root / f"heavy-{index}").open("rb"))
                try:
                    fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                free.append(slot)
            active = 2 - len(free)
            resources = snapshot(root) if free and active < config["max_heavy_jobs"] else None
            allowed = capacity(config, resources) if resources else 0
            if active < allowed:
                if owner is not None and os.getppid() != owner:
                    raise InterruptedError("等待资源的 Node 进程已退出")
                selected = free.pop(0)
                for slot in free:
                    fcntl.flock(slot, fcntl.LOCK_UN)
                fcntl.flock(admission, fcntl.LOCK_UN)
                if last_notice:
                    print(f"[dev-agents] 已取得资源名额：{label}", file=sys.stderr, flush=True)
                yield selected
                return
            fcntl.flock(admission, fcntl.LOCK_UN)
        now = time.monotonic()
        if not last_notice or now - last_notice >= 30:
            detail = f"运行中 {active}，上限 {config['max_heavy_jobs']}"
            if resources:
                memory = resources["memory_gib"]
                detail += f"，可用内存 {memory:.1f} GiB" if memory is not None else "，可用内存未知"
                detail += f"，磁盘剩余 {resources['disk_gib']:.1f} GiB"
            print(f"[dev-agents] 等待资源名额：{label}（{detail}）", file=sys.stderr, flush=True)
            last_notice = now
        time.sleep(1)



def watch_owner(owner, ready):
    """The watcher retains the inherited flock until the original Node PID exits."""
    if hasattr(os, "pidfd_open"):
        try:
            descriptor = os.pidfd_open(owner)
        except OSError:
            pass
        else:
            os.write(ready, b"1")
            os.close(ready)
            select.select([descriptor], [], [])
            return
    if hasattr(select, "kqueue"):
        queue = select.kqueue()
        try:
            event = select.kevent(owner, filter=select.KQ_FILTER_PROC,
                                  flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                  fflags=select.KQ_NOTE_EXIT)
            queue.control([event], 0, 0)
        except OSError:
            queue.close()
        else:
            os.write(ready, b"1")
            os.close(ready)
            queue.control(None, 1)
            return
    os.write(ready, b"1")
    os.close(ready)
    while process_alive(owner):
        time.sleep(0.5)


def lease_node(owner):
    # Only the direct Node parent can request a lease. It keeps its original PID.
    if owner <= 0 or os.getppid() != owner:
        raise InterruptedError("Node 进程已退出或资源请求无效")
    root = Path(os.environ["DEV_AGENTS_RESOURCE_ROOT"])
    config = json.loads(os.environ["DEV_AGENTS_RESOURCE_LIMITS"])
    label = os.environ.get("DEV_AGENTS_RESOURCE_LABEL", "node")
    with acquire(root, config, label, owner):
        # fork shares the locked open-file description; closing the helper's copy
        # after handshake leaves the watcher holding the slot for the Node lifetime.
        read_fd, write_fd = os.pipe()
        try:
            watcher = os.fork()
        except OSError:
            os.close(read_fd)
            os.close(write_fd)
            raise
        if watcher == 0:
            os.close(read_fd)
            for fd in (0, 1, 2):
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                watch_owner(owner, write_fd)
            finally:
                os._exit(0)
        os.close(write_fd)
        try:
            if os.read(read_fd, 1) != b"1" or os.getppid() != owner:
                try:
                    os.kill(watcher, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                raise InterruptedError("Node 资源名额未成功交接")
        finally:
            os.close(read_fd)


def execute(argv, env=None):
    env = dict(os.environ if env is None else env)
    if not argv:
        raise ValueError("请提供要执行的命令")
    root = env.get("DEV_AGENTS_RESOURCE_ROOT")
    if not root or held_by_parent(env):
        os.execvpe(argv[0], argv, env)
    config = json.loads(env["DEV_AGENTS_RESOURCE_LIMITS"])
    label = env.pop("DEV_AGENTS_RESOURCE_LABEL", Path(argv[0]).name)
    with acquire(Path(root), config, label) as slot:
        env[OWNER] = str(os.getpid())
        os.set_inheritable(slot.fileno(), True)
        os.execvpe(argv[0], argv, env)



def reads_archive_stream(name, args):
    # The producer owns admission in a streaming pipeline. A consumer must be
    # able to start even when that producer holds the only heavy slot.
    try:
        stdin = os.fstat(0)
    except OSError:
        return False
    if not (stat.S_ISFIFO(stdin.st_mode) or stat.S_ISSOCK(stdin.st_mode)):
        return False
    if name == "zip":
        return "-@" in args or "-" in args[1:]
    reading = False
    archive = None
    for index, arg in enumerate(args):
        following = args[index + 1] if index + 1 < len(args) else None
        if arg in {"--extract", "--get", "--list"}:
            reading = True
        elif arg == "--file":
            archive = following
        elif arg.startswith("--file="):
            archive = arg.partition("=")[2]
        elif (arg.startswith("-") and not arg.startswith("--") and arg != "-") or (index == 0 and re.fullmatch(r"[a-zA-Z]+", arg)):
            flags = arg.lstrip("-")
            options, separator, attached = flags.partition("f")
            reading = reading or "x" in options or "t" in options
            if separator:
                archive = attached or following
    if not reading:
        return False
    if archive in (None, "-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"):
        return True
    try:
        source = os.stat(archive)
        return (source.st_dev, source.st_ino) == (stdin.st_dev, stdin.st_ino)
    except OSError:
        return False


def native_command(name, args):
    shim = str(SOURCE / "resource_shims")
    path = os.pathsep.join(p for p in os.environ.get("PATH", os.defpath).split(os.pathsep) if p != shim)
    binary = shutil.which(name, path=path)
    if not binary:
        raise ValueError(f"找不到 {name}")
    argv = [binary, *args]
    if args and not reads_archive_stream(name, args) and not any(
            arg in {"--help", "--version"} or (name == "zip" and arg == "-h") for arg in args):
        execute(argv)
    os.execv(binary, argv)


if __name__ == "__main__":
    try:
        name = Path(sys.argv[0]).name
        if name in {"tar", "zip"}:
            native_command(name, sys.argv[1:])
        elif len(sys.argv) == 3 and sys.argv[1] == "--lease-node":
            lease_node(int(sys.argv[2]))
        else:
            execute(sys.argv[1:])
    except (OSError, ValueError) as exc:
        sys.exit(f"dev-agents：{exc}")
