# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# SPDX-License-Identifier: Apache-2.0

"""构建与安装共用的外部命令执行和本地端口探测。"""

import os
import socket
import subprocess
from pathlib import Path

from ghrah_toolchain.errors import BuildError, ToolchainError


def pnpm_command() -> list[str]:
    """跨平台 pnpm 调用形态（Windows 的 .cmd 无法被 create_process 直接 exec）。"""
    return ["cmd", "/c", "pnpm"] if os.name == "nt" else ["pnpm"]


def run_command(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
    error: type[ToolchainError] = BuildError,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cp = subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        # 子进程（pnpm/uv）输出 UTF-8；中文 Windows 缺省 GBK 解码会崩读线程
        # （stderr 变 None → 报错信息丢失），显式钉 UTF-8 + 容错替换。
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and cp.returncode != 0:
        # 两路都收：pnpm 把脚本回显（$ vue-tsc ...）放 stderr、真正报错放 stdout，
        # 只用 stderr 会把最关键的诊断信息吞掉。
        detail = "\n".join(
            part for part in (cp.stderr.strip()[-2000:], cp.stdout.strip()[-2000:]) if part
        )
        raise error(f"命令失败({cp.returncode}): {' '.join(str(c) for c in cmd)}\n{detail}")
    return cp


def port_in_use(host: str, port: int) -> bool:
    """探测 host:port 是否有服务在监听（loopback 双栈：IPv4 + IPv6）。

    本机服务以 ``localhost`` 监听时在部分系统仅绑 ``::1``，
    故对 loopback 地址额外探测 IPv6；任一栈可连通即视为占用。
    """
    probes: list[tuple[socket.AddressFamily, tuple[str, int]]] = [
        (socket.AF_INET, (host, port)),
    ]
    if host in ("localhost", "127.0.0.1"):
        probes.append((socket.AF_INET6, ("::1", port)))
    for family, addr in probes:
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.5)
                if sock.connect_ex(addr) == 0:
                    return True
        except OSError:
            continue
    return False
