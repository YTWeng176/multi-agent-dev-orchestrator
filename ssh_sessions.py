"""通过 OpenSSH 主连接复用用户在终端完成的认证，不托管密码。"""
import fcntl
import json
import hashlib
import socket
import shlex
import tempfile
import time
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


def open_terminal(script):
    # LaunchServices 冷启动会继承调用者环境。不要把调度器身份或任务环境带入用户终端。
    launch_env = {key: os.environ[key] for key in
                  ("HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL", "__CF_USER_TEXT_ENCODING")
                  if key in os.environ}
    launch_env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
    subprocess.run(["/usr/bin/open", "-g", "-b", "com.apple.Terminal", str(script)],
                   env=launch_env, timeout=10, check=True)


def worker_context(orca_coordinator=False):
    # Orca 的终端和结构化会话没有统一的 Worker 标记。仅由 orca-hub 显式发起总管预检。
    return bool(os.getenv("DEV_AGENTS_WORKER") or (not orca_coordinator and any(
        os.getenv(name) for name in ("ORCA_AGENT_SESSION_ID", "ORCA_TERMINAL_HANDLE", "ORCA_CLI_COMMAND"))))


def wait_for_login(path, alias, active, worker):
    """Only the original caller continues. Never queue a remote command for replay."""
    if active():
        return 0
    manual = f"请在本机终端执行 dev-agents ssh-login {alias}"
    if worker:
        raise ValueError(f"SSH_WAIT {alias}，交由总管在原任务续接前执行 ssh-ready")
    if sys.platform != "darwin":
        raise ValueError(manual)
    deadline = time.monotonic() + 300
    request = path.parent / (path.name + ".request")
    if request.is_symlink():
        raise ValueError("SSH 等待锁被重定向")
    with request.open("a") as lock:
        joined = False
        while time.monotonic() < deadline:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                joined = True
                time.sleep(0.5)
        else:
            raise ValueError("等待已有 SSH 登录超时，未派发")
        if active():
            return 0
        if joined:
            raise ValueError("已有 SSH 登录未完成，未重复请求或派发")
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            script = Path(tmp) / f"SSH-{alias}.command"
            failed = Path(tmp) / "failed"
            # Terminal receives only the registered alias and local paths. No task input or remote command.
            cmd = shlex.join([sys.executable, str(Path(__file__).resolve().with_name("dev-agents")),
                              "ssh-login", alias])
            script.write_text(
                "#!/bin/sh\nset -eu\n"
                f"export DEV_AGENTS_CONFIG_DIR={shlex.quote(str(CONFIG_DIR))}\n"
                f"export DEV_AGENTS_STATE_DIR={shlex.quote(str(path.parent.parent))}\n"
                f"export DEV_AGENTS_SSH_TARGET={path.name}\n"
                f"echo '请核对 SSH 目标 {alias}，仅在此窗口完成认证。'\n"
                f"if {cmd}; then echo '认证完成，可关闭此窗口。'; "
                f"else touch {shlex.quote(str(failed))}; echo '认证失败，未派发。'; exit 1; fi\n")
            script.chmod(0o700)
            print(f"等待 {alias} 的独立终端认证，最多 5 分钟，成功后自动继续", file=sys.stderr, flush=True)
            try:
                open_terminal(script)
            except (OSError, subprocess.SubprocessError) as exc:
                raise ValueError(f"无法打开独立终端，{manual}") from exc
            while time.monotonic() < deadline:
                if failed.exists():
                    raise ValueError("SSH 登录失败，未派发或自动重试")
                if active():
                    return 0
                time.sleep(0.5)
    raise ValueError("SSH 登录等待超时，未派发；请关闭未完成的登录窗口")


def guidance(settings, root):
    direct = ("已授权的普通 SSH 直接用 ssh <目标>，沿用本机 OpenSSH 配置，无需登记或 --ssh-ready。"
              "ssh-targets 只列专用堡垒机，不能据此跳过验收。遵守项目权限和环境限制。")
    aliases = optional(targets, settings, root)
    if not aliases:
        return direct
    cli = shlex.quote(str(Path(__file__).resolve().with_name("dev-agents")))
    try:
        desks = json.loads((CONFIG_DIR / "ops-desks.json").read_text())
    except (OSError, ValueError):
        desks = {}
    registered = [name for name in aliases if isinstance(desks, dict) and name in desks]
    prefix = ""
    if registered:
        prefix = (f"仅对常驻工作台别名 {', '.join(registered)} 的状态、日志统计和身份查询优先回报 OPS_REQUEST 别名 指标，"
                  "由总管安排运维角色，不从业务 Worker 另开 SSH 或自动重试。其他 SSH 任务按下列规则。")
    return (direct + prefix + f"专用堡垒机别名：{', '.join(aliases)}。仅这些别名的授权只读取证，"
            f"实际执行 {cli} ssh <别名> [只读远端命令]，菜单模式不带命令。"
            "核对脱敏结果，不只交命令。无主连接时向总管报告 SSH_WAIT <别名> 和未完成步骤，"
            "不自行认证或重放结果不明的操作，不索取或输出凭据。")


def run(settings, root, action, alias, command, keychain=False, *, orca_coordinator=False):
    info = targets(settings, root).get(alias)
    if not info:
        if not alias or alias.startswith("-") or any(c.isspace() or not c.isprintable() for c in alias):
            raise ValueError("SSH 目标无效")
        if action == "ssh":
            return subprocess.call(["/usr/bin/ssh", "-oBatchMode=yes", "--", alias, *command])
        if action == "ssh-status":
            return subprocess.call(["/usr/bin/ssh", "-O", "check", "--", alias],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0
        raise ValueError("此命令仅用于专用堡垒机。普通 SSH 请直接使用本机 ssh，派发时省略 --ssh-ready")
    target, port, path = info
    directory = path.parent
    worker = worker_context(orca_coordinator)
    if action == "ssh-login":
        if worker:
            raise ValueError(f"SSH_WAIT {alias}，只允许本人在独立本机交互终端登录")
        require_terminal()
        if os.getenv("DEV_AGENTS_SSH_TARGET", path.name) != path.name:
            raise ValueError("登录目标已变化，请重新核对")
    if action == "ssh-login" or (action == "ssh-ready" and not worker):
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

    if action == "ssh-status":
        return active()
    if action == "ssh-ready":
        status = wait_for_login(path, alias, active, worker)
        print(f"{alias} SSH 主连接已就绪", file=sys.stderr)
        return status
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
        if worker:
            raise ValueError(f"SSH_WAIT {alias}，请总管核实后通过 --ssh-ready 续接")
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
