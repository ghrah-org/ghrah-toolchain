# SPDX-License-Identifier: Apache-2.0
"""用户工作流：真实 Git 与磁盘状态，构建边界使用已有隔离产物夹具。"""

from __future__ import annotations

import json
import os
import time
import tomllib
from pathlib import Path

import psutil
import pytest
import test_install_packages as install_support
from formal_generation_fixture import write_plan

from ghrah_toolchain.cli import _build_parser, _service_argv, main
from ghrah_toolchain.errors import RuntimeRefError
from ghrah_toolchain.init_generation import PINS, PLAN
from ghrah_toolchain.layout import BootToml
from ghrah_toolchain.materialize import FINGERPRINT_NAME, GENERATION_TOML, generation_fingerprint
from ghrah_toolchain.runtime_ref import RuntimeRefManager, _lock_is_stale

home = install_support.home
repo = install_support.repo
fake_build = install_support.fake_build


def test_named_service_route_keeps_whole_instance_command():
    parser = _build_parser()
    whole = parser.parse_args(_service_argv(["distro", "stop", "service"]))
    assert whole.name == "service" and not hasattr(whole, "service_action")
    install = parser.parse_args(
        _service_argv(["distro", "install", "service", "--release", "dist"])
    )
    assert (install.name, install.release) == ("service", "dist")
    named = parser.parse_args(_service_argv(["distro", "stop", "service", "status", "--json"]))
    assert (named.name, named.service_action, named.json) == ("stop", "status", True)
    default = parser.parse_args(_service_argv(["service", "start", "counter"]))
    assert (default.name, default.service_action, default.service_id) == (None, "start", "counter")


@pytest.fixture
def releases(tmp_path, monkeypatch):
    first = tmp_path / "first"
    second = tmp_path / "second"
    write_plan(first, "a" * 40)
    write_plan(second, "b" * 40)

    def prepare(layout, source, spec, requirements, config):
        target = layout.generations / spec.gen_id()
        target.mkdir(parents=True, exist_ok=True)
        (target / PLAN).write_bytes((source / PLAN).read_bytes())
        (target / PINS).write_bytes(requirements)
        (target / GENERATION_TOML).write_text(spec.canonical_content())
        (target / FINGERPRINT_NAME).write_text(generation_fingerprint(spec) + "\n")
        return target

    monkeypatch.setattr("ghrah_toolchain.init_generation._prepare", prepare)
    return first, second


def test_install_check_update_and_config_workflow(home, releases, capsys):
    first, second = releases
    assert main(["distro", "install", "demo", "--release", str(first), "--json"]) == 0
    installed = json.loads(capsys.readouterr().out)["data"]
    assert installed["started"] is False
    data = home / "demo" / "data"
    (data / "task.txt").write_text("preserved")
    before = (home / "demo" / "current").readlink()
    assert main(["update", "demo", "--release", str(second), "--check", "--json"]) == 0
    check = json.loads(capsys.readouterr().out)["data"]
    assert check["update_available"] and check["current"] == before.name
    assert (home / "demo" / "current").readlink() == before
    assert main(["update", "demo", "--release", str(second), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["commit"] == "b" * 40
    assert (data / "task.txt").read_text() == "preserved"
    snapshots = list((home / "demo" / "snapshots").iterdir())
    assert len(snapshots) == 1
    assert (snapshots[0] / "data" / "task.txt").read_text() == "preserved"
    assert main(["distro", "default", "demo"]) == 0
    capsys.readouterr()
    assert main(["distro", "status", "demo", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)["data"]
    assert status["installation"]["commit"] == "b" * 40
    assert status["state"] == "stopped" and status["health"] == "not-probed"


def test_install_current_release_reuses_the_running_generation(home, releases, capsys, monkeypatch):
    release, _ = releases
    argv = ["distro", "install", "demo", "--release", str(release), "--json"]
    assert main(argv) == 0
    first = json.loads(capsys.readouterr().out)["data"]
    root = home / "demo"
    session = {
        "schema": 1,
        "token": "a" * 32,
        "pid": os.getpid(),
        "created": psutil.Process().create_time(),
        "state": "running",
        "generation": first["generation"],
    }
    (root / ".session.json").write_text(json.dumps(session))
    monkeypatch.setattr(
        "ghrah_toolchain.init_generation._prepare",
        lambda *args: pytest.fail("重复安装不应重新物化当前代"),
    )
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)["data"] == first
    assert json.loads((root / ".session.json").read_text()) == session
    assert len(list((root / "generations").iterdir())) == 1
    assert not (root / "snapshots").exists()


@pytest.mark.parametrize("invocation", ["install", "create"])
def test_failed_first_install_leaves_no_declaration(home, tmp_path, invocation, capsys):
    assert main([invocation, "bad", "--release", str(tmp_path), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["data"] is None
    assert not (home / "bad" / "distro.toml").exists()
    assert not (home / "bad" / "current").exists()
    assert not (home / "boot.toml").exists()


@pytest.mark.parametrize("option", ["--repo", "--adopt-legacy-data"])
def test_prototype_install_options_are_retired(home, tmp_path, option):
    with pytest.raises(SystemExit, match="2"):
        main(["install", "demo", "--release", str(tmp_path), option])
    assert not (home / "demo").exists()


def test_config_preserves_toml11_comments_unknown_keys_and_backup(home, capsys):
    root = home / "demo"
    root.mkdir(parents=True)
    path = root / "distro.toml"
    original = """# 用户维护的说明
distro = {
 scenario = "\\x41\\e",
}
secret = "do-not-display"
[runtime]
subject_port = 4112 # 本机端口
[custom]
untouched = [1, 2]
"""
    path.write_text(original)
    assert main(["config", "set", "demo", "runtime.subject_port", "4321"]) == 0
    capsys.readouterr()
    rewritten = path.read_text()
    assert "# 用户维护的说明" in rewritten and "# 本机端口" in rewritten
    parsed = tomllib.loads(rewritten)
    assert parsed["custom"] == {"untouched": [1, 2]}
    assert parsed["distro"]["scenario"] == "A\x1b"
    assert path.with_suffix(".toml.bak").read_text() == original
    assert main(["config", "show", "demo", "--json"]) == 0
    assert "do-not-display" not in capsys.readouterr().out
    before = path.read_bytes()
    for key, value in [
        ("runtime.subject_port", "true"),
        ("data.root", "relative"),
        ("distro.ref.gate", "full"),
        ("secret", "overwrite"),
    ]:
        assert main(["config", "set", "demo", key, value]) == 1
        assert path.read_bytes() == before


def test_config_does_not_move_existing_data(home, tmp_path):
    root = home / "demo"
    (root / "data").mkdir(parents=True)
    (root / "distro.toml").write_text("")
    (root / "data" / "subject.db").write_bytes(b"business-data")
    assert main(["config", "set", "demo", "data.root", str(tmp_path / "other")]) == 1
    assert (root / "distro.toml").read_text() == ""
    assert (root / "data" / "subject.db").read_bytes() == b"business-data"


def test_starting_supervisor_blocks_config_and_update(home, releases, capsys):
    first, second = releases
    assert main(["install", "demo", "--release", str(first)]) == 0
    capsys.readouterr()
    root = home / "demo"
    record = {
        "schema": 1,
        "token": "a" * 32,
        "pid": os.getpid(),
        "created": psutil.Process().create_time(),
        "state": "starting",
        "generation": "2026.09",
    }
    (root / ".session.json").write_text(json.dumps(record))
    before = (root / "distro.toml").read_bytes()
    assert main(["config", "set", "demo", "runtime.subject_port", "4321"]) == 1
    assert main(["update", "demo", "--release", str(second), "--json"]) == 1
    assert "后台管理进程仍在运行" in capsys.readouterr().out
    assert (root / "distro.toml").read_bytes() == before


def test_self_config_is_separate_and_preferences_are_consumed(home, capsys):
    assert main(["self", "config", "set", "self.output", "json"]) == 0
    capsys.readouterr()
    assert main(["list"]) == 0
    assert json.loads(capsys.readouterr().out)["data"] == []
    assert main(["self", "status"]) == 0
    assert json.loads(capsys.readouterr().out)["scope"] == "toolchain"
    assert main(["self", "config", "set", "runtime.subject_port", "4321", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["scope"] == "toolchain"
    assert not (home / "boot.toml").exists()
    assert not list(home.glob("*/distro.toml"))


def test_boot_menu_preserves_manual_content(home):
    home.mkdir(parents=True)
    path = home / "boot.toml"
    path.write_text('# 保留\ndefault="demo/v1" # 选择\ncustom="manual"\n')
    boot = BootToml.load()
    boot.default = "demo/v2"
    boot.save()
    assert "# 保留" in path.read_text() and "# 选择" in path.read_text()
    assert tomllib.loads(path.read_text())["custom"] == "manual"


def test_failed_fetch_does_not_use_stale_local_candidate(home, repo, monkeypatch):
    import subprocess

    manager = RuntimeRefManager(root=home, repo=repo)
    monkeypatch.setattr(
        manager,
        "_run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, stdout="", stderr="offline"),
    )
    from ghrah_toolchain.runtime_ref import RefSource

    with pytest.raises(RuntimeRefError, match="fetch 失败"):
        manager._resolve_candidate(RefSource.parse("latest"), fetch=True, repo=repo)


def test_active_long_build_lock_is_not_reclaimed(home):
    home.mkdir(parents=True)
    path = home / ".bootloader.lock"
    path.write_text(str(os.getpid()))
    old = time.time() - 7200
    os.utime(path, (old, old))
    assert _lock_is_stale(path, stale_after=600) is False
    # O_EXCL 创建和 PID 写入之间的窗口也不能回收。
    path.write_text("")
    assert _lock_is_stale(path, stale_after=600) is False


def test_concurrent_manual_edit_is_not_overwritten(home, monkeypatch):
    import tomlkit

    from ghrah_toolchain.errors import LayoutError
    from ghrah_toolchain.toml_io import edit_toml

    home.mkdir(parents=True)
    path = home / "config.toml"
    path.write_text('[self]\noutput = "text"\n')
    real_dumps = tomlkit.dumps

    def change_during_render(document):
        path.write_text('# external editor\n[self]\noutput = "json"\n')
        return real_dumps(document)

    monkeypatch.setattr(tomlkit, "dumps", change_during_render)
    with pytest.raises(LayoutError, match="其他程序"):
        edit_toml(path, {"self.log_tail": 50})
    assert "# external editor" in path.read_text()


def test_replace_failure_preserves_original_and_reports_json(home, monkeypatch, capsys):
    root = home / "demo"
    root.mkdir(parents=True)
    path = root / "distro.toml"
    path.write_text("# manual\n")
    real_replace = os.replace

    def fail_target(source, destination):
        if Path(destination) == path:
            raise OSError("simulated disk failure")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_target)
    assert main(["config", "set", "demo", "runtime.subject_port", "4321", "--json"]) == 1
    assert "simulated disk failure" in json.loads(capsys.readouterr().out)["diagnostics"][0]
    assert path.read_text() == "# manual\n"
    assert not list(root.glob(".distro.toml.*"))


def test_failed_rollback_keeps_recovery_artifacts(home, repo, fake_build, monkeypatch):
    support = install_support
    support._write_packages_distro(home, repo)
    RuntimeRefManager().ensure(distro="generic")
    candidate = install_support._commit(repo, "b", "2026-10-01T10:00:00 +0000")

    def fail(*args, **kwargs):
        raise OSError("simulated write failure")

    monkeypatch.setattr(RuntimeRefManager, "_write_boot_toml", fail)
    monkeypatch.setattr(RuntimeRefManager, "_rollback", fail)
    with pytest.raises(RuntimeRefError, match="回退未完成"):
        RuntimeRefManager().ensure(distro="generic", update=True)
    tree = (home / "generic" / "current").resolve()
    assert tree.is_dir()
    from ghrah_toolchain.materialize import read_generation

    assert read_generation(tree).base_commit == candidate


@pytest.mark.parametrize(
    "canonical, alias",
    [
        (
            ["distro", "install", "demo", "--release", "dist"],
            ["create", "demo", "--release", "dist"],
        ),
        (["distro", "start", "demo"], ["start", "demo"]),
        (["distro", "list"], ["ps"]),
    ],
)
def test_aliases_use_same_handler(canonical, alias):
    parser = _build_parser()
    assert parser.parse_args(canonical).func is parser.parse_args(alias).func
