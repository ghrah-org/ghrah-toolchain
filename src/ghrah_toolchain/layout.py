# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# SPDX-License-Identifier: Apache-2.0

"""具名实例的运行配置、引导菜单、安装代和数据目录。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from ghrah_toolchain.errors import LayoutError

# 旧安装域可能已有此目录，不能当作具名实例管理。
ABILITY_RESERVED_NAME = "ability"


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


@dataclass
class DistroToml:
    """只解释正式发行版使用的字段，旧配置里的未知字段由原文件保留。"""

    name: str = ""
    repo_path: str = ""
    repo_url: str = ""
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
        repo = distro.get("repo", {})
        if not isinstance(repo, dict):
            raise LayoutError(f"{path}: distro.repo 必须是 table")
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

        if "install_mode" in distro:
            raise LayoutError(f"{path}: install_mode 已退役，请核对工具链版本")
        data_section = data.get("data", {})
        keep = data_section.get("snapshot_keep", 3)
        if type(keep) is not int or not 0 <= keep <= 10000:
            raise LayoutError(f"{path}: snapshot_keep 必须是 0–10000 之间的整数")
        for section, key in (
            (distro, "name"),
            (repo, "path"),
            (repo, "url"),
            (data_section, "root"),
        ):
            if not isinstance(section.get(key, ""), str):
                raise LayoutError(f"{path}: {key} 必须是字符串")
        if repo.get("path") and repo.get("url"):
            raise LayoutError(f"{path}: distro.repo.path 与 url 不能同时设置")
        return cls(
            name=distro.get("name", ""),
            repo_path=repo.get("path", ""),
            repo_url=repo.get("url", ""),
            data_root=data_section.get("root", ""),
            snapshot_keep=keep,
            environment=environment,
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
    def generations(self) -> Path:
        return self.root / "generations"

    def contains_generation(self, tree: Path) -> bool:
        """只接受本实例 generations 目录的直接子目录。"""
        return tree.parent == self.generations.resolve() and tree.is_dir()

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


def snapshots_dir(layout: DistroLayout, distro_toml: DistroToml) -> Path:
    """快照目录：与数据盘根同级（默认 ``<distro>/snapshots``，外置时同级跟随）。"""
    data = resolve_data_root(layout, distro_toml)
    base = data.parent / "snapshots"
    if data.parent.resolve() != layout.root.resolve():
        from ghrah_toolchain.materialize import read_generation

        info = read_generation(layout.current)
        if info:
            identity = hashlib.sha256(os.fsencode(layout.root.resolve())).hexdigest()[:12]
            return base / f"{layout.root.name}-{identity}"
    return base


def render_distro_toml(name: str) -> str:
    """只生成新安装需要的可编辑配置，Observer 地址由运行计划决定。"""
    return f"[distro]\nname = {_toml_str(name)}\n\n[data]\nsnapshot_keep = 3\n"
