"""通过 OpenSSH 主连接复用用户在终端完成的认证，不托管密码。"""
import fcntl
import hashlib
import socket
import os
from pathlib import Path
import re
import subprocess
import sys

from dev_agents_config import CONFIG_DIR


def targets(settings, root):
    entries = settings.get("ssh_targets", {})
    if not isinstance(entries, dict):
        raise ValueError("ssh_targets 应为别名到目标的映射")
    result = {}
    for alias, entry in entries.items():
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", alias)
                or not isinstance(entry, dict) or set(entry) - {"host", "user", "port"}):
            raise ValueError("SSH 目标仅接受安全别名和 host、user、port，禁止填写密码")
        host, user, port = entry.get("host"), entry.get("user"), entry.get("port", 22)
        if (not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host)
                or not isinstance(user, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", user)
                or type(port) is not int or not 1 <= port <= 65535):
            raise ValueError(f"SSH 目标 {alias} 的主机、用户名或端口无效")
        target = f"{user}@{host}"
        key = hashlib.sha256(f"{alias}:{target}:{port}".encode()).hexdigest()[:24]
        result[alias] = (target, port, Path(root) / "ssh" / key)
    return result


def run(settings, root, action, alias, command, keychain=False):
    info = targets(settings, root).get(alias)
    if not info:
        raise ValueError("未登记 SSH 别名，请检查本机 settings.json 的 ssh_targets")
    target, port, path = info
    directory = path.parent
    if action == "ssh-login":
        require_terminal()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.exists() and (directory.is_symlink() or directory.stat().st_uid != os.getuid()
                               or directory.stat().st_mode & 0o077):
        raise ValueError("SSH 连接目录必须由当前用户独占（0700）")
    # ControlPath 支持百分号展开，预留 OpenSSH 创建临时套接字所需的后缀空间。
    if len(os.fsencode(path)) > 85 or "%" in str(path):
        raise ValueError("SSH 连接路径过长或含百分号，请使用较短的状态目录")
    base = ["/usr/bin/ssh", "-F", "/dev/null", "-S", str(path), "-p", str(port),
            "-oStrictHostKeyChecking=yes", "-oUpdateHostKeys=no", "-oConnectTimeout=10"]
    known = CONFIG_DIR / "ssh_known_hosts"
    if known.is_file():
        if any(c in str(known) for c in '%"\\$\r\n'):
            raise ValueError("专用 known_hosts 路径含 OpenSSH 特殊字符")
        base.append(f'-oUserKnownHostsFile="{known}"')
    if action == "ssh-logout":
        return subprocess.call([*base, "-O", "exit", target])
    def active():
        return path.is_socket() and subprocess.call(
            [*base, "-O", "check", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0

    if action == "ssh-login":
        with (directory / (path.name + ".lock")).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if active():
                print("已有可用 SSH 主连接")
                return 0
            clear_stale_socket(path)
            if keychain:
                if sys.platform != "darwin":
                    raise ValueError("--keychain 仅适用于 macOS 的 SSH 私钥口令")
                base.append("-oUseKeychain=yes")
            status = subprocess.call([*base, "-MNf", "-oControlPersist=30m", "-oServerAliveInterval=30",
                                      "-oNumberOfPasswordPrompts=1", target],
                                     env=dict(os.environ, SSH_ASKPASS_REQUIRE="never"))
            return status or subprocess.call([*base, "-O", "check", target])
    if not active():
        raise ValueError(f"没有有效的 SSH 主连接，请在本机终端运行 dev-agents ssh-login {alias} 后续接原任务")
    # check 和打开通道之间可能断线，禁止 SSH 自动回退到新的 TCP 登录。
    options = ["-oBatchMode=yes", "-oProxyCommand=/usr/bin/false", "-oControlMaster=no"]
    return subprocess.call([*base, *options, "-T" if command else "-tt", target, *command])


def require_terminal():
    if (not all(stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr))
            or os.getenv("DEV_AGENTS_CONTROLLER") or os.getenv("DEV_AGENTS_WORKER")):
        raise ValueError("请在本机交互终端完成登录，禁止将密码或验证码传给任务")


def login_commands(settings):
    commands = settings.get("terminal_logins", {})
    if not isinstance(commands, dict):
        raise ValueError("terminal_logins 必须是别名到命令参数数组的映射")
    for name, args in commands.items():
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name)
                or not isinstance(args, list) or not args
                or not all(isinstance(arg, str) and arg.isprintable() for arg in args)
                or not Path(args[0]).is_absolute()):
            raise ValueError("登录入口需要安全别名和以绝对路径开头的命令参数数组")
    return commands


def terminal_login(settings, alias):
    require_terminal()
    command = login_commands(settings).get(alias)
    if not command:
        raise ValueError("未登记登录入口，请检查 terminal_logins")
    # 工具自己处理凭据和交互，调度器不捕获终端内容，不用任务工作区作为登录目录。
    return subprocess.call(command, cwd=Path.home())


def terminal_command(command):
    if not command:
        raise ValueError("tty 后需要命令及参数，仅用于非敏感交互")
    os.environ["DEV_AGENTS_WORKER"] = "tty"
    # script 在子进程中分配控制终端，不借用用户终端，不保存录屏。
    if sys.platform == "darwin":
        os.execv("/usr/bin/script", ["script", "-q", "/dev/null", *command])
    elif sys.platform.startswith("linux"):
        import shlex
        os.execv("/usr/bin/script", ["script", "-qec", "exec " + shlex.join(command), "/dev/null"])
    raise ValueError("tty 仅支持 macOS 和 Linux")

def clear_stale_socket(path):
    if not os.path.lexists(path):
        return
    if path.is_symlink() or not path.is_socket() or path.stat().st_uid != os.getuid():
        raise ValueError("控制路径被占用，未覆盖现有文件")
    original = path.stat()
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(2)
        try:
            probe.connect(str(path))
        except ConnectionRefusedError:
            if os.path.samestat(original, path.lstat()):
                path.unlink()
                return
    raise ValueError("控制连接状态不明确，未启动重复登录")


def optional(loader, *args):
    try:
        return loader(*args)
    except ValueError as exc:
        print(f"跳过无效的可选登录配置：{exc}", file=sys.stderr)
        return {}
