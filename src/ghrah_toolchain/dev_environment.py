# SPDX-License-Identifier: Apache-2.0
"""本机开发环境的只读定位、身份和目录边界。"""

import ntpath
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from platformdirs import PlatformDirs

from ghrah_toolchain.errors import LayoutError
from ghrah_toolchain.layout import DistroLayout, resolve_distro_root
from ghrah_toolchain.toml_io import read_toml


class NotInitializedError(LayoutError):
    """所选目录尚无开发环境，区别于已有但损坏的配置。"""


def _name(value: str) -> str:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", value)
        or ntpath.isreserved(value)
    ):
        raise LayoutError(f"无效的开发环境名称 name: {value!r}")
    return value


def _absolute(value: str | Path, field: str) -> Path:
    if not isinstance(value, (str, Path)) or "\0" in str(value):
        raise LayoutError(f"{field} 必须是路径")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise LayoutError(f"{field} 须为不含 .. 的绝对路径: {value!r}")
    return path


@dataclass(frozen=True, slots=True)
class DevLocation:
    root: Path
    cache_base: Path
    name: str | None  # 按绝对路径打开时，名称只从身份文件取得。


def locate(
    *,
    name: str | None = None,
    directory: str | Path | None = None,
    bases: PlatformDirs | None = None,
) -> DevLocation:
    """按名称或绝对路径定位。只询问宿主目录，不搜索工作树或创建目录。"""
    if name is not None and directory is not None:
        raise LayoutError("开发环境名称和目录不能同时指定")
    if bases is None:
        bases = PlatformDirs(
            "ghrah", appauthor=False, roaming=False, opinion=True, ensure_exists=False
        )
    cache = _absolute(bases.user_cache_path, "缓存基址")
    if directory is not None:
        return DevLocation(_absolute(directory, "开发环境目录"), cache, None)
    name = _name("default" if name is None else name)
    data = _absolute(bases.user_data_path, "数据基址")
    return DevLocation(data / "dev" / name, cache, name)


def _ordinary(path: Path, *, file: bool = False) -> None:
    """只检查已有目录项，包含悬空链接。未安装的实例和未预热的缓存可以缺席。"""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    except OSError as exc:
        raise LayoutError(f"无法检查开发环境路径: {path}") from exc
    if stat.S_ISLNK(mode) or path.is_junction():
        raise LayoutError(f"开发环境路径不能通过链接重定向: {path}")
    if not (stat.S_ISREG(mode) if file else stat.S_ISDIR(mode)):
        raise LayoutError(f"开发环境路径类型不符: {path}")


def _check_root(root: Path) -> None:
    if not root.is_absolute() or root == root.parent or ".." in root.parts:
        raise LayoutError(f"开发环境根目录无效: {root}")
    for path in (*reversed(root.parents), root):
        _ordinary(path)


def _daily_roots() -> set[Path]:
    home = Path.home()
    data = os.environ.get("LOCALAPPDATA" if os.name == "nt" else "XDG_DATA_HOME")
    bases = {home / ".local/share"}
    if data and Path(data).is_absolute():
        bases.add(Path(data))
    roots = {home / ".ghrah", home / ".local/share/mei"}
    roots.update(base / "ghrah-observer-desktop/state" for base in bases)
    for key in ("GHRAH_HOME", "MEI_HOME", "MEI_ROOT"):
        if value := os.environ.get(key):
            roots.add(Path(value).expanduser())
    return {path.resolve() for path in roots}


def _disjoint(left: Path, right: Path) -> None:
    if left.is_relative_to(right) or right.is_relative_to(left):
        raise LayoutError(f"开发环境目录重叠: {left} 与 {right}")


@dataclass(frozen=True, slots=True)
class DevEnvironment:
    root: Path
    cache_base: Path
    id: UUID
    name: str
    target: str
    builder: Path | None

    @property
    def cache_root(self) -> Path:
        return self.cache_base / "dev-cache" / self.id.hex

    @property
    def ghrah_home(self) -> Path:
        return self.root / "instances"

    @property
    def trial(self) -> DistroLayout:
        return DistroLayout(resolve_distro_root("trial", root=self.ghrah_home))

    @property
    def agentconf_db(self) -> Path:
        return self.trial.data / "agentconf/config.db"

    @property
    def workspaces(self) -> Path:
        # 快照恢复会重建目录，工作区内容不应随项目元数据回滚或丢失目录身份。
        return self.trial.root / "workspaces"

    @property
    def mei_home(self) -> Path:
        return self.root / "mei"

    @property
    def mei_root(self) -> Path:
        return self.root / "roots/trial"

    @property
    def project_source(self) -> Path:
        return self.root / "sources/project"

    @property
    def baseline_source(self) -> Path:
        return self.root / "sources/baseline"

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def wheels(self) -> Path:
        return self.root / "wheels"

    @property
    def tools(self) -> Path:
        return self.root / "tools"

    @property
    def reports(self) -> Path:
        return self.root / "reports"

    def revalidate(self) -> None:
        location = DevLocation(self.root, self.cache_base, self.name)
        if open_environment(location) != self:
            raise LayoutError("开发环境已变化，请重新打开")

    def exclude(self, external: Path) -> None:
        for path in (self.root, self.cache_root):
            _disjoint(path, external)

    def _check_layout(self) -> None:
        """在操作前重验受管路径，未创建的目录留给对应的管理工具。"""
        _check_root(self.cache_root)
        _disjoint(self.root, self.cache_root)
        for path in _daily_roots():
            self.exclude(path)
        for path in (
            self.root / "sources",
            self.project_source,
            self.baseline_source,
            self.mei_home,
            self.root / "roots",
            self.mei_root,
            self.ghrah_home,
            self.ghrah_home / "trial",
            self.home,
            self.wheels,
            self.tools,
            self.reports,
            self.cache_root / "uv",
            self.cache_root / "pnpm",
            self.cache_root / "tmp",
        ):
            _ordinary(path)
        trial = self.trial
        for path in (trial.data, trial.generations, trial.snapshots, trial.root / "logs"):
            _ordinary(path)
        _ordinary(trial.distro_toml, file=True)
        _ordinary(self.mei_home / "sources.json", file=True)


def open_environment(location: DevLocation) -> DevEnvironment:
    """只读选定环境，不要求已安装实例、软件源、构建机或兼容的执行目标。"""
    root = location.root
    _check_root(root)
    path = root / "environment.toml"
    _ordinary(path, file=True)
    if not path.exists():
        if root.is_dir() and any(root.iterdir()):
            raise LayoutError(f"非空目录缺少环境标识，不能接管: {root}")
        raise NotInitializedError(f"开发环境尚未初始化: {root}，请确认环境名称或指定原目录")
    config = read_toml(path)
    required = {"schema", "id", "name", "target"}
    if missing := required - config.keys():
        raise LayoutError(f"{path} 缺少字段: {sorted(missing)}")
    if unknown := config.keys() - required - {"builder"}:
        raise LayoutError(f"{path} 有未知字段: {sorted(unknown)}")
    if type(config["schema"]) is not int or config["schema"] != 1:
        raise LayoutError(f"{path} 无法识别的 schema")
    name = _name(config["name"])
    if location.name is not None and name != location.name:
        raise LayoutError(f"{path} 的 name 与选择的环境名称不符")
    identity = config["id"]
    if not isinstance(identity, str) or not re.fullmatch("[0-9a-f]{32}", identity):
        raise LayoutError(f"{path} 的 id 须为 32 位小写十六进制 UUID")
    target = config["target"]
    if not isinstance(target, str) or not re.fullmatch(r"[a-z0-9_]+(-[a-z0-9_]+){1,2}", target):
        raise LayoutError(f"{path} 的 target 格式错误")
    env = DevEnvironment(
        root,
        location.cache_base,
        UUID(hex=identity),
        name,
        target,
        _absolute(config["builder"], "builder") if "builder" in config else None,
    )
    env._check_layout()
    return env
