# SPDX-License-Identifier: Apache-2.0
"""具名实例的本地服务管理客户端。"""

import json
import os
import socket
import subprocess
from pathlib import Path

from ghrah_toolchain.errors import ToolchainError


def request_service(
    endpoint: Path | str,
    action: str,
    service: str | None,
    *,
    timeout: float = 15,
    instance_root: Path | None = None,
) -> dict:
    """用协议 v2 操作可信运行记录指向的套接字。"""
    if os.name == "nt":
        if instance_root is None:
            raise ToolchainError("Windows 服务管理需要当前安装代")
        from ghrah_toolchain.materialize import _venv_python
        from ghrah_toolchain.winproc import venv_base_interpreter

        interpreter = _venv_python(instance_root / "current" / "env" / ".venv")
        environment = dict(os.environ)
        executable = venv_base_interpreter(interpreter, environment)
        command = [
            str(executable),
            "-I",
            "-X",
            "utf8",
            "-m",
            "ghrah_service_manager.control",
            "--socket",
            str(endpoint),
            action,
        ]
        if service is not None:
            command.append(service)
        try:
            reply = subprocess.run(
                command, capture_output=True, timeout=timeout, check=False, env=environment
            )
        except subprocess.TimeoutExpired as exc:
            raise ToolchainError("Windows 服务管理请求超时") from exc
        if not reply.stdout:
            raise ToolchainError("Windows 服务管理管道不可用")
        response = json.loads(reply.stdout)
        return _result(response)
    path = Path(endpoint)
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
    return _result(response)


def _result(response: dict) -> dict:
    if not isinstance(response, dict) or response.get("version") != 2:
        raise ToolchainError("目标服务管理器不支持管理协议版本 2")
    if response.get("ok") is not True:
        raise ToolchainError(response.get("error", "服务操作失败"))
    result = response.get("result")
    if not isinstance(result, dict):
        raise ToolchainError("服务管理器回执无效")
    return result
