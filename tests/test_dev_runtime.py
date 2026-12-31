# SPDX-License-Identifier: Apache-2.0
"""试验桌面与日用实例的目录、配置及启停边界。"""

import json
import os
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from ghrah_toolchain import dev_operation
from ghrah_toolchain.dev_environment import locate, open_environment
from ghrah_toolchain.dev_runtime import (
    _check_plan,
    _trial_layout,
    _user_dirs,
    run_trial,
    runtime_env,
)
from ghrah_toolchain.errors import LayoutError

LAYOUT = """
id = "ghrah"
[profile]
summary = "正式组合"
[services.observer]
[services.subject]
[services.core-abilities]
[services.agentconf-client]
[settings.observer]
port = 4112
[settings.subject]
workspace_protected_roots = ["~/.agentconf"]
[projections.subject.db]
kind="instance-path"
base="data"
path="subject-project"
to="/data_dir"
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "开发 环境"
    root.mkdir()
    (root / "environment.toml").write_text(
        'schema=1\nname="default"\nid="0123456789abcdef0123456789abcdef"\ntarget="linux-x86_64-gnu"'
    )
    monkeypatch.setattr(dev_operation, "execution_target", lambda: "linux-x86_64-gnu")
    monkeypatch.setenv("GHRAH_HOME", str(tmp_path / "daily"))
    return open_environment(
        locate(directory=root, bases=SimpleNamespace(user_cache_path=root.parent))
    )


def plan(env):
    layout = tomllib.loads(_trial_layout(LAYOUT, env))
    assert "profile" not in layout and layout["id"] == "ghrah-trial"
    services = {}
    for key in layout["services"]:
        services[key] = dict(
            settings=layout["settings"].get(key, {}),
            projections=list(layout["projections"].get(key, {}).values()),
        )
    return dict(id=layout["id"], services=services)


def test_trial_layout_normalizes_windows_source_before_hashing(env):
    windows = LAYOUT.replace("\n", "\r\n")
    assert _trial_layout(windows, env) == _trial_layout(LAYOUT, env)


def test_trial_has_one_database_and_keeps_mount_identity(env):
    doc = plan(env)
    services = doc["services"]
    assert services["observer"]["settings"]["port"] == 0
    assert tomllib.loads(LAYOUT)["settings"]["observer"]["port"] == 4112
    roots = services["subject"]["settings"]["workspace_protected_roots"]
    assert {"~/.agentconf", str(env.trial.data), os.environ["GHRAH_HOME"]} <= set(roots)
    assert all(not env.workspaces.is_relative_to(Path(path)) for path in roots)
    bases = {"instance": env.trial.root, "data": env.trial.data}
    for key in ("subject", "core-abilities", "agentconf-client"):
        paths = {r["to"]: bases[r["base"]] / r["path"] for r in services[key]["projections"]}
        assert paths["/agentconf_db_path"] == env.agentconf_db
        if key == "subject":
            assert paths["/workspace_root"] == env.workspaces
            assert not env.workspaces.is_relative_to(env.trial.data)
    (env.root / "runtime-plan.json").write_text(json.dumps(doc))
    _check_plan(env, env.root)


@pytest.mark.parametrize("problem", ["fixed", "missing", "redirect", "private", "daily"])
def test_refuse_foreign_or_changed_plan(env, problem):
    doc = plan(env)
    services = doc["services"]
    match problem:
        case "fixed":
            services["observer"]["settings"]["port"] = 4112
        case "missing":
            services["agentconf-client"]["projections"] = []
        case "redirect":
            services["core-abilities"]["settings"]["agentconf_db_path"] = "/other"
        case "private":
            services["subject"]["settings"]["workspace_protected_roots"] = []
        case "daily":
            doc["id"] = "ghrah"
    (env.root / "runtime-plan.json").write_text(json.dumps(doc))
    with pytest.raises(LayoutError, match="试验组合"):
        _check_plan(env, env.root)


@pytest.mark.parametrize(
    "bad",
    [
        LAYOUT.replace('base="data"', 'base="instance"'),
        LAYOUT + "\n[settings.agentconf-client]\nagentconf_db_path='/daily/config.db'",
        LAYOUT.replace("[services.subject]", ""),
    ],
)
def test_invalid_base(env, bad):
    with pytest.raises(LayoutError):
        _trial_layout(bad, env)


def test_runtime_paths_and_parent(env):
    parent = {
        "PATH": os.defpath,
        "HOME": "/old",
        "USERPROFILE": "/other",
        "GHRAH_SUBJECT_DB_PATH": "old",
        "MEI_INDEX": "old",
        "MODEL_API_KEY": "unused",
        "UV_FIND_LINKS": "old",
        "PYTHONPATH": "old",
        "XDG_DATA_HOME": "old",
    }
    result = runtime_env(env, parent)
    assert parent["HOME"] == "/old" and parent["MEI_INDEX"] == "old"
    assert not {"GHRAH_SUBJECT_DB_PATH", "PYTHONPATH", "MODEL_API_KEY", "MEI_INDEX"} & result.keys()
    assert result["GHRAH_HOME"] == str(env.ghrah_home)
    assert result["HOME"] == str(env.home)
    python_dir = Path(sys.base_prefix) if os.name == "nt" else Path(sys.executable).resolve().parent
    assert str(python_dir) in result["PATH"].split(os.pathsep)
    assert result["UV_FIND_LINKS"] == env.wheels.as_uri()
    assert result["UV_OFFLINE"] == result["UV_NO_INDEX"] == "1"
    assert Path(result["WEBVIEW2_USER_DATA_FOLDER"]).is_relative_to(env.home)
    assert Path(result["XDG_DATA_HOME"]).is_relative_to(env.home)
    assert Path(result["XDG_CACHE_HOME"]) == env.cache_root
    windows = _user_dirs(env, True)
    assert windows["HOME"] == windows["USERPROFILE"] == env.home
    assert windows["APPDATA"] != windows["LOCALAPPDATA"]
    assert windows["TEMP"] == windows["TMP"] == env.cache_root / "tmp"


def test_no_database_alias_or_runtime_override(env, tmp_path):
    env.agentconf_db.parent.mkdir(parents=True)
    original = tmp_path / "original"
    original.write_bytes(b"sample")
    env.agentconf_db.hardlink_to(original)
    with pytest.raises(LayoutError, match="共享"):
        run_trial(env, "start")
    env.trial.distro_toml.write_text('[runtime.env]\nGHRAH_SUBJECT_WORKSPACE_ROOT="other"')
    with pytest.raises(LayoutError, match="Subject"):
        run_trial(env, "start")
    assert original.read_bytes() == b"sample"


def test_no_link_to_daily_workspace(env, tmp_path):
    env.trial.root.mkdir(parents=True)
    try:
        env.workspaces.symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("当前用户不能建立符号链接")
    with pytest.raises(LayoutError, match="链接"):
        run_trial(env, "start")


@pytest.mark.parametrize(
    "relative",
    ["subject-project/projects/abc/.ghrah-workspaces.sqlite3", "agentconf/config.db-wal"],
)
def test_no_linked_workspace_db_or_journal(env, tmp_path, relative):
    file = env.trial.data / relative
    file.parent.mkdir(parents=True)
    original = tmp_path / "shared"
    original.touch()
    file.hardlink_to(original)
    with pytest.raises(LayoutError, match="共享"):
        run_trial(env, "start")


def test_personal_chat_worker_shares_only_trial_database(env):
    layout = tomllib.loads(
        _trial_layout(
            LAYOUT
            + """
[templates.project-agent-runtime]
[project_agents]
template = "project-agent-runtime"
subject = "subject"
""",
            env,
        )
    )
    key = layout["project_agents"]["template"]
    rule = layout["projections"][key]["trial-agentconf-db-path"]
    assert rule == {
        "kind": "instance-path",
        "base": "data",
        "path": "agentconf/config.db",
        "to": "/agentconf_db_path",
    }
    doc = plan(env)
    doc["project_agents"] = layout["project_agents"]
    doc["templates"] = {key: {"settings": {}, "projections": [rule]}}
    path = env.root / "runtime-plan.json"
    path.write_text(json.dumps(doc))
    _check_plan(env, env.root)
    rule["path"] = "other.db"
    path.write_text(json.dumps(doc))
    with pytest.raises(LayoutError):
        _check_plan(env, env.root)
