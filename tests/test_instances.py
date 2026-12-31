# SPDX-License-Identifier: Apache-2.0
"""真实子进程验证终端脱离、启动反馈、整组停止和 PID 复用保护。"""

from __future__ import annotations

import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil
import pytest
from formal_generation_fixture import INTERPRETER, generation, interpreter

from ghrah_toolchain.errors import ToolchainError
from ghrah_toolchain.instances import (
    instance_status,
    read_logs,
    start_instance,
    stop_instance,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="真实 POSIX 终端脱离验证")


def _port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def installed(tmp_path: Path, monkeypatch, reap_supervisors) -> Path:
    monkeypatch.setenv("GHRAH_HOME", str(tmp_path))
    root = tmp_path / "demo"
    target = root / "generations" / "v1"
    generation(target)
    port = _port()
    interpreter(
        target,
        f"""
import http.server, json, os, signal
from pathlib import Path
def stop(*_args):
    raise KeyboardInterrupt
signal.signal(signal.SIGTERM, stop)
Path("subject.pid").write_text(str(os.getpid()))
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{{}}')
with http.server.HTTPServer(("127.0.0.1", {port}), Handler) as server:
    print(json.dumps({{
        "event": "ready", "kernel_pid": os.getpid(), "service_count": 1, "services": {{
            "observer": {{"details": {{"observer_url": "http://127.0.0.1:{port}"}}}}
        }}
    }}), flush=True)
    print("subject-output-visible", file=__import__("sys").stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
print(json.dumps({{"event": "stopped", "kernel_exit_code": 0, "service_count": 0}}), flush=True)
""",
    )
    (root / "current").symlink_to(target)

    yield root
    stop_instance("demo", timeout=10)


def _until(predicate, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            pytest.fail("等待实例状态超时")
        time.sleep(0.05)


def test_shell_exits_without_orphaning_subject(installed: Path) -> None:
    # capture_output 的管道也必须立即关闭，不能被后台监督者／Subject 继承。
    command = f"{shlex.quote(sys.executable)} -m ghrah_toolchain start demo --json"
    completed = subprocess.run(
        ["/bin/sh", "-c", command], capture_output=True, text=True, timeout=8, check=False
    )
    assert completed.returncode == 0, completed.stderr
    state = json.loads(completed.stdout)["data"]
    assert state["state"] in {"starting", "running"}
    supervisor = psutil.Process(state["pid"])
    _until(lambda: instance_status("demo")["state"] == "running")
    child = psutil.Process(int((installed / "subject.pid").read_text()))
    assert child.ppid() == supervisor.pid
    assert os.getsid(supervisor.pid) == supervisor.pid
    assert "subject-output-visible" in read_logs("demo")
    again = start_instance("demo")
    assert again["pid"] == supervisor.pid
    assert stop_instance("demo", timeout=10) == 0
    assert stop_instance("demo") == 0
    assert instance_status("demo")["state"] == "stopped"
    assert not child.is_running() or child.status() == psutil.STATUS_ZOMBIE
    assert not (installed / ".boot.pid").exists()


def test_grouped_status_restart_and_log_follow(installed: Path, tmp_path: Path) -> None:
    def cli(*args):
        result = subprocess.run(
            [sys.executable, "-m", "ghrah_toolchain", "distro", *args],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)["data"]

    first = cli("start", "demo", "--json")
    _until(lambda: instance_status("demo")["state"] == "running")
    status = cli("status", "demo", "--json")
    assert status["pid"] == first["pid"]
    captured = tmp_path / "follow.txt"
    with captured.open("w") as output:
        follower = subprocess.Popen(
            [sys.executable, "-m", "ghrah_toolchain", "distro", "logs", "demo", "--follow"],
            stdout=output,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _until(lambda: "subject-output-visible" in captured.read_text())
            restarted = cli("restart", "demo", "--json")
            assert restarted["pid"] != first["pid"]
            _until(lambda: captured.read_text().count("subject-output-visible") >= 2)
            _until(lambda: instance_status("demo")["state"] == "running")
            follower.send_signal(signal.SIGINT)
            _, error = follower.communicate(timeout=5)
            assert follower.returncode == 0, error
            assert instance_status("demo")["state"] == "running"
        finally:
            if follower.poll() is None:
                follower.kill()
                follower.communicate(timeout=5)


def test_start_returns_before_health_and_can_stop_while_starting(installed: Path) -> None:
    interpreter(
        (installed / "current").resolve(),
        """
import json, signal, time
from pathlib import Path
def stopped(*_args):
    print(json.dumps({"event": "stopped", "kernel_exit_code": 0, "service_count": 0}), flush=True)
    raise SystemExit
signal.signal(signal.SIGTERM, stopped)
Path("subject.pid").touch()
time.sleep(30)
""",
    )
    begin = time.monotonic()
    state = start_instance("demo")
    assert time.monotonic() - begin < 5
    assert state["state"] == "starting"
    _until(lambda: (installed / "subject.pid").exists())
    assert stop_instance("demo", timeout=10) == 0
    assert instance_status("demo")["state"] == "stopped"


def test_failed_start_has_state_and_log(installed: Path) -> None:
    server = installed / "current" / INTERPRETER
    server.unlink()
    state = start_instance("demo")
    _until(lambda: instance_status("demo")["state"] == "failed")
    assert "env/.venv/bin/python" in read_logs("demo")
    assert state["pid"] > 0
    assert stop_instance("demo") == 0
    assert instance_status("demo")["state"] == "failed"


def test_supervisor_hangup_closes_subject(installed: Path) -> None:
    state = start_instance("demo")
    _until(lambda: instance_status("demo")["state"] == "running")
    child = psutil.Process(int((installed / "subject.pid").read_text()))
    os.kill(state["pid"], signal.SIGHUP)
    _until(lambda: instance_status("demo")["state"] == "stopped")
    assert not child.is_running() or child.status() == psutil.STATUS_ZOMBIE


def test_simultaneous_start_has_one_supervisor(installed: Path) -> None:
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(start_instance, "demo")
        second = pool.submit(start_instance, "demo")
        assert first.result()["pid"] == second.result()["pid"]
    _until(lambda: instance_status("demo")["state"] == "running")


def test_reused_pid_is_not_signalled(installed: Path) -> None:
    record = {
        "schema": 1,
        "backend": "init",
        "token": "a" * 32,
        "pid": os.getpid(),
        "created": psutil.Process().create_time() - 1,
        "generation": "v1",
        "state": "running",
    }
    (installed / ".session.json").write_text(json.dumps(record))
    assert instance_status("demo")["state"] == "failed"
    assert stop_instance("demo") == 0


def test_clock_shift_does_not_break_supervisor_identity(installed: Path) -> None:
    """NTP／手动校时让 boot_time 漂移后，仍应认出原监督者并真正停掉它。"""
    start_instance("demo")
    _until(lambda: instance_status("demo")["state"] == "running")
    record_path = installed / ".session.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["created"] += 1.0  # 模拟系统时钟被校时拨后 1 秒
    record_path.write_text(json.dumps(record), encoding="utf-8")
    assert instance_status("demo")["state"] == "running"
    assert stop_instance("demo", timeout=10) == 0
    assert instance_status("demo")["state"] == "stopped"
    assert not (installed / ".boot.pid").exists()


def test_stop_refuses_silent_success_when_port_still_busy(installed: Path) -> None:
    """记录里的监督者不可核对但端口仍在监听：不得报告已停止。"""
    port = _port()
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", port))
    listener.listen(1)
    record = {
        "schema": 1,
        "backend": "init",
        "token": "b" * 32,
        "pid": 999_999_999,
        "init": {
            "services": {"observer": {"details": {"observer_url": f"http://127.0.0.1:{port}"}}}
        },
        "created": 1.0,
        "generation": "v1",
        "state": "running",
    }
    try:
        (installed / ".session.json").write_text(json.dumps(record), encoding="utf-8")
        with pytest.raises(ToolchainError, match="端口仍在监听"):
            stop_instance("demo", timeout=1)
    finally:
        listener.close()
        (installed / ".session.json").unlink(missing_ok=True)


def test_log_token_cannot_escape(installed: Path) -> None:
    record = {
        "schema": 1,
        "backend": "init",
        "token": "../../other",
        "pid": os.getpid(),
        "created": psutil.Process().create_time(),
        "generation": "v1",
        "state": "running",
    }
    (installed / ".session.json").write_text(json.dumps(record))
    with pytest.raises(ToolchainError, match="记录损坏"):
        read_logs("demo")
    (installed / ".session.json").unlink()


@pytest.mark.parametrize(
    "terminal",
    [None, {"token": "old", "state": "stopping"}, {"token": "other", "state": "running"}],
)
async def test_stop_watcher_survives_transient_read(tmp_path, monkeypatch, terminal):
    import asyncio
    from unittest.mock import Mock

    from ghrah_toolchain import instances

    read = Mock(
        side_effect=[
            ToolchainError("暂时不可读"),
            {"token": "old", "state": "running"},
            PermissionError("busy"),
            terminal,
        ]
    )
    monkeypatch.setattr(instances, "_read", read)
    stop = asyncio.Event()
    await asyncio.wait_for(instances._watch_stop(tmp_path, "old", stop), timeout=2)
    assert stop.is_set() and read.call_count == 4


async def test_stop_watcher_reports_permanent_failure(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import Mock

    from ghrah_toolchain import instances

    read = Mock(side_effect=ToolchainError("损坏"))
    monkeypatch.setattr(instances, "_read", read)
    stop = asyncio.Event()
    with pytest.raises(ToolchainError, match="损坏"):
        await asyncio.wait_for(instances._watch_stop(tmp_path, "old", stop), timeout=2)
    assert stop.is_set() and read.call_count == 5
