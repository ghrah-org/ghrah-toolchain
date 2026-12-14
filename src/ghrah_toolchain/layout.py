# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# # SPDX-License-Identifier: Apache-2.0

"""~/.ghrah 用户级安装域布局读写（GPT）：boot.toml / distro.toml / 目录结构。

零 ghrah 依赖（tomllib 3.11+）；**缺省读容忍**——boot.toml / distro.toml
不存在时返回空世界，不抛异常。

含数据面路径助手（resolve_data_root / build_data_plane_env / ensure_data_dirs，
自 boot.py 迁入，避免 snapshot → boot → snapshot 循环导入）与配置写入底座
（BootToml.save 原子写、render_distro_toml 模板、snapshots_dir 规则）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from ghrah_toolchain.errors import LayoutError

# 已退役的安装模式键值：worktree 形态（git worktree 版本树 + 发行级 env + 自管
# .pth）存量声明若仍写该值，load 显式报错而非静默容忍。
_RETIRED_INSTALL_MODE = "worktree"

# ~/.ghrah 顶层保留名：Ability 安装存储根在发行版目录下（``<distro>/ability``），
# 因此顶层不应出现同名目录，``ability`` 也不能被当作发行版名。
ABILITY_RESERVED_NAME = "ability"

# 数据面五项 env 常量（自 boot.py 迁入；boot.py 保留同名 re-export 视图）
ENV_DB_PATH = "GHRAH_SUBJECT_DB_PATH"
ENV_TASKSTORE_DB = "GHRAH_SUBJECT_TASKSTORE_DB"
ENV_MANIFEST_ROOT = "GHRAH_SUBJECT_MANIFEST_ROOT"
ENV_PROJECT_ROOT_TEMPLATE = "GHRAH_SUBJECT_PROJECT_DEFAULT_ROOT_LOCATOR_TEMPLATE"
ENV_WORKSPACE_ROOT = "GHRAH_SUBJECT_WORKSPACE_ROOT"
ENV_ABILITY_INSTALL_ROOT = "GHRAH_SUBJECT_ABILITY_INSTALL_ROOT"
"""能力安装根的 env 键：默认指向发行版级 ``<distro>/ability``。

工具链在启动子进程时注入默认值（见 ``boot.build_subject_env``）；
``distro.toml`` 的 ``[runtime.env]`` 可显式覆盖（多发行版共享一份存储根）。
"""


def ghrah_root() -> Path:
    """安装域根（``~/.ghrah``）；可用 env ``GHRAH_HOME`` 重定向（测试用）。"""
    env = os.environ.get("GHRAH_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".ghrah"


@dataclass
class BootToml:
    """引导菜单（GPT 头）：default / fallback / last_good（"<distro>/<version>" 对）。"""

    default: str | None = None
    fallback: str | None = None
    last_good: str | None = None

    @classmethod
    def load(cls, root: Path | None = None) -> BootToml:
        """读 boot.toml；文件不存在时返回空对象（缺省读容忍）。"""
        path = (root or ghrah_root()) / "boot.toml"
        if not path.is_file():
            return cls()
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            raise LayoutError(f"boot.toml 解析失败: {path}: {e}") from e
        if any(
            data.get(key) is not None and not isinstance(data[key], str)
            for key in ("default", "fallback", "last_good")
        ):
            raise LayoutError(f"boot.toml 引导项必须是字符串: {path}")
        return cls(
            default=data.get("default"),
            fallback=data.get("fallback"),
            last_good=data.get("last_good"),
        )

    def save(self, root: Path | None = None) -> None:
        """保留人工注释与无关键；调用者负责跨实例写入的安装域锁。"""
        from ghrah_toolchain.toml_io import edit_toml

        base = root or ghrah_root()
        edit_toml(
            base / "boot.toml",
            {key: getattr(self, key) for key in ("default", "fallback", "last_good")},
        )


def _toml_str(value: str) -> str:
    """生成模板使用的带引号字符串，包括换行和控制字符转义。"""
    return json.dumps(value, ensure_ascii=True)


@dataclass(frozen=True)
class RequiredAbility:
    """发行版预装能力包清单项（``[distro.abilities].required`` 的一条）。"""

    name: str
    version: str


@dataclass
class DistroToml:
    """发行版声明（五维 + repo/ref/plugins/abilities/runtime/data）。

    agent 期望状态由 Subject 侧 durable Project API 承载；引导器不含任何
    agent 注入路径（无 ``[distro.boot.agents]``）。
    """

    name: str = ""
    scenario: str = ""
    repo_path: str = ""
    repo_url: str = ""
    ref_source: str = "latest"
    ref_gate: str = "basic"
    ref_fetch_on_update: bool = False
    enabled_plugins: list[str] = field(default_factory=list)
    required_abilities: list[RequiredAbility] = field(default_factory=list)
    subject_port: int = 4112
    webui_port: int = 5173
    data_root: str = ""
    snapshot_keep: int = 3
    environment: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, distro_dir: Path) -> DistroToml:
        """读 <distro>/distro.toml；不存在时返回空对象（缺省读容忍）。"""
        path = distro_dir / "distro.toml"
        if not path.is_file():
            return cls()
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            raise LayoutError(f"distro.toml 解析失败: {path}: {e}") from e
        distro = data.get("distro", {})
        for key in ("distro", "runtime", "data"):
            if not isinstance(data.get(key, {}), dict):
                raise LayoutError(f"{path}: {key} 必须是 table")
        for key in ("repo", "ref", "plugins", "abilities"):
            if not isinstance(distro.get(key, {}), dict):
                raise LayoutError(f"{path}: distro.{key} 必须是 table")
        repo = distro.get("repo", {})
        ref = distro.get("ref", {})
        plugins = distro.get("plugins", {})
        abilities = distro.get("abilities", {})
        runtime = data.get("runtime", {})
        environment = runtime.get("env", {})
        if not isinstance(environment, dict) or not all(
            isinstance(key, str)
            and key.startswith("GHRAH_SUBJECT_")
            and key.replace("_", "").isalnum()
            and isinstance(value, str)
            and "\x00" not in value
            for key, value in environment.items()
        ):
            raise LayoutError(f"{path}: runtime.env 必须是 GHRAH_SUBJECT_ 环境变量的字符串表")
        data_section = data.get("data", {})
        for section, key, default in (
            (runtime, "subject_port", 4112),
            (runtime, "webui_port", 5173),
            (data_section, "snapshot_keep", 3),
        ):
            if type(section.get(key, default)) is not int:
                raise LayoutError(f"{path}: {key} 必须是整数")
        if type(ref.get("fetch_on_update", False)) is not bool:
            raise LayoutError(f"{path}: fetch_on_update 必须是布尔值")
        for section, key, default in (
            (distro, "name", ""),
            (distro, "scenario", ""),
            (repo, "path", ""),
            (repo, "url", ""),
            (ref, "source", "latest"),
            (ref, "gate", "basic"),
            (data_section, "root", ""),
        ):
            if not isinstance(section.get(key, default), str):
                raise LayoutError(f"{path}: {key} 必须是字符串")
        enabled = plugins.get("enabled", [])
        if repo.get("path") and repo.get("url"):
            raise LayoutError(f"{path}: distro.repo.path 与 url 不能同时设置")
        if not isinstance(enabled, list) or not all(isinstance(item, str) for item in enabled):
            raise LayoutError(f"{path}: enabled 必须是字符串数组")
        required_raw = abilities.get("required", [])
        if not isinstance(required_raw, list):
            raise LayoutError(f"{path}: distro.abilities.required 必须是数组")
        required_abilities: list[RequiredAbility] = []
        for index, item in enumerate(required_raw):
            if not isinstance(item, dict):
                raise LayoutError(f"{path}: distro.abilities.required[{index}] 必须是 table")
            name = item.get("name", "")
            version = item.get("version", "")
            if not isinstance(name, str) or not name:
                raise LayoutError(
                    f"{path}: distro.abilities.required[{index}].name 必须是非空字符串"
                )
            if not isinstance(version, str) or not version:
                raise LayoutError(
                    f"{path}: distro.abilities.required[{index}].version 必须是非空字符串"
                )
            required_abilities.append(RequiredAbility(name=name, version=version))
        install_mode = distro.get("install_mode")
        if install_mode is not None:
            if str(install_mode) == _RETIRED_INSTALL_MODE:
                raise LayoutError(
                    f"install_mode = {_RETIRED_INSTALL_MODE!r} 已退役："
                    "worktree 安装形态不再支持；请删除该键（缺省即 packages 形态），"
                    "迁移步骤见 README「迁移」段"
                )
            raise LayoutError(
                f"install_mode 键已退役（收到 {install_mode!r}）；"
                "请删除该键（缺省即 packages 形态），迁移步骤见 README「迁移」段"
            )
        return cls(
            name=str(distro.get("name", "")),
            scenario=str(distro.get("scenario", "")),
            repo_path=str(repo.get("path", "")),
            repo_url=str(repo.get("url", "")),
            ref_source=str(ref.get("source", "latest")),
            ref_gate=str(ref.get("gate", "basic")),
            ref_fetch_on_update=bool(ref.get("fetch_on_update", False)),
            enabled_plugins=[str(p) for p in plugins.get("enabled", [])],
            required_abilities=required_abilities,
            subject_port=int(runtime.get("subject_port", 4112)),
            webui_port=int(runtime.get("webui_port", 5173)),
            data_root=str(data_section.get("root", "")),
            snapshot_keep=int(data_section.get("snapshot_keep", 3)),
            environment=dict(environment),
        )


@dataclass
class DistroLayout:
    """单个发行版的磁盘布局视图。"""

    root: Path  # ~/.ghrah/<distro>/

    @property
    def distro_toml(self) -> Path:
        return self.root / "distro.toml"

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def snapshots(self) -> Path:
        return self.root / "snapshots"

    @property
    def current(self) -> Path:
        return self.root / "current"

    @property
    def last_good(self) -> Path:
        return self.root / "last-good"

    @property
    def versions(self) -> Path:
        return self.root / "versions"

    @property
    def generations(self) -> Path:
        return self.root / "generations"

    @property
    def ability(self) -> Path:
        """该发行版的 Ability 安装存储根（``<distro>/ability``）。"""
        return self.root / "ability"

    def list_versions(self) -> list[str]:
        """列出已安装版本目录名（排序；目录不存在返回空）。"""
        if not self.versions.is_dir():
            return []
        return sorted(p.name for p in self.versions.iterdir() if p.is_dir())

    def list_generations(self) -> list[str]:
        """列出已物化组合代目录名（排序；目录不存在返回空）。"""
        if not self.generations.is_dir():
            return []
        return sorted(p.name for p in self.generations.iterdir() if p.is_dir())


def list_distros(root: Path | None = None) -> list[str]:
    """枚举安装域中的发行版目录（GPT 分区表读取）。

    跳过非目录项、``boot.toml`` 与顶层保留名 ``ability``；根不存在返回空列表（空世界）。
    """
    base = root or ghrah_root()
    if not base.is_dir():
        return []
    return sorted(
        p.name
        for p in base.iterdir()
        if p.is_dir() and not p.name.startswith(".") and p.name != ABILITY_RESERVED_NAME
    )


def resolve_distro_root(distro: str, root: Path | None = None) -> Path:
    """发行版根目录路径。"""
    if not distro or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", distro) is None:
        raise LayoutError(f"非法发行版名: {distro!r}")
    if distro == ABILITY_RESERVED_NAME:
        raise LayoutError(
            f"{ABILITY_RESERVED_NAME!r} 是保留名（Ability 安装存储根），不能作为发行版名"
        )
    base = root or ghrah_root()
    target = base / distro
    if not target.resolve().is_relative_to(base.resolve()):
        raise LayoutError(f"实例目录超出了安装目录的范围: {target}")
    return target


# ── 数据面路径（自 boot.py 迁入） ────────────────────────────


def resolve_data_root(layout: DistroLayout, distro_toml: DistroToml) -> Path:
    """数据盘根：``[data] root`` 覆盖（可含 ``~``），默认 ``<distro>/data``。"""
    if distro_toml.data_root:
        return Path(os.path.expanduser(distro_toml.data_root))
    return layout.data


def build_data_plane_env(data_root: Path) -> dict[str, str]:
    """数据面五项 env：全部指向数据盘，不落任何版本的默认位。"""
    return {
        ENV_DB_PATH: str(data_root / "subject.db"),
        ENV_TASKSTORE_DB: str(data_root / "taskstore.sqlite3"),
        ENV_MANIFEST_ROOT: str(data_root / "manifests"),
        ENV_PROJECT_ROOT_TEMPLATE: str(data_root / "projects" / "{project_id}"),
        ENV_WORKSPACE_ROOT: str(data_root / "workspace"),
    }


def build_host_env(data_root: Path, distro_root: Path, generation_id: str) -> dict[str, str]:
    """宿主受信环境：数据面路径与 catalog 允许展开的三项变量同源。"""
    return {
        **build_data_plane_env(data_root),
        "GHRAH_DATA_ROOT": str(data_root),
        "GHRAH_DISTRO_ROOT": str(distro_root),
        "GHRAH_GENERATION_ID": generation_id,
    }


def ensure_data_dirs(data_root: Path) -> None:
    """物化数据盘目录结构（库文件由 OS 自建；目录由引导器保证）。"""
    for sub in ("manifests", "projects", "workspace"):
        (data_root / sub).mkdir(parents=True, exist_ok=True)


def ensure_ability_dir(layout: DistroLayout) -> Path:
    """物化发行版级能力安装根（``<distro>/ability``），幂等。

    首装与每次启动都调用：新发行版的实例没有该目录时先建出来。安装器自己会
    建版本目录，但"根不存在"会让运维与观察端难以判断是"没装"还是"没配根"。

    Args:
        layout: 目标发行版的磁盘布局。

    Returns:
        能力安装根路径（已存在）。
    """
    layout.ability.mkdir(parents=True, exist_ok=True)
    return layout.ability


def build_ability_env(layout: DistroLayout) -> dict[str, str]:
    """能力安装根的默认 env：指向发行版级唯一存储根。

    Args:
        layout: 目标发行版的磁盘布局。

    Returns:
        单键 env：``GHRAH_SUBJECT_ABILITY_INSTALL_ROOT`` → ``<distro>/ability``。
    """
    return {ENV_ABILITY_INSTALL_ROOT: str(layout.ability)}


def snapshots_dir(layout: DistroLayout, distro_toml: DistroToml) -> Path:
    """快照目录：与数据盘根同级（默认 ``<distro>/snapshots``，外置时同级跟随）。"""
    data = resolve_data_root(layout, distro_toml)
    base = data.parent / "snapshots"
    if data.parent.resolve() != layout.root.resolve():
        from ghrah_toolchain.materialize import read_generation

        info = read_generation(layout.current)
        if info and info.runtime_plan_sha256:
            identity = hashlib.sha256(os.fsencode(layout.root.resolve())).hexdigest()[:12]
            return base / f"{layout.root.name}-{identity}"
    return base


def render_distro_toml(
    name: str,
    repo_path: str,
    source: str,
    gate: str,
    subject_port: int,
    webui_port: int,
    data_root: str,
    snapshot_keep: int,
    repo_url: str = "",
    fetch_on_update: bool = False,
) -> str:
    """首次 install 的 distro.toml 模板（手写序列化；``DistroToml.load`` 可读回）。"""
    lines = [
        "# ghrah-toolchain 发行版声明（首次 install 生成）",
        "",
        "[distro]",
        f"name = {_toml_str(name)}",
        'scenario = ""',
        "",
        "[distro.repo]",
        f"url = {_toml_str(repo_url)}" if repo_url else f"path = {_toml_str(repo_path)}",
        "",
        "[distro.ref]",
        f"source = {_toml_str(source)}",
        f"gate = {_toml_str(gate)}",
        f"fetch_on_update = {str(fetch_on_update).lower()}",
        "",
        "[distro.plugins]",
        "enabled = []",
        "",
        "[distro.abilities]",
        "required = [",
        '  { name = "ghrah.project_agent_manage", version = "0.1.0" },',
        "]",
        "",
        "[runtime]",
        f"subject_port = {subject_port}",
        f"webui_port = {webui_port}",
        "",
        "[data]",
    ]
    if data_root:
        lines.append(f"root = {_toml_str(data_root)}")
    lines.append(f"snapshot_keep = {snapshot_keep}")
    return "\n".join(lines) + "\n"
