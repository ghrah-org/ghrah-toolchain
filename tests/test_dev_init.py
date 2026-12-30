# SPDX-License-Identifier: Apache-2.0
"""持久开发桌面的初始化、重试和生命周期入口。"""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from ghrah_toolchain import cli, dev_init
from ghrah_toolchain.commands import environment
from ghrah_toolchain.dev_environment import locate, open_environment
from ghrah_toolchain.errors import LayoutError

pytestmark = pytest.mark.skipif(
    sys.platform not in {"linux", "win32"}, reason="需要受支持的开发桌面平台"
)


@pytest.fixture
def location(tmp_path, monkeypatch):
    paths = SimpleNamespace(
        user_data_path=tmp_path / "用户 数据", user_cache_path=tmp_path / "缓存"
    )
    monkeypatch.setattr(dev_init, "execution_target", lambda: "linux-x86_64-gnu")
    monkeypatch.setattr("ghrah_toolchain.dev_operation.execution_target", dev_init.execution_target)
    return locate(name="lab", bases=paths)


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    for name in ("pool", "releases", "history"):
        (source / name).mkdir()
    (source / "index.json").write_text("first")
    (source / ".ghrah-local-source").write_text("fixture")
    wheels = tmp_path / "deps"
    wheels.mkdir()
    (wheels / "demo.whl").write_bytes(b"wheel")

    def verify(path, target, expected=None):
        key = (path / "index.json").read_text()
        if expected and expected != key:
            raise LayoutError("不同索引")
        return key

    monkeypatch.setattr(dev_init, "_verify", verify)
    return dict(source=source, wheels=wheels)


def test_no_writes_on_missing_environment(location, monkeypatch, capsys):
    monkeypatch.setattr(environment, "locate", lambda **kw: location)
    monkeypatch.setenv("GHRAH_HOME", str(location.root / "daily"))
    assert cli.main(["env", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["state"] == "uninitialized"
    for action in ("init", "stop", "start"):
        assert cli.main(["env", action, "--json"]) != 0
        assert json.loads(capsys.readouterr().out)["scope"] == "env"
    assert not location.root.parent.exists()
    with pytest.raises(SystemExit):
        cli.main(["env", "init", "--env", "a", "--env-dir", str(location.root)])


def test_bad_inputs_before_write(location, inputs, monkeypatch):
    with pytest.raises(LayoutError, match="重叠"):
        dev_init.initialize(
            location, source=location.root.parent.parent.parent, wheels=inputs["wheels"]
        )
    with pytest.raises(LayoutError, match="受信"):
        dev_init.initialize(location, **inputs, builder=inputs["source"])
    monkeypatch.setattr(dev_init, "execution_target", lambda: "windows-x86_64")
    with pytest.raises(LayoutError, match="受信发行仓"):
        dev_init.initialize(location, from_github=True, builder=inputs["source"])
    monkeypatch.setattr(dev_init, "execution_target", lambda: "darwin-arm64")
    with pytest.raises(LayoutError, match="Linux"):
        dev_init.initialize(location, **inputs)
    assert not location.root.exists()


def test_directory_lock_and_nonempty(location, inputs):
    location.root.mkdir(parents=True)
    # Windows 同一线程可以重入命名互斥量。
    with dev_init._lock(location.root), ThreadPoolExecutor(max_workers=1) as worker:
        with pytest.raises(LayoutError, match="正在使用"):
            worker.submit(dev_init.initialize, location, **inputs).result(timeout=5)
    assert not list(location.root.iterdir())
    (location.root / "unrelated").touch()
    with pytest.raises(LayoutError, match="不能接管"):
        dev_init.initialize(location, **inputs)


def test_no_redirected_archive(location, inputs):
    try:
        (inputs["source"] / "pool/redirect").symlink_to(inputs["wheels"], target_is_directory=True)
    except OSError:
        pytest.skip("当前用户不能建立符号链接")
    with pytest.raises(LayoutError, match="链接"):
        dev_init.initialize(location, **inputs)
    assert not open_environment(location).project_source.exists()


@pytest.mark.parametrize("target", ["linux-x86_64-gnu", "windows-x86_64"])
def test_consecutive_init_resumes_without_original_files(location, inputs, monkeypatch, target):
    monkeypatch.setattr(dev_init, "execution_target", lambda: target)
    monkeypatch.setattr("ghrah_toolchain.dev_operation.execution_target", lambda: target)

    def fail(env, digest):
        raise LayoutError("中断")

    monkeypatch.setattr(dev_init, "_install", fail)
    with pytest.raises(LayoutError, match="中断"):
        dev_init.initialize(location, **inputs)
    env = open_environment(location)
    assert env.target == target
    if sys.platform != "win32":
        assert env.root.stat().st_mode & 0o777 == 0o700
    before = (env.root / "environment.toml").stat()
    (inputs["source"] / "index.json").write_text("changed")
    with pytest.raises(LayoutError, match="不同索引"):
        dev_init.initialize(location, **inputs)
    (inputs["wheels"] / "demo.whl").write_bytes(b"conflict")
    with pytest.raises(LayoutError, match="同名"):
        dev_init.initialize(location, wheels=inputs["wheels"])
    for path in inputs.values():
        path.rename(path.with_suffix(".moved"))
    installed = []
    monkeypatch.setattr(dev_init, "_install", lambda env, digest: installed.append(env))
    assert dev_init.initialize(location) == env
    assert installed == [env]
    assert (env.root / "environment.toml").stat().st_ino == before.st_ino
    assert (env.project_source / "index.json").read_text() == "first"
    assert (env.wheels / "demo.whl").read_bytes() == b"wheel"
    env.trial.data.mkdir(parents=True)
    (env.trial.data / "existing").touch()
    with pytest.raises(LayoutError, match="已有业务数据"):
        dev_init.initialize(location)


def test_only_report_live_current_desktop(location, inputs, monkeypatch, capsys):
    monkeypatch.setattr(dev_init, "_install", lambda env, digest: None)
    env = dev_init.initialize(location, **inputs)
    env.trial.current.mkdir(parents=True)
    monkeypatch.setattr(environment, "locate", lambda **kw: location)
    state = dict(
        state="running",
        installation=dict(state="ready", generation="new"),
        generation="old",
        init=dict(live=True),
        pid=42,
        addresses=dict(observer="http://127.0.0.1:12345"),
    )

    def status_only(env, action):
        assert action == "status"
        return state

    monkeypatch.setattr(environment, "run_trial", status_only)
    assert "desktop" not in environment._status(env)
    state["generation"] = "new"
    assert cli.main(["env", "start", "--json"]) == 0
    assert (
        json.loads(capsys.readouterr().out)["data"]["desktop"] == "http://127.0.0.1:12345/desktop"
    )
    state["addresses"]["observer"] = "https://example.invalid"
    assert "desktop" not in environment._status(env)


def test_github_arguments_do_not_take_over(location, inputs):
    with pytest.raises(LayoutError, match="不与已有"):
        dev_init.initialize(location, from_github=True, **inputs)
    with pytest.raises(LayoutError, match="受信发行仓"):
        dev_init.initialize(location, from_github=True)
    assert not location.root.exists()
    with pytest.raises(SystemExit):
        cli.main(["env", "init", "--from-repo", "other", "--from-github"])


@pytest.mark.parametrize("target", ["windows-x86_64", "linux-x86_64-gnu"])
def test_signed_source_warm_and_resume(location, inputs, monkeypatch, tmp_path, target):
    monkeypatch.setattr(dev_init, "execution_target", lambda: target)
    import shutil

    from ghrah_toolchain.commands import repo

    builder = tmp_path / "builder"
    (builder / "scripts").mkdir(parents=True)
    for name in ("repo_create.py", "repo_derive.py"):
        (builder / "scripts" / name).touch()
    attempts = []
    monkeypatch.setenv("MEI_INDEX", str(tmp_path / "foreign"))
    monkeypatch.setenv("PNPM_HOME", str(tmp_path / "foreign"))
    monkeypatch.setattr(
        dev_init,
        "resolve_operation",
        lambda env, action: SimpleNamespace(action=action, environment=env, builder=builder),
    )

    def build(cmd, *, env, check, stdout):
        current = open_environment(location)
        assert check and "--keep-wheels" in cmd
        assert env["UV_CACHE_DIR"] == str(current.cache_root / "uv")
        assert env["PNPM_HOME"] == str(current.cache_root / "pnpm")
        assert env["pnpm_config_store_dir"] == str(current.cache_root / "pnpm/store")
        if target == "windows-x86_64":
            assert env["pnpm_config_cache_dir"] == str(current.cache_root / "pnpm/meta")
        assert env["MEI_HOME"] == str(current.mei_home)
        assert "MEI_INDEX" not in env
        dest = cmd[cmd.index("--out") + 1]
        attempts.append(current.id)
        shutil.copytree(inputs["source"], dest)
        shutil.copytree(inputs["wheels"], dest / "wheels")
        if len(attempts) == 1:
            raise OSError("下载中断")

    monkeypatch.setattr(dev_init.subprocess, "run", build)
    monkeypatch.setattr(repo, "_verify", lambda *args: {"index_sha256": "first"})
    installed = []
    monkeypatch.setattr(dev_init, "_install", lambda env, digest: installed.append(digest))
    with pytest.raises(OSError, match="下载中断"):
        dev_init.initialize(location, builder=builder, from_github=True)
    env = open_environment(location)
    assert not env.project_source.exists() and not installed
    assert dev_init.initialize(location, from_github=True) == env
    assert (env.wheels / "demo.whl").read_bytes() == b"wheel"
    assert not (env.project_source / "wheels").exists()
    assert dev_init.initialize(location, from_github=True) == env
    assert attempts == [env.id, env.id] and installed == ["first", "first"]
