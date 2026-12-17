# SPDX-License-Identifier: Apache-2.0
"""命令输出与回环监听探测。"""

import socket
import sys

import pytest

from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.process import pnpm_command, port_in_use, run_command


def test_command_reports_both_streams():
    with pytest.raises(BuildError) as exc:
        run_command(
            [sys.executable, "-c", "import sys; print('out-marker'); sys.exit('err-marker')"]
        )
    assert "out-marker" in str(exc.value) and "err-marker" in str(exc.value)


@pytest.mark.parametrize(("platform", "argv"), [("nt", ["cmd", "/c", "pnpm"]), ("posix", ["pnpm"])])
def test_pnpm_command(platform, argv, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr("ghrah_toolchain.process.os", SimpleNamespace(name=platform))
    assert pnpm_command() == argv


def test_port_in_use_detects_ipv4_listener() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        busy_port = srv.getsockname()[1]
        assert port_in_use("127.0.0.1", busy_port) is True

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
    assert port_in_use("127.0.0.1", free_port) is False


def test_port_in_use_detects_ipv6_only_listener() -> None:
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as srv:
        srv.bind(("::1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        assert port_in_use("localhost", port) is True
        assert port_in_use("127.0.0.1", port) is True
