# SPDX-License-Identifier: Apache-2.0
"""从同平台目录源离线初始化桌面，各管理命令均从新进程调用已安装的工具链。"""

import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (os.getenv("GHRAH_DESKTOP_SOURCE") and os.getenv("GHRAH_DESKTOP_WHEELS")),
        reason="需要本机开发桌面目录源和运行依赖",
    ),
]


def test_local_desktop(tmp_path):
    source = Path(os.environ["GHRAH_DESKTOP_SOURCE"]).resolve(strict=True)
    wheels = Path(os.environ["GHRAH_DESKTOP_WHEELS"]).resolve(strict=True)
    root = tmp_path / "开发 桌面"
    index = (source / "index.json").read_bytes()

    def command(action, *args):
        result = subprocess.run(
            [
                sys.executable,
                "-IB",
                "-m",
                "ghrah_toolchain",
                "env",
                action,
                "--env-dir",
                root,
                "--json",
                *args,
            ],
            cwd=tmp_path,
            capture_output=True,
            timeout=240,
        )
        assert result.returncode == 0, (result.stdout[-1500:], result.stderr[-1500:])
        return json.loads(result.stdout)["data"]

    assert command("status")["state"] == "uninitialized"
    assert not root.exists()
    inputs = ("--from-repo", source, "--wheels", wheels)
    first = command("init", *inputs)
    assert first["state"] == "stopped"
    assert command("init") == first
    try:
        running = command("start")
        assert running["state"] == "running"
        assert running["generation"] == first["generation"]
        assert running["id"] == first["id"]
        url = urlsplit(running["desktop"])
        assert url.scheme == "http" and url.hostname == "127.0.0.1" and url.path == "/desktop"
        assert url.port
        plan = root / "instances/trial/current/runtime-plan.json"
        assert json.loads(plan.read_bytes())["services"]["observer"]["settings"]["port"] == 0
        assert command("status") == running
        assert command("init", *inputs) == running
        assert command("start") == running
        with build_opener(ProxyHandler({})).open(running["desktop"], timeout=10) as page:
            assert page.status == 200 and b"<html" in page.read().lower()
    finally:
        stopped = command("stop")
    assert stopped["state"] == "stopped"
    assert stopped["generation"] == first["generation"]
    assert command("status") == command("init") == stopped
    assert (root / "sources/project/index.json").read_bytes() == index
    assert (source / "index.json").read_bytes() == index
