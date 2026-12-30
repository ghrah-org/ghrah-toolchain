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


@pytest.mark.parametrize(
    "command",
    [["env", "publish"], ["env", "deploy"], ["repo", "derive", "project", "--component", "."]],
)
def test_exclusive_executors(command, tmp_path):
    parser = _build_parser()
    selected = [*command, "--wxc-exec", str(tmp_path)]
    assert parser.parse_args(selected).wxc_exec == tmp_path
    with pytest.raises(SystemExit):
        parser.parse_args([*selected, "--lxc-exec", str(tmp_path)])


@pytest.fixture
def interrupted(tmp_path):
    from uuid import uuid4

    from ghrah_toolchain import dev_switch

    env = SimpleNamespace(root=tmp_path, id=uuid4(), project_source=tmp_path)
    intent = dict(
        previous="plan-" + "1" * 20,
        candidate="plan-" + "2" * 20,
        profile_sha256=PROFILE,
        running=True,
    )
    assert dev_switch.pending(env) is None
    dev_switch.record(env, intent)
    return env, dev_switch.pending(env)


def test_switch_intent_bound_to_environment_and_generation(interrupted):
    from uuid import uuid4

    from ghrah_toolchain import dev_switch

    env, intent = interrupted
    for field, value in (
        ("previous", "../daily"),
        ("candidate", intent["previous"]),
        ("profile_sha256", ""),
        ("running", 1),
    ):
        dev_switch.record(env, dict(intent, **{field: value}))
        with pytest.raises(LayoutError, match="切换记录"):
            dev_switch.pending(env)
    dev_switch.record(env, intent)
    env.id = uuid4()
    with pytest.raises(LayoutError, match="切换记录"):
        dev_switch.pending(env)


def test_interrupted_after_switch_resumes_start_only(interrupted, monkeypatch):
    from ghrah_toolchain import dev_switch

    env, intent = interrupted

    def prepare(env, **kw):
        assert kw["expected"] == PROFILE
        return dict(status="unchanged")

    calls = []
    state = dict(state="stopped", generation=intent["candidate"])
    monkeypatch.setattr(dev_deploy, "prepare_update", prepare)
    monkeypatch.setattr(environment, "_status", lambda env: state)
    monkeypatch.setattr(environment, "_start", lambda env, state: calls.append("start") or state)
    args = _build_parser().parse_args(["env", "update", "--dry-run"])
    environment._deploy(env, args, state, intent)
    assert dev_switch.pending(env) == intent and not calls
    args.dry_run = False
    args.profile_sha256 = "a" * 64
    with pytest.raises(LayoutError, match="切换记录"):
        environment._deploy(env, args, state, intent)
    args.profile_sha256 = PROFILE
    environment._deploy(env, args, state, intent)
    assert calls == ["start"] and dev_switch.pending(env) is None


def test_publish_fix_after_rollback_requires_live_previous(interrupted, monkeypatch):
    from ghrah_toolchain import dev_switch

    env, intent = interrupted
    state = dict(state="stopped", generation=intent["previous"])
    args = _build_parser().parse_args(["env", "publish"])
    with pytest.raises(LayoutError, match="先续办"):
        environment._deploy(env, args, state, intent)
    state.update(state="running", desktop="url")
    receipt = dict(profile=dict(sha256="a" * 64))
    monkeypatch.setattr(dev_deploy, "publish", lambda *a, **kw: receipt)
    args.dry_run = True
    environment._deploy(env, args, state, intent)
    assert dev_switch.pending(env) == intent
    args.dry_run = False
    environment._deploy(env, args, state, intent)
    assert dev_switch.pending(env) is None


def test_recover_missing_link_checks_boot_and_plan(interrupted, monkeypatch):
    from ghrah_toolchain import dev_switch

    env, intent = interrupted
    env.ghrah_home = env.root
    env.trial = SimpleNamespace(
        root=env.root, current=env.root / "current", generations=env.root / "generations"
    )
    calls = []
    monkeypatch.setattr(dev_switch, "assert_instance_stopped", lambda root: None)
    monkeypatch.setattr(dev_switch.update_journal, "require_idle", lambda trial: None)
    boot = SimpleNamespace(default="daily/" + intent["previous"])
    monkeypatch.setattr(dev_switch, "BootToml", SimpleNamespace(load=lambda home: boot))
    monkeypatch.setattr(dev_switch, "repoint_current", lambda root, name: calls.append(name))
    with pytest.raises(LayoutError, match="拒绝覆盖"):
        dev_switch.recover_link(env, intent)
    boot.default = "trial/" + intent["previous"]
    info = SimpleNamespace(runtime_plan_sha256="a" * 64, pins_sha256="b" * 64)
    monkeypatch.setattr(dev_switch, "require_formal_generation", lambda tree: info)
    monkeypatch.setattr(dev_switch, "_check_plan", lambda *args: dict(source_commit="c" * 40))
    with pytest.raises(LayoutError, match="原代"):
        dev_switch.recover_link(env, intent)
    assert not calls
    intent["previous"] = dev_switch.generation_spec(
        dict(source_commit="c" * 40), info.runtime_plan_sha256, info.pins_sha256
    ).gen_id()
    boot.default = "trial/" + intent["previous"]
    dev_switch.recover_link(env, intent)
    assert calls == [intent["previous"]]
    env.trial.current.mkdir()
    with pytest.raises(LayoutError, match="拒绝覆盖"):
        dev_switch.recover_link(env, intent)
