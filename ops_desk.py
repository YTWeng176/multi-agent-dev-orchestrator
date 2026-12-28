"""单一前台 SSH 工作台。仅处理固定只读指标，不向任务提供终端或原始日志。"""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import select
import shlex
import socket
import subprocess
import sys
import tempfile
import termios
import time
import tty

from dev_agents_config import CONFIG_DIR, SETTINGS, STATE_DIR, SOURCE
import ssh_sessions

PROBES = ("identity", "status", "logs")
ROLE = ("本轮为按需运维分析。以下是本次工作台的只读测量，按证据回答并说明范围。"
        "禁止另行登录、操作终端、发布或写入。未覆盖的需求交回总管，不能将日志样本推断为全量。")


def profile(alias):
    target = ssh_sessions.targets(SETTINGS, STATE_DIR).get(alias)
    file = CONFIG_DIR / "ops-desks.json"
    if not target or not file.is_file():
        raise ValueError("未登记运维工作台，请核对 SSH 别名和 ops-desks.json")
    data = json.loads(file.read_text())
    item = data.get(alias) if isinstance(data, dict) else None
    if (not isinstance(item, dict) or set(item) != {"identity", "project", "service"}
            or not isinstance(item["identity"], str)
            or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}@[A-Za-z0-9][A-Za-z0-9.-]{0,126}", item["identity"])
            or not all(isinstance(item[k], str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", item[k])
                       for k in ("project", "service"))):
        raise ValueError("工作台须指定目标 identity 和 Docker Compose project、service")
    stamp = hashlib.sha256((target[2].name + json.dumps(item, sort_keys=True)).encode()).hexdigest()[:20]
    folder = STATE_DIR / "ops"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
        raise ValueError("运维目录必须由本人独占")
    path = folder / stamp
    if len(os.fsencode(path)) > 100:
        raise ValueError("请使用较短的运维状态目录")
    return target, item, path


def remote_probe(item, probe):
    # 仅使用本机预登记的 Compose 标签。目标和业务命令均不取自模型的任务文本。
    identity = shlex.quote(item["identity"])
    check = f'test "$(id -un)@$(hostname)" = {identity} || exit 41'
    if probe == "identity":
        return check + '; echo verified'
    select_one = ("ids=$(docker ps -aq --filter label=com.docker.compose.project=" + item["project"]
                  + " --filter label=com.docker.compose.service=" + item["service"] + ") || exit 42; "
                  'set -- $ids; test "$#" = 1 || exit 43')
    if probe == "status":
        action = """docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.RestartCount}}' "$1" """
    elif probe == "logs":
        # 在目标端聚合；只有四个整数经过 SSH 通道。独立检查 docker 的退出状态。
        action = """lines=$(docker logs --since 15m --tail 200 "$1" 2>&1) || exit 44; """ + r"""printf '%s\n' "$lines" | awk 'NF{n++;s=tolower($0);e+=s~/error|fatal/;t+=s~/timeout|timed out/;a+=s~/agent_incomplete/}END{print n+0,e+0,t+0,a+0}'"""
    else:
        raise ValueError("未知工作台指标")
    return "; ".join((check, select_one, action))


def parse_result(probe, value):
    if probe == "identity" and value == "verified":
        return {"verified": True}
    if probe == "status" and re.fullmatch(r"(created|running|paused|restarting|removing|exited|dead) (healthy|unhealthy|starting|none) [0-9]{1,12}", value):
        state, health, restarts = value.split()
        return dict(state=state, health=health, restarts=int(restarts))
    if probe == "logs" and re.fullmatch(r"[0-9]{1,8}( [0-9]{1,8}){3}", value):
        return dict(zip(("nonempty_lines", "error_or_fatal", "timeout", "agent_incomplete"), map(int, value.split())),
                    since_minutes=15, tail=200)
    raise ValueError("指标格式异常，未转交原始输出")


def read_chunk(proc, deadline):
    if not select.select([proc.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
        raise ValueError("SSH 响应超时，停止工作台，不重放")
    block = os.read(proc.stdout.fileno(), 4096)
    if not block:
        raise ValueError("SSH 已断开，请核对授权后重新开启工作台")
    return block


def measure(proc, item, probe):
    token = secrets.token_hex(12)
    # 两段拼接以排除交互终端回显。每次取数在同一个子 shell 中先核对身份。
    script = shlex.quote(remote_probe(item, probe))
    cmd = (f"printf '\\n%s%s\\n' {token[:12]} {token[12:]}; sh -c {script}; "
           f"printf '\\n%s%s:%s\\n' {token[:12]} {token[12:]} \"$?\"\n")
    proc.stdin.write(cmd.encode())
    proc.stdin.flush()
    deadline = time.monotonic() + 25
    buf = b""
    while len(buf) < 65536:
        buf += read_chunk(proc, deadline)
        match = re.search(rb"\n" + token.encode() + rb"\n(.*?)\n" + token.encode() + rb":([0-9]+)\n",
                          buf.replace(b"\r", b""), re.S)
        if match:
            code = int(match[2])
            if code == 41:
                raise ValueError("目标身份不匹配，停止工作台")
            if code:
                return {"error": "Compose 服务未唯一匹配" if code == 43 else f"只读指标不可用（退出码 {code}）"}
            try:
                return parse_result(probe, match[1].decode().strip())
            except ValueError:
                if probe == "identity":
                    raise ValueError("无法核实目标身份，停止工作台") from None
                return {"error": "指标格式异常，未转交原始输出"}
    raise ValueError("响应超出上限，停止工作台")


def choose_target(proc, item):
    # OpenSSH 直接通过 /dev/tty 认证；收到远端交互输出后才进入菜单，不留存输入或屏幕内容。
    print(f"请在堡垒机中进入 {item['identity']}。看到目标 shell 后按 Ctrl+] 交接，只允许身份、状态及日志统计。", flush=True)
    first = read_chunk(proc, time.monotonic() + 300)
    sys.stdout.buffer.write(first)
    sys.stdout.buffer.flush()
    original = termios.tcgetattr(0)
    try:
        tty.setraw(0)
        while True:
            ready = select.select([0, proc.stdout], [], [], 300)[0]
            if not ready:
                raise ValueError("目标选择超时")
            if proc.stdout in ready:
                sys.stdout.buffer.write(read_chunk(proc, time.monotonic() + 1))
                sys.stdout.buffer.flush()
            if 0 in ready:
                key = os.read(0, 1)
                if not key or key == b"\x03":
                    raise ValueError("已取消")
                if key == b"\x1d":
                    break
                proc.stdin.write(key)
                proc.stdin.flush()
    finally:
        termios.tcsetattr(0, termios.TCSAFLUSH, original)


@contextlib.contextmanager
def lock(path):
    with path.open("a") as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("该工作台正在启动或已运行") from None
        yield


def serve(alias, expected=None):
    ssh_sessions.require_terminal()
    if ssh_sessions.worker_context():
        raise ValueError("请在独立系统终端打开工作台")
    target, item, path = profile(alias)
    if expected and expected != path.name:
        raise ValueError("登记目标已变化")
    addr, port, _ = target
    command = ["/usr/bin/ssh", "-F", "/dev/null", "-S", "none", "-tt", "-e", "none",
               "-oStrictHostKeyChecking=yes", "-oUpdateHostKeys=no", "-oForwardAgent=no",
               "-oConnectTimeout=10", "-oNumberOfPasswordPrompts=1", "-p", str(port)]
    known = CONFIG_DIR / "ssh_known_hosts"
    if known.is_file():
        if any(c in str(known) for c in '%"\\\r\n'):
            raise ValueError("专用 known_hosts 路径含特殊字符")
        command.append(f'-oUserKnownHostsFile="{known}"')
    with lock(path.with_suffix(".owner")), socket.socket(socket.AF_UNIX) as server:
        if path.exists():
            ssh_sessions.clear_stale_socket(path)
        server.bind(str(path))
        try:
            proc = subprocess.Popen([*command, addr], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    env=dict(os.environ, SSH_ASKPASS_REQUIRE="never"))
            try:
                choose_target(proc, item)
                if not measure(proc, item, "identity").get("verified"):
                    raise ValueError("未通过目标核验")
                server.listen(16)
                print("\n工作台已就绪。保持窗口开启；按 Ctrl+C 停止。", flush=True)
                while True:
                    ready = select.select([server, proc.stdout], [], [])[0]
                    if proc.stdout in ready:
                        read_chunk(proc, time.monotonic() + 1)
                        continue
                    with server.accept()[0] as client:
                        client.settimeout(2)
                        try:
                            with client.makefile("rb") as stream:
                                request = stream.read(32)
                        except OSError:
                            continue
                        if request not in [b"ping", *(p.encode() for p in PROBES)]:
                            continue
                        probe = request.decode()
                        result = {"ready": True} if probe == "ping" else measure(proc, item, probe)
                        if probe != "ping":
                            print(time.strftime("%H:%M:%S"), probe, "失败" if "error" in result else "完成", flush=True)
                        with contextlib.suppress(OSError):
                            client.sendall(json.dumps(result).encode())
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
        finally:
            path.unlink(missing_ok=True)


def request(path, probe):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(90)
        try:
            client.connect(str(path))
        except (ConnectionRefusedError, FileNotFoundError):
            return None
        client.sendall(probe.encode())
        client.shutdown(socket.SHUT_WR)
        with client.makefile("rb") as stream:
            response = stream.read(1024)
        if not response:
            raise ValueError("工作台连接中断，结果未知，未重放")
        data = json.loads(response)
        if "error" in data:
            raise ValueError(data["error"])
        return data


def ensure(alias, path, orca):
    if request(path, "ping"):
        return
    if sys.platform != "darwin" or ssh_sessions.worker_context(orca):
        raise ValueError(f"OPS_WAIT {alias}，请总管安排独立系统终端执行 dev-agents ops-open {alias}")
    # 并发首次请求共用同一启动操作；失败时跟随者不得再次弹窗。
    end = time.monotonic() + 300
    with path.with_suffix(".launch").open("a") as gate:
        try:
            fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            while time.monotonic() < end:
                if request(path, "ping"):
                    return
                try:
                    fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(.5)
            if request(path, "ping"):
                return
            raise ValueError("已有工作台启动未成功，未重复请求")
        if request(path, "ping"):
            return
        # 手动打开或前一轮仍在选目标时，共用原窗口。
        with path.with_suffix(".owner").open("a") as owner:
            try:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                while time.monotonic() < end:
                    if request(path, "ping"):
                        return
                    try:
                        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(.5)
                raise ValueError("原窗口尚未就绪或已退出，未重复启动")
        with tempfile.TemporaryDirectory(dir=path.parent) as folder:
            script = Path(folder) / f"Ops-{alias}.command"
            cmd = shlex.join([sys.executable, str(SOURCE / "dev-agents"), "ops-open", alias, "--expected", path.name])
            script.write_text("#!/bin/sh\nset -eu\n"
                              f"export DEV_AGENTS_CONFIG_DIR={shlex.quote(str(CONFIG_DIR))}\n"
                              f"export DEV_AGENTS_STATE_DIR={shlex.quote(str(STATE_DIR))}\n"
                              f"{cmd} || {{ touch {shlex.quote(str(Path(folder) / 'failed'))}; exit 1; }}\n")
            script.chmod(0o700)
            print(f"请在独立终端认证并选择目标，按 Ctrl+] 交接 {alias}，最多等待 5 分钟", file=sys.stderr, flush=True)
            ssh_sessions.open_terminal(script)
            while time.monotonic() < end:
                if (Path(folder) / "failed").exists():
                    raise ValueError("工作台启动失败，请查看独立终端，未派发")
                if request(path, "ping"):
                    return
                time.sleep(.5)
    raise ValueError("工作台未就绪，未派发任务")


def evidence(alias, probe, *, launch=False, orca=False):
    if probe not in PROBES:
        raise ValueError('指标仅支持 identity、status、logs')
    _, item, path = profile(alias)
    if launch:
        ensure(alias, path, orca)
    result = request(path, probe)
    if not result:
        raise ValueError(f"OPS_WAIT {alias}，工作台离线，请总管核实后启动")
    return ROLE + "\n" + json.dumps(dict(alias=alias, probe=probe, **item, **result, measured_at=int(time.time())), ensure_ascii=False)


def access_status(alias):
    """仅查指定别名适用的本机入口，工作台出错不尝试普通 SSH。"""
    file = CONFIG_DIR / "ops-desks.json"
    desks = json.loads(file.read_text()) if file.is_file() else {}
    if not isinstance(desks, dict):
        raise ValueError("ops-desks.json 须为别名映射")
    if alias in desks:
        _, _, path = profile(alias)
        return dict(alias=alias, route="ops", connected=bool(request(path, "ping")), probes=PROBES)
    return dict(alias=alias, route="ssh",
                connected=ssh_sessions.run(SETTINGS, STATE_DIR, "ssh-status", alias, []))


def add_commands(sub):
    sub.add_parser("access-status", help="查看已登记目标的首选入口和本机连接，不发起登录").add_argument("alias")
    cmd = sub.add_parser("ops-open", help="在当前独立终端登录并持有运维工作台")
    cmd.add_argument("alias")
    cmd.add_argument("--expected")
    sub.add_parser("ops-status", help="查询本机工作台状态，不触发登录").add_argument("alias")
    cmd = sub.add_parser("ops-query", help="读取已开启的工作台指标，不触发登录")
    cmd.add_argument("alias")
    cmd.add_argument("probe", choices=PROBES)


def cli(args):
    if args.command == "access-status":
        print(json.dumps(access_status(args.alias)))
        return 0
    if args.command == "ops-open":
        try:
            serve(args.alias, args.expected)
        except KeyboardInterrupt:
            print("工作台已关闭")
        return 0
    if args.command == "ops-status":
        _, item, path = profile(args.alias)
        print(json.dumps(dict(alias=args.alias, **item, connected=bool(request(path, "ping")))))
    else:
        print(evidence(args.alias, args.probe))
    return 0
