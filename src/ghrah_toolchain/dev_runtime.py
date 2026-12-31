# SPDX-License-Identifier: Apache-2.0
"""从已安装的桌面组合派生本机试验布局，复用完整的快照和发行版验证。"""

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import tomlkit
from mei.package_contract import digest
from mei.package_store import open_snapshot

from ghrah_toolchain.dev_environment import DevEnvironment, _daily_roots, _ordinary
from ghrah_toolchain.dev_operation import child_env, resolve_operation
from ghrah_toolchain.errors import LayoutError
from ghrah_toolchain.layout import DistroToml
from ghrah_toolchain.package_release import LAYOUT, assemble_snapshot
from ghrah_toolchain.release_output import PINS, PLAN
from ghrah_toolchain.runtime_ref import RuntimeRefManager

TRIAL_ID = "ghrah-trial"
DATABASE = "agentconf/config.db"
WORKSPACES = "workspaces"
_BINDINGS = {
    "agentconf-client": {"agentconf_db_path": DATABASE},
    "core-abilities": {"agentconf_db_path": DATABASE, "data_dir": "core-management"},
    "subject": {
        "agentconf_db_path": DATABASE,
        "data_dir": "subject-project",
        "project_data_root": "subject-project/projects",
        "workspace_root": WORKSPACES,
    },
}


def _bindings(doc: dict) -> dict:
    # 项目与小九都通过受管模板发起模型调用，工作进程也需要同一份实例数据库。
    if "project_agents" not in doc:
        return _BINDINGS
    template = doc["project_agents"].get("template")
    if not template or template not in doc.get("templates", {}) or template in doc["services"]:
        raise LayoutError("试验组合缺少独立的 Agent 模板")
    return {**_BINDINGS, template: {"agentconf_db_path": DATABASE}}


def _protected(env: DevEnvironment) -> list[str]:
    # 本机专用声明。工作区单独保留目录身份，应用数据和快照均不可挂载。
    paths = _daily_roots() | {
        Path.home() / ".agentconf",
        env.home,
        env.cache_root,
        env.mei_home,
        env.mei_root,
        env.root / "sources",
        env.tools,
        env.wheels,
        env.reports,
        env.trial.generations,
        env.trial.snapshots,
        env.trial.root / "logs",
        env.trial.data,
        env.root / "trial-releases",
    }
    return sorted(map(str, paths))


def _trial_layout(raw: str, env: DevEnvironment) -> str:
    # 读取发行目录和复核快照必须使用相同换行，避免 CRLF 组合派生出两份摘要。
    doc = tomlkit.parse(raw.replace("\r\n", "\n"))
    if doc.get("id") != "ghrah" or not {*_BINDINGS, "observer"} <= set(doc.get("services", {})):
        raise LayoutError("需要带 Observer、项目、模型与 MCP 服务的 ghrah 桌面组合")
    doc["id"] = TRIAL_ID
    # 含本机保护路径，不保留可供打包发布的组合元数据。
    doc.pop("profile", None)
    settings = doc.setdefault("settings", {})
    settings.setdefault("observer", {})["port"] = 0
    subject = settings.setdefault("subject", {})
    protected = subject.get("workspace_protected_roots", [])
    if not isinstance(protected, list) or not all(isinstance(p, str) for p in protected):
        raise LayoutError("无效的工作区保护路径")
    subject["workspace_protected_roots"] = list(dict.fromkeys([*protected, *_protected(env)]))
    projections = doc.setdefault("projections", {})
    for service, fields in _bindings(doc).items():
        rules = projections.setdefault(service, {})
        for field, path in fields.items():
            if field in settings.get(service, {}):
                raise LayoutError(f"组合已显式指定 {service}.{field}，拒绝复用外部存储")
            base = "instance" if field == "workspace_root" else "data"
            wanted = {"kind": "instance-path", "base": base, "path": path, "to": "/" + field}
            matches = [r for r in rules.values() if r.get("to") == wanted["to"]]
            if matches:
                if matches != [wanted]:
                    raise LayoutError(f"组合投影冲突: {service}.{field}")
                continue
            name = "trial-" + field.replace("_", "-")
            if name in rules:
                raise LayoutError(f"组合投影重名: {service}.{name}")
            rules[name] = wanted
    return tomlkit.dumps(doc)


def _release(env: DevEnvironment, revision: int) -> Path:
    directory = env.root / "trial-releases"
    _ordinary(directory)
    out = directory / str(revision)
    _ordinary(out)
    return out


def assemble_trial(env: DevEnvironment) -> dict:
    """从同一 mei 快照派生独立发行目录，禁止修改正式组合或其锁。"""
    resolve_operation(env, "assemble")
    with tempfile.TemporaryDirectory(dir=env.root) as tmp:
        base = Path(tmp) / "original"
        original = assemble_snapshot(env.mei_root, "ghrah", base)
        out = _release(env, original["revision"])
        layout = Path(tmp) / LAYOUT
        layout.write_text(
            _trial_layout((base / LAYOUT).read_bytes().decode(), env),
            encoding="utf-8",
            newline="\n",
        )
        result = assemble_snapshot(
            env.mei_root,
            TRIAL_ID,
            out,
            layout=layout,
            requirements=base / PINS,
            revision=original["revision"],
        )
        if result["packages"] != original["packages"]:
            raise LayoutError("试验组合的成员与已安装组合不一致")
        return {**result, "base_profile": original["profile"]}


def _user_dirs(env: DevEnvironment, windows: bool) -> dict[str, Path]:
    paths = {
        "HOME": env.home,
        "XDG_CONFIG_HOME": env.home / "config",
        "XDG_DATA_HOME": env.home / "data",
        "XDG_STATE_HOME": env.home / "state",
        "XDG_CACHE_HOME": env.cache_root,
        "WEBVIEW2_USER_DATA_FOLDER": env.home / "webview",
    }
    if windows:
        paths.update(
            USERPROFILE=env.home,
            APPDATA=env.home / "roaming",
            LOCALAPPDATA=env.home / "local",
            TEMP=env.cache_root / "tmp",
            TMP=env.cache_root / "tmp",
        )
    return paths


def runtime_env(env: DevEnvironment, parent: Mapping[str, str]) -> dict[str, str]:
    """为安装和启停试验实例准备独立子进程，避免透传用户凭据和服务覆盖。"""
    op = resolve_operation(env, "assemble")
    allowed = {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"}
    clean = {k: v for k, v in parent.items() if k.upper() in allowed}
    result = child_env(op, clean)
    # 独立 HOME 下 uv 无法从用户安装位置发现当前解释器。
    # Windows venv 的 python.exe 是启动器，resolve() 无法定位基础解释器。
    python_dir = Path(sys.base_prefix) if os.name == "nt" else Path(sys.executable).resolve().parent
    result["PATH"] = os.pathsep.join(
        dict.fromkeys(
            filter(
                None,
                (
                    str(env.tools / ("Scripts" if os.name == "nt" else "bin")),
                    str(python_dir),
                    *result.get("PATH", "").split(os.pathsep),
                ),
            )
        )
    )
    paths = _user_dirs(env, os.name == "nt")
    for path in [*paths.values(), env.cache_root / "uv"]:
        _ordinary(path)
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    result.update({key: str(value) for key, value in paths.items()})
    result.update(UV_LINK_MODE="copy", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
    return result


def _check_data(env: DevEnvironment) -> None:
    trial = env.trial
    if DistroToml.load(trial.root).environment:
        raise LayoutError("试验实例不能使用外部 Subject 启动覆盖")
    for path in (
        env.workspaces,
        env.agentconf_db.parent,
        trial.data / "subject-project",
        trial.data / "subject-project/projects",
        trial.data / "core-management",
        trial.data / "abilities",
        trial.data / "init",
    ):
        _ordinary(path)
    databases = [
        env.agentconf_db,
        trial.data / "subject-project/project.sqlite3",
        trial.data / "core-management/core.sqlite3",
        trial.data / "init/service-policy.sqlite3",
        trial.data / "init/project-agent-desired.sqlite3",
    ]
    projects = trial.data / "subject-project/projects"
    if projects.is_dir():
        for project in projects.iterdir():
            if project.is_symlink() or project.is_junction() or project.is_dir():
                _ordinary(project)
                databases.append(project / ".ghrah-workspaces.sqlite3")
    for db in databases:
        for suffix in ("", "-wal", "-shm", "-journal"):
            file = Path(str(db) + suffix)
            _ordinary(file, file=True)
            if file.exists() and file.stat().st_nlink != 1:
                raise LayoutError(f"试验数据库不能与其他目录共享文件: {file}")


def _check_plan(env: DevEnvironment, release: Path) -> dict:
    """不让原桌面布局、旧的外置数据路径或固定端口进入试验启动入口。"""
    path = release / PLAN
    _ordinary(path, file=True)
    try:
        plan = json.loads(path.read_bytes())
        services = plan["services"]
        observer = services["observer"]["settings"]
        if plan["id"] != TRIAL_ID or type(observer["port"]) is not int or observer["port"] != 0:
            raise ValueError
        protected = services["subject"]["settings"]["workspace_protected_roots"]
        if not set(_protected(env)) <= set(protected):
            raise ValueError
        for key, fields in _bindings(plan).items():
            service = services[key] if key in services else plan["templates"][key]
            for field, value in fields.items():
                base = "instance" if field == "workspace_root" else "data"
                rules = [p for p in service["projections"] if p["to"] == "/" + field]
                if field in service["settings"] or [
                    (p["kind"], p["base"], p["path"]) for p in rules
                ] != [("instance-path", base, value)]:
                    raise ValueError
    except (KeyError, ValueError, OSError, TypeError) as exc:
        raise LayoutError(f"需要匹配本机保护目录和数据投影的试验组合: {path}") from exc
    return plan


def _candidate(env: DevEnvironment) -> Path:
    """修订号只在单个安装根内有效。重建包根后也要核对候选的实际输入。"""
    with open_snapshot(env.mei_root) as installed:
        root, revision, target = installed.identity()
        release = _release(env, revision)
        assembly = _check_plan(env, release).get("assembly", {})
        lock, _ = installed.distribution("ghrah")
        (layout,) = installed.resource("ghrah", "layout", "file").values()
        (pins,) = installed.resource("ghrah", "requirements", "file").values()
        expected = _trial_layout(layout.decode(), env).encode()
        members = json.loads(lock)["members"]
        installed.check_members(members)
        if (
            assembly.get("root") != root
            or assembly.get("revision") != revision
            or assembly.get("snapshot_target") != target
            or assembly.get("lock", {}).get("members") != members
            or assembly.get("layout_sha256") != digest(expected)
            or assembly.get("requirements_sha256") != digest(pins)
        ):
            raise LayoutError("试验发行目录与当前 mei 快照不符，请重新装配")
        return release


def run_trial(
    env: DevEnvironment,
    action: Literal["install", "update", "start", "status", "stop"],
    *,
    check: bool = False,
) -> dict:
    """用当前工具链的独立进程管理 trial，启动后由 status 获取真实回环地址。"""
    if action not in {"install", "update", "start", "status", "stop"}:
        raise LayoutError("不支持的试验实例操作")
    if check and action != "update":
        raise LayoutError("只允许检查试验实例更新")
    command = [
        sys.executable,
        "-IB",
        "-X",
        "utf8",
        "-m",
        "ghrah_toolchain",
        "distro",
        action,
        "trial",
    ]
    if action in {"install", "update", "start"}:
        resolve_operation(env, "assemble")
        _check_data(env)
        if action in {"install", "update"}:
            if action == "install" and env.trial.current.exists():
                raise LayoutError("试验实例已存在，请使用 update")
            command.extend(["--release", str(_candidate(env))])
        if action in {"start", "update"}:
            current = RuntimeRefManager(root=env.ghrah_home).resolve("trial").path
            _check_plan(env, current)
        process_env = runtime_env(env, os.environ)
    else:
        process_env = child_env(resolve_operation(env, "status"), os.environ)
    if check:
        command.append("--check")
    if action != "stop":
        command.append("--json")
    result = subprocess.run(
        command, env=process_env, cwd=env.root, capture_output=True, encoding="utf-8", timeout=180
    )
    if result.returncode:
        raise LayoutError(f"试验实例 {action} 失败: {result.stderr or result.stdout}")
    if action == "stop":
        return {}
    receipt = json.loads(result.stdout)
    if receipt["scope"] != "user" or receipt["data"]["name"] != "trial":
        raise LayoutError("试验实例回执不匹配")
    return receipt["data"]
