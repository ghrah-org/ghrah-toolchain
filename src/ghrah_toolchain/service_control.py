# SPDX-License-Identifier: Apache-2.0
"""具名实例的本地服务管理客户端。"""

import json
import socket
from pathlib import Path

from ghrah_toolchain.errors import ToolchainError


def request_service(path: Path, action: str, service: str | None, *, timeout: float = 15) -> dict:
    """用协议 v2 操作可信运行记录指向的套接字。"""
    if not path.is_absolute() or path.is_symlink() or not path.is_socket():
        raise ToolchainError("服务管理套接字不可用")
    request = {"version": 2, "action": action}
    if service is not None:
        request["service"] = service
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(str(path))
        connection.sendall(json.dumps(request).encode() + b"\n")
        with connection.makefile("rb") as stream:
            response = json.loads(stream.readline())
    if not isinstance(response, dict) or response.get("version") != 2:
        raise ToolchainError("目标服务管理器不支持管理协议版本 2")
    if response.get("ok") is not True:
        raise ToolchainError(response.get("error", "服务操作失败"))
    result = response.get("result")
    if not isinstance(result, dict):
        raise ToolchainError("服务管理器回执无效")
    return result
