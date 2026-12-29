# SPDX-License-Identifier: Apache-2.0
"""开发桌面命令的作用范围、精确选版与停机窗口。"""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from ghrah_toolchain import dev_deploy
from ghrah_toolchain.cli import _build_parser
from ghrah_toolchain.commands import environment
from ghrah_toolchain.errors import LayoutError

PROFILE = "b" * 64


def test_short_commands_and_option_boundaries():
    parser = _build_parser()
    args = parser.parse_args(["env", "deploy"])
    assert args.component is args.builder is args.env is args.env_dir is None
    assert not args.package and not args.dry_run
    selected = parser.parse_args(
        ["env", "publish", "--package", "settings", "--dry-run", "--env", "ui"]
    )
    assert selected.package == ["settings"] and selected.dry_run and selected.env == "ui"
    for args in (["update", "--builder", "/other"], ["publish", "--profile-sha256", PROFILE]):
        with pytest.raises(SystemExit):
            parser.parse_args(["env", *args])


@pytest.mark.parametrize("action", ["publish", "deploy", "update"])
@pytest.mark.parametrize("dry_run", [True, False])
def test_command_boundaries(monkeypatch, tmp_path, action, dry_run):
    import mei.package_contract as contract

    monkeypatch.setattr(contract, "IDENTITY", ("development_revision",))
    args = _build_parser().parse_args(["env", action, *(["--dry-run"] if dry_run else [])])
    calls = []

    def publish(env, **kw):
        calls.append(("publish", kw["dry_run"]))
        return {"status": "unchanged", "profile": {"sha256": PROFILE}}

    def prepare(env, **kw):
        calls.append(("prepare", kw["expected"], kw["dry_run"]))
        return {"status": "unchanged"}

    monkeypatch.setattr(dev_deploy, "publish", publish)
    monkeypatch.setattr(dev_deploy, "prepare_update", prepare)
    monkeypatch.setattr(environment, "_switch", lambda *a: pytest.fail("不应切换"))
    result = environment._deploy(
        SimpleNamespace(project_source=tmp_path), args, {"state": "running"}
    )
    assert result["state"] == "running"
    if action == "publish" or (action == "deploy" and dry_run):
        assert calls == [("publish", dry_run)]
    elif action == "deploy":
        assert calls == [("publish", False), ("prepare", PROFILE, False)]
    else:
        assert calls == [("prepare", None, dry_run)]


@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize("fail", [False, True])
def test_switch_preserves_state_and_recovers_old_generation(monkeypatch, running, fail):
    state = {"generation": "old", "state": "running" if running else "stopped"}
    actions = []

    def run(env, action):
        actions.append(action)
        if action == "stop":
            state["state"] = "stopped"
        elif action == "update":
            assert state["state"] == "stopped"
            if fail:
                raise LayoutError("预检后物化失败")
            state["generation"] = "new"
        elif action == "start":
            state.update(state="running", desktop="url")
        return dict(state)

    monkeypatch.setattr(environment, "_status", lambda env: dict(state))
    monkeypatch.setattr(environment, "run_trial", run)
    report = dict(previous="old", candidate="new")
    with pytest.raises(LayoutError, match="物化失败") if fail else nullcontext():
        environment._switch(None, report)
    assert actions == (["stop", "update", "start"] if running else ["update"])
    assert state["generation"] == ("old" if fail else "new")


def test_reject_changed_target_before_sync(monkeypatch, tmp_path):
    monkeypatch.setattr(dev_deploy, "resolve_operation", lambda *a: None)
    monkeypatch.setattr(
        dev_deploy,
        "RuntimeRefManager",
        lambda **kw: SimpleNamespace(
            resolve=lambda name: SimpleNamespace(path=tmp_path, version="old")
        ),
    )
    monkeypatch.setattr(dev_deploy, "_check_plan", lambda *a: {"assembly": {}})
    monkeypatch.setattr(dev_deploy, "_lock", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(dev_deploy, "_verify", lambda *a: "index")
    monkeypatch.setattr(
        dev_deploy,
        "preview",
        lambda *a, **kw: dict(compatible=True, selected=[dict(id="ghrah", sha256=PROFILE)]),
    )
    monkeypatch.setattr(dev_deploy, "mei_command", lambda *a: pytest.fail("不应同步"))
    env = SimpleNamespace(
        ghrah_home=tmp_path, mei_root=tmp_path, project_source=tmp_path, target="host"
    )
    with pytest.raises(LayoutError, match="重新预览"):
        dev_deploy.prepare_update(env, expected="a" * 64, dry_run=False)


def test_installed_root_ahead_of_desktop():
    pins = {"ghrah": {"id": "ghrah"}, "web": {"id": "web", "sha256": "new"}}
    assembly = {"revision": 2, "lock": {"members": [pins["web"]]}}
    assert dev_deploy._matches(assembly, pins, 2)
    assert not dev_deploy._matches(assembly, pins, 3)
    assert not dev_deploy._matches(assembly, dict(pins, web={"id": "web", "sha256": "old"}), 2)
