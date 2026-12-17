# SPDX-License-Identifier: Apache-2.0
"""监督进程通过会话记录确认关闭结果。"""

import asyncio
import contextlib
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ghrah_toolchain import instances
from ghrah_toolchain.errors import ToolchainError


def test_background_supervisor_observes_stopping_record_without_console(tmp_path, monkeypatch):
    record = {"token": "test", "pid": os.getpid(), "generation": "g1", "state": "running"}
    monkeypatch.setattr(instances, "resolve_distro_root", lambda _: tmp_path)
    monkeypatch.setattr(instances, "_locked", lambda _: contextlib.nullcontext())
    monkeypatch.setattr(instances, "_read", lambda _: dict(record))
    monkeypatch.setattr(instances, "resolve_boot_target", lambda *_: object())
    transitions = []
    monkeypatch.setattr(instances, "_transition", lambda *args: transitions.append(args))

    async def boot(_target, *, stop_event, **_):
        record["state"] = "stopping"
        await asyncio.wait_for(stop_event.wait(), 1)
        return 0

    monkeypatch.setattr(instances, "run_boot", boot)
    assert instances.serve_instance("test", "test") == 0
    assert transitions[-1][2] == "stopped"


@pytest.mark.parametrize("exit_state", ["stopped", "failed"])
@pytest.mark.parametrize("platform", ["nt", "posix"])
def test_stop_respects_supervisor_result(tmp_path, monkeypatch, exit_state, platform):
    record = {"backend": "init", "token": "test", "pid": 123, "state": "running"}
    process = Mock()

    def poll_supervisor(_record):
        if record["state"] == "running":
            return process
        assert record["state"] == "stopping"
        record["state"] = exit_state
        return None

    monkeypatch.setattr(instances, "os", SimpleNamespace(name=platform))
    monkeypatch.setattr(instances, "resolve_distro_root", lambda _: tmp_path)
    monkeypatch.setattr(instances, "_locked", lambda _: contextlib.nullcontext())
    monkeypatch.setattr(instances, "_read", lambda _: dict(record))
    monkeypatch.setattr(instances, "_write", lambda _, value: record.update(value))
    monkeypatch.setattr(instances, "_process", poll_supervisor)

    if exit_state == "stopped":
        assert instances.stop_instance("test") == 0
    else:
        with pytest.raises(ToolchainError, match="Init 未确认正常关闭"):
            instances.stop_instance("test")
    assert record["state"] == exit_state
    if platform == "nt":
        process.send_signal.assert_not_called()
    else:
        process.send_signal.assert_called_once_with(instances.signal.SIGTERM)
