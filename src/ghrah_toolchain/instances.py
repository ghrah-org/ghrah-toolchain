# SPDX-License-Identifier: Apache-2.0
"""具名实例的异步启动、状态、日志与受控停止。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psutil

from ghrah_toolchain.boot import (
    resolve_boot_target,
    restore_boot_snapshot,
    run_boot,
)
from ghrah_toolchain.errors import RuntimeRefError, ToolchainError
from ghrah_toolchain.layout import list_distros, resolve_distro_root
from ghrah_toolchain.locks import _pid_alive, acquire_distro_lock

_RECORD = ".session.json"
_ACTIVE = {"starting", "running", "stopping"}


@contextlib.contextmanager
def _locked(root: Path):
    """短暂竞争时等待同一实例锁，不把后台进程启动竞窗当成失败。"""
    deadline = time.monotonic() + 5
    with contextlib.ExitStack() as stack:
        while True:
            try:
                stack.enter_context(acquire_distro_lock(root))
                break
            except RuntimeRefError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
        yield


def _read(root: Path) -> dict[str, Any] | None:
    path = root / _RECORD
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (
            data["schema"] != 1
            or not isinstance(data["token"], str)
            or re.fullmatch(r"[0-9a-f]{32}", data["token"]) is None
            or type(data["pid"]) is not int
            or data["pid"] <= 0
            or type(data["created"]) not in (int, float)
            or data["created"] <= 0
            or not math.isfinite(data["created"])
            or not isinstance(data["generation"], str)
            or not data["generation"]
            or data["state"] not in {*_ACTIVE, "stopped", "failed"}
        ):
            raise ValueError("字段不合法")
        return data
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ToolchainError(f"实例记录损坏: {path}: {exc}") from exc


def _write(root: Path, record: dict[str, Any]) -> None:
    temp = root / f".{_RECORD}.{uuid.uuid4().hex}.tmp"
    try:
        temp.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(temp, root / _RECORD)
    finally:
        temp.unlink(missing_ok=True)


def _argv(process: psutil.Process) -> list[str]:
    """读取进程 argv 供身份复核；不可读时返回空列表（按“无法确认”处理）。"""
    try:
        return process.cmdline()
    except psutil.Error:
        return []


def _process(record: dict[str, Any]) -> psutil.Process | None:
    try:
        process = psutil.Process(record["pid"])
        if process.status() in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
            return None
        if process.create_time() == record["created"]:
            return process
        # psutil 的 create_time 以系统时钟（boot_time + 启动 tick）为基准，
        # NTP／手动校时会让它整体漂移，即使进程从未重启。此时以监督者
        # argv 中的会话 token 复核身份：token 每次启动随机生成且写入记录，
        # 被复用的无关 pid 不可能同时命中模块名与 token。
        argv = _argv(process)
        if "ghrah_toolchain.supervisor" in argv and record["token"] in argv:
            return process
        return None
    except psutil.NoSuchProcess:
        return None
    except psutil.AccessDenied as exc:
        raise ToolchainError("无法核对实例进程身份，拒绝继续操作") from exc


def _live_services(root: Path, init: dict) -> dict | None:
    from ghrah_toolchain.service_control import request_service

    endpoint = init.get("control_socket")
    if not isinstance(endpoint, str):
        return None
    try:
        return request_service(
            endpoint, "status", None, timeout=3 if os.name == "nt" else 1, instance_root=root
        )
    except OSError, ValueError, ToolchainError:
        return None


def _legacy_pidfiles(root: Path):
    """旧版标记只用于避免误接管，不向这些 PID 发送信号。"""
    for path in (root / ".boot.pid", root / ".dev" / "dev.pid"):
        if path.exists():
            yield path


def _require_init_session(record: dict | None) -> None:
    if record is not None and record.get("backend") != "init":
        raise ToolchainError("非正式 Init 会话，请使用对应版本的工具链管理旧实例")


def instance_status(name: str, *, live: bool = False) -> dict[str, Any]:
    """读取具名实例状态，不更改源配置或发起运行。"""
    root = resolve_distro_root(name)
    if not root.is_dir():
        raise ToolchainError(f"实例未安装: {name}")
    record = _read(root)
    if record is None:
        if any(_legacy_pidfiles(root)):
            return {"name": name, "state": "legacy", "log": None}
        return {"name": name, "state": "stopped", "log": None}
    if record.get("backend") != "init":
        return {"name": name, "state": "legacy", "log": None}
    state = record["state"]
    if state in _ACTIVE and _process(record) is None:
        state = "failed"
    init = record.get("init") if state == "running" else None
    if live and init is not None:
        current = _live_services(root, init)
        init = {**init, "services": current or {}, "live": current is not None}
    return {
        "name": name,
        "state": state,
        "pid": record["pid"],
        "generation": record["generation"],
        "log": str(root / "logs" / f"{record['token']}.log"),
        "error": record.get("error"),
        **({"init": init} if init is not None else {}),
    }


def list_instances() -> list[dict[str, Any]]:
    """枚举用户安装域的具名实例。"""
    return [instance_status(name) for name in list_distros()]


def assert_instance_stopped(root: Path) -> None:
    """调用者持有实例锁；覆盖尚未监听端口的启动／停止阶段。"""
    record = _read(root)
    _require_init_session(record)
    if record and _process(record) is not None:
        raise ToolchainError(
            f"[{root.name}] 实例的后台管理进程仍在运行，请先 ghrah distro stop {root.name}"
        )
    if record and record.get("init") and _session_busy_ports(root, record):
        raise ToolchainError(f"[{root.name}] Observer 仍在监听，无法确认实例已停止")
    for pidfile in _legacy_pidfiles(root):
        try:
            pid = int(pidfile.read_text().strip())
        except (ValueError, OSError) as exc:
            raise ToolchainError("旧版进程记录文件损坏，无法确认实例已停止") from exc
        if _pid_alive(pid) is not False:
            raise ToolchainError(f"[{root.name}] 旧会话仍在运行，请先停止")


def _transition(
    root: Path, token: str, state: str, error: str | None = None, *, details: dict | None = None
) -> None:
    with _locked(root):
        record = _read(root)
        if record is None or record["token"] != token:
            raise ToolchainError("实例会话已被替换，拒绝覆盖新状态")
        if state == "running" and record["state"] == "stopping":
            return
        record.update(state=state, error=error)
        if details is not None:
            record["init"] = details
        _write(root, record)


def start_instance(
    name: str,
    *,
    foreground: bool = False,
    version: str | None = None,
    ref: str | None = None,
    restore_snapshot: bool = False,
    yes: bool = False,
) -> dict[str, Any] | int:
    """启动已安装具名实例；默认立即返回，监督者及输出脱离终端。"""
    root = resolve_distro_root(name)
    token = uuid.uuid4().hex
    with _locked(root):
        from ghrah_toolchain.init_generation import _data_root, _plan, require_formal_generation
        from ghrah_toolchain.kernel_recovery import crosses, pending_review
        from ghrah_toolchain.recovery_data import data_identity

        target = resolve_boot_target(name, version, ref=ref)
        require_formal_generation(target.tree)
        previous = _read(root)
        _require_init_session(previous)
        if previous and previous["state"] in _ACTIVE and _process(previous) is not None:
            if ref:
                raise ToolchainError(f"[{name}] 恢复启动前须停止正在运行的实例")
            return instance_status(name)
        assert_instance_stopped(root)
        from ghrah_toolchain import local_update, update_journal

        plan = _plan(target.tree)
        if ref:
            update_journal.require_idle(target.layout)
            from ghrah_toolchain.runtime_ref import repoint_current

            current = target.layout.current.resolve()
            if current != target.tree:
                require_formal_generation(current)
                if crosses(_plan(current), plan):
                    raise ToolchainError(
                        "跨内核恢复须停机后用 ghrah distro update 指定已核验的 --release"
                    )

            if restore_snapshot:
                restore_boot_snapshot(target, yes=yes)
            repoint_current(root, target.version)
        local_update.before_start(target.layout, target.tree, explicit=bool(version))
        identity = {}
        if plan["schema"] in (3, 4):
            data = _data_root(target.layout, target.distro_toml)
            pending_review(target.layout, target.tree, data)
            data.mkdir(parents=True, exist_ok=True)
            identity["data_identity"] = data_identity(data)
        logs = root / "logs"
        logs.mkdir(exist_ok=True)
        log_path = logs / f"{token}.log"
        if foreground:
            pid = os.getpid()
        else:
            command = [sys.executable, "-m", "ghrah_toolchain.supervisor", name, token]
            options: dict[str, Any] = {}
            if os.name == "nt":
                # 用不可见的独立控制台替代 DETACHED_PROCESS：后者在 Win10+ 会为
                # 脱离的 console 进程拉起 ConPTY（conhost 的 PseudoConsoleWindow），
                # 桌面上表现为一个空的命令框。CREATE_NO_WINDOW 同样让监督者脱离
                # 当前终端，但不显示窗口。
                options["creationflags"] = (
                    subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
                )
            else:
                options["start_new_session"] = True
            with log_path.open("ab") as output:
                process = subprocess.Popen(
                    command,
                    cwd=root,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    env={**os.environ, "PYTHONUNBUFFERED": "1"},
                    **options,
                )
            pid = process.pid
        try:
            created = psutil.Process(pid).create_time()
        except psutil.Error as exc:
            if not foreground:
                process.terminate()
                process.wait(timeout=10)
            raise ToolchainError(f"启动后台管理进程失败，请查看日志: {log_path}") from exc
        _write(
            root,
            {
                "schema": 1,
                **identity,
                "token": token,
                "pid": pid,
                "created": created,
                "state": "starting",
                "generation": target.version,
                "backend": "init",
            },
        )
    if foreground:
        return serve_instance(name, token)
    return instance_status(name)


def _claim_record(root: Path, token: str, *, pid: int | None = None) -> dict[str, Any]:
    """把实例记录归属到真正运行监督逻辑的进程（调用者须持实例锁）。

    POSIX 上 ``Popen`` 的 pid 就是监督进程本身，记录无需改写；Windows 上
    ``venv\\Scripts\\python.exe`` 是 ``venvlauncher``、console-script 入口是
    trampoline，``Popen`` 拿到的是启动器 pid，真正执行本模块的是它的子进程。
    父进程无法预知那个 pid，因此改由持 token 的监督进程自注册：此后
    status／stop／日志归属跟踪的才是拥有实例生命周期的进程。

    ``pid`` 仅供调用方指明归属进程（测试注入）；缺省为当前进程。
    """
    record = _read(root)
    if record is None or record["token"] != token:
        raise ToolchainError("后台管理进程与实例记录不匹配")
    owner = psutil.Process(pid)
    if record["pid"] != owner.pid:
        record["pid"] = owner.pid
        record["created"] = owner.create_time()
        _write(root, record)
    return record


async def _watch_stop(root: Path, token: str, stop: asyncio.Event) -> None:
    """读取当前会话的停机请求。暂时不可读时重试，持续失联时收束本代。"""
    failures = 0
    try:
        while True:
            try:
                current = _read(root)
            except ToolchainError, OSError:
                failures += 1
                if failures >= 5:
                    logging.exception("连续读取实例记录失败，停止当前监督的实例")
                    raise
                logging.warning("暂时无法读取实例记录，将重试", exc_info=True)
            else:
                failures = 0
                if current is None or current["token"] != token or current["state"] == "stopping":
                    stop.set()
                    return
            await asyncio.sleep(0.1)
    except Exception:
        # 监督任务退出前必须唤醒 Init。之后由调用者报告原始诊断。
        stop.set()
        raise


def serve_instance(name: str, token: str) -> int:
    """后台监督入口：将就绪、退出或失败写回该会话，并收束全部子进程。"""
    root = resolve_distro_root(name)
    with _locked(root):
        record = _claim_record(root, token)
    logging.getLogger().setLevel(logging.INFO)

    def ready() -> None:
        _transition(root, token, "running")
        logging.info("[%s] 启动检查已通过，服务在后台运行；可用 ghrah logs 查看日志", name)

    try:
        target = resolve_boot_target(name, record["generation"])

        def init_ready(details: dict) -> None:
            _transition(root, token, "running", details=details)

        async def supervise() -> int:
            stop = asyncio.Event()

            watcher = asyncio.create_task(_watch_stop(root, token, stop))
            try:
                return await run_boot(
                    target,
                    on_ready=ready,
                    stop_event=stop,
                    on_init_details=init_ready,
                )
            finally:
                watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watcher

        code = asyncio.run(supervise())
    except Exception as exc:
        logging.exception("[%s] 启动或运行失败", name)
        _transition(root, token, "failed", str(exc))
        return 1
    _transition(
        root, token, "stopped" if code == 0 else "failed", None if code == 0 else "子进程异常退出"
    )
    return code


def stop_instance(name: str, *, timeout: float = 15.0) -> int:
    """幂等停止具名实例，核对身份后向监督者发信号，等待整组收束。

    返回 0 前复核端口已释放；无法核对监督者但端口仍被占用时拒绝报告成功。
    """
    if not math.isfinite(timeout) or timeout <= 0:
        raise ToolchainError("等待停止的秒数必须大于 0，且不能为无穷大")
    root = resolve_distro_root(name)
    if not root.is_dir():
        raise ToolchainError(f"实例未安装: {name}")
    with _locked(root):
        record = _read(root)
        if record is None:
            if not any(_legacy_pidfiles(root)):
                return 0
            raise ToolchainError(f"[{name}] 只有原型进程记录，请使用该原型的工具链核对并停止旧实例")
        _require_init_session(record)
        process = _process(record)
        if process is None:
            # “看不见进程”不等于“已停止”：不同 PID 命名空间或监督者
            # 异常退出留下的孤儿子进程仍可能占着端口。此时宁可报错，
            # 也不要把仍在服务的实例报告成已停止。
            busy = _session_busy_ports(root, record)
            if busy:
                raise ToolchainError(
                    f"[{name}] 无法确认后台管理进程的身份（进程编号: {record['pid']}），"
                    f"但端口仍在监听: {busy}；"
                    "可能是当前环境无法查看该进程，或后台管理进程退出后仍有相关进程运行。"
                    "请人工核查后处理"
                )
            return 0
        # 监督者写入终态后，进程可能还在退出。此时只等待，保留已有诊断。
        requested = record["state"] in _ACTIVE
        if requested and record["state"] != "stopping":
            if (init := record.get("init")) and (current := _live_services(root, init)) is not None:
                active = {
                    key: service
                    for key, service in current.items()
                    if service.get("details", {}).get("observer_url")
                }
                # 等待恢复中的网关可能没有活动地址，仍保留最后一次可核对的监听。
                init.setdefault("services", {}).update(active)
            record["state"] = "stopping"
            _write(root, record)
            try:
                if os.name != "nt":
                    process.send_signal(signal.SIGTERM)
            except psutil.NoSuchProcess:
                pass
    deadline = time.monotonic() + timeout
    while _process(record) is not None:
        if time.monotonic() >= deadline:
            raise ToolchainError(f"[{name}] 停止超时；未强杀，查看实例日志")
        time.sleep(0.1)
    # 只在原监督者已经完成退出后报告停止；不触碰新会话状态。
    with _locked(root):
        latest = _read(root)
        if requested and latest and latest["token"] == record["token"]:
            if latest["state"] != "stopped":
                raise ToolchainError(f"[{name}] Init 未确认正常关闭，查看实例日志")
    busy = _session_busy_ports(root, record)
    if busy:
        raise ToolchainError(
            f"[{name}] 后台管理进程已退出，但端口仍被占用: {busy}（可能有残留子进程）"
        )
    return 0


def _session_busy_ports(root: Path, record: dict) -> list[int]:
    from ghrah_toolchain.process import port_in_use

    ports = set()
    for service in record.get("init", {}).get("services", {}).values():
        url = service.get("details", {}).get("observer_url")
        if not url:
            continue
        address = urlsplit(url)
        if address.hostname == "127.0.0.1" and address.port:
            ports.add(address.port)
    return [port for port in sorted(ports) if port_in_use("127.0.0.1", port)]


def read_logs(name: str, *, tail: int = 100) -> str:
    """读取最近会话日志末尾；不将任意路径解释为日志目标。"""
    from collections import deque

    status = instance_status(name)
    if not status.get("log"):
        return ""
    path = Path(status["log"])
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            return "".join(deque(stream, maxlen=tail))
    except FileNotFoundError:
        return ""


def follow_logs(name: str, *, tail: int = 100):
    """从同一个文件句柄读末尾后跟随，轮转／新会话时切换；不控制实例生命周期。"""
    from collections import deque

    stream = None
    identity = None
    first = True
    try:
        while True:
            status = instance_status(name)
            path = Path(status["log"]) if status.get("log") else None
            try:
                stat = path.stat() if path else None
            except FileNotFoundError:
                stat = None
            current = (path, stat.st_dev, stat.st_ino) if stat else None
            if current is not None and (current != identity or stream is None):
                if stream:
                    remaining = stream.read()
                    if remaining:
                        yield remaining
                    stream.close()
                stream = path.open(encoding="utf-8", errors="replace")
                identity = current
                if first:
                    recent = "".join(deque(stream, maxlen=tail))
                    if recent:
                        yield recent
                    first = False
            if stream:
                if current == identity and stat.st_size < stream.tell():
                    stream.seek(0)
                chunk = stream.read()
                if chunk:
                    yield chunk
            time.sleep(0.1)
    finally:
        if stream:
            stream.close()
