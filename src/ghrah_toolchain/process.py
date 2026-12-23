# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# SPDX-License-Identifier: Apache-2.0

"""构建与安装共用的外部命令执行和本地端口探测。"""

import socket

from mei.process import pnpm_command as pnpm_command
from mei.process import run_command as run_command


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
