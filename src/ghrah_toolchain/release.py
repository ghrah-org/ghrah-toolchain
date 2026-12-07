# SPDX-License-Identifier: Apache-2.0
"""从工作区清单解析整发行版，校验构建产物的交付记录。"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from ghrah_toolchain.errors import ToolchainError
from ghrah_toolchain.manifest import ManifestError, WorkspaceManifest, _load, load_manifest

RELEASE_FILE = "release.json"
RELEASE_ARTIFACT_SCHEMA = 2
WEB_DIRECTORY = "observer-web"
_MODULE = re.compile(r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*")
_ENTRY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_IMPORT = "import importlib, sys\nfor name in sys.argv[1:]:\n    importlib.import_module(name)"


class ReleaseError(ToolchainError):
    """发行产物的清单、身份或内容校验失败。"""


@dataclass(frozen=True)
class ReleaseComponent:
    """用于构建的组件及其原生包身份。"""

    id: str
    path: str
    member: str
    version: str
    backend: str
    delivery: str | None
    imports: tuple[str, ...]
    assets: tuple[str, ...]
    extras: tuple[str, ...]


@dataclass(frozen=True)
class ReleasePlan:
    """所选发行版的构建拓扑和交付范围。"""

    name: str
    digest: str
    components: tuple[ReleaseComponent, ...]
    host: str

    @property
    def wheels(self) -> tuple[ReleaseComponent, ...]:
        return tuple(component for component in self.components if component.delivery == "wheel")

    def record(self) -> dict:
        """生成构建、安装、开发和启动共享的交付描述。"""
        return {
            "schema": 1,
            "distro": self.name,
            "source_digest": self.digest,
            "components": [component.id for component in self.components if component.delivery],
            "wheels": [canonicalize_name(component.member) for component in self.wheels],
            "tarballs": [
                component.member for component in self.components if component.delivery == "tarball"
            ],
            "web": next(
                component.member for component in self.components if component.delivery == "web"
            ),
            "imports": [module for component in self.wheels for module in component.imports],
            "host": self.host,
        }


def resolve_release(root: Path, distro: str | None = None) -> ReleasePlan | None:
    """只对显式启用交付契约的源码使用清单驱动构建。"""
    path = root / "ghrah.toml"
    if not (path.exists() or path.is_symlink()):
        return None
    try:
        data = _load(path)
    except ManifestError:
        # 历史路径会用现有的 catalog 诊断报告无法解析的源码。
        return None
    distros = data.get("distro")
    if not isinstance(distros, dict):
        return None
    workspace = data.get("workspace")
    selected = (
        distro
        if distro is not None
        else (workspace.get("default_distro") if isinstance(workspace, dict) else None)
    )
    if not isinstance(selected, str):
        return None
    declaration = distros.get(selected)
    if not isinstance(declaration, dict) or "release" not in declaration:
        return None
    return plan_release(load_manifest(path), selected)


def plan_release(workspace: WorkspaceManifest, name: str) -> ReleasePlan:
    """检查选中成员、构建依赖、原生运行依赖和可启动入口。"""
    distro = workspace.data["distro"][name]
    label = f"{workspace.path}:distro.{name}"
    if "system" in distro or "identity" in distro:
        raise ManifestError(f"{label}.release: 交付契约 1 使用单进程宿主入口")
    sources = workspace.data["components"]
    selected = set(distro["components"])
    visited: set[str] = set()
    components: list[ReleaseComponent] = []

    def visit(ident: str) -> None:
        if ident in visited:
            return
        visited.add(ident)
        component = workspace.components[ident]
        build = component.get("build", {})
        path = sources[ident]["path"]
        field = f"{workspace.path.parent / path / 'component.toml'}:build"
        backend = build.get("backend")
        delivery = build.get("delivery") if ident in selected else None
        if ident in selected and delivery is None:
            raise ManifestError(f"{field}.delivery: 选中组件缺少交付形式")
        permitted = {"uv": {"wheel"}, "pnpm": {"tarball", "web"}}
        if backend not in permitted or (
            delivery is not None and delivery not in permitted[backend]
        ):
            raise ManifestError(f"{field}: 构建后端与交付形式不匹配")
        imports = tuple(build.get("imports", ()))
        assets = tuple(build.get("assets", ()))
        extras = tuple(build.get("extras", ()))
        if delivery == "wheel" and not imports:
            raise ManifestError(f"{field}.imports: wheel 必须声明至少一个导入探针")
        if extras and backend != "uv":
            raise ManifestError(f"{field}.extras: 只适用于 Python 组件")
        if delivery == "web":
            if not {"dist", "package.json"}.issubset(assets):
                raise ManifestError(f"{field}.assets: Web 资产须包含 dist 和 package.json")
            for asset in assets:
                _relative(asset, field)
        for dep in build.get("depends_on", ()):
            visit(dep)
        components.append(
            ReleaseComponent(
                id=ident,
                path=path,
                member=build["member"],
                version=component["version"],
                backend=backend,
                delivery=delivery,
                imports=imports,
                assets=assets,
                extras=extras,
            )
        )

    for ident in distro["components"]:
        visit(ident)
    wheel_members = [canonicalize_name(c.member) for c in components if c.delivery == "wheel"]
    web_components = [c for c in components if c.delivery == "web"]
    if not wheel_members or len(web_components) != 1:
        raise ManifestError(f"{label}.components: 至少选一个 wheel，并选定一个 Web 页面组件")
    for backend in ("uv", "pnpm"):
        members = {
            (canonicalize_name(build["member"]) if backend == "uv" else build["member"]): ident
            for ident, component in workspace.components.items()
            if (build := component.get("build", {})).get("backend") == backend
        }
        deliveries = [c for c in components if c.backend == backend and c.delivery]
        if len({members_key(c) for c in deliveries}) != len(deliveries):
            raise ManifestError(f"{label}.components: {backend} 原生包身份重复")
        for component in deliveries:
            _check_runtime_dependencies(workspace, component, members, selected, label)

    roots = distro["roots"]
    if len(roots) != 1:
        raise ManifestError(f"{label}.roots: 必须声明一个进程宿主入口")
    instance, entry = roots[0].split("/", 1)
    host_id = distro["instances"][instance]["component"]
    spec = workspace.components[host_id]["entries"][entry]
    command = spec.get("argv", [])
    if (
        spec["kind"] != "process"
        or distro["instances"][instance]["host"] != "process"
        or len(command) != 1
        or not _ENTRY.fullmatch(command[0])
        or canonicalize_name(workspace.components[host_id]["build"]["member"]) not in wheel_members
    ):
        raise ManifestError(f"{label}.roots: 宿主须指向 wheel 提供的独立命令名")
    project = _load(workspace.path.parent / sources[host_id]["path"] / "pyproject.toml")
    if command[0] not in project.get("project", {}).get("scripts", {}):
        raise ManifestError(f"{label}.roots: {command[0]} 未在宿主的 project.scripts 声明")
    return ReleasePlan(name, workspace.digest, tuple(components), command[0])


def members_key(component: ReleaseComponent) -> str:
    return canonicalize_name(component.member) if component.backend == "uv" else component.member


def _check_runtime_dependencies(
    workspace: WorkspaceManifest,
    component: ReleaseComponent,
    members: dict[str, str],
    selected: set[str],
    label: str,
) -> None:
    root = workspace.path.parent
    path = root / component.path
    if component.backend == "uv":
        native = _load(path / "pyproject.toml")["project"]
        optional = native.get("optional-dependencies", {})
        unknown = set(component.extras) - optional.keys()
        if unknown:
            raise ManifestError(f"{path / 'component.toml'}:build.extras: 未声明 {sorted(unknown)}")
        workspace_sources = {
            canonicalize_name(name)
            for name, source in _load(root / "pyproject.toml")
            .get("tool", {})
            .get("uv", {})
            .get("sources", {})
            .items()
            if isinstance(source, dict) and source.get("workspace")
        }
        requirements = list(native.get("dependencies", []))
        for extra in component.extras:
            requirements.extend(optional[extra])
        dependencies = [canonicalize_name(Requirement(value).name) for value in requirements]
    else:
        native = _load(path / "package.json", json_document=True)
        entries = {**native.get("dependencies", {}), **native.get("optionalDependencies", {})}
        workspace_sources = {
            key for key, value in entries.items() if value.startswith("workspace:")
        }
        dependencies = list(entries)
    declared = workspace.components[component.id]["build"].get("depends_on", [])
    for dependency in dependencies:
        if dependency not in members and dependency not in workspace_sources:
            continue
        target = members.get(dependency)
        expected = "wheel" if component.backend == "uv" else "tarball"
        if (
            target not in selected
            or workspace.components[target]["build"].get("delivery") != expected
        ):
            raise ManifestError(
                f"{label}.components: {component.member} 的运行依赖 {dependency} 未交付"
            )
        if target not in declared:
            raise ManifestError(
                f"{path / 'component.toml'}:build.depends_on: 缺少原生运行依赖 {target}"
            )


def _relative(value: str, label: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if not path.parts or path.is_absolute() or ".." in path.parts or "\\" in value or ":" in value:
        raise ManifestError(f"{label}: 需要相对路径，收到 {value!r}")
    return path


def sha256_file(path: Path) -> str:
    """计算普通文件摘要。"""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def render_release(record: dict) -> str:
    """序列化供构建和开发代共用的交付记录。"""
    return json.dumps(record, ensure_ascii=False, indent=2) + "\n"


def read_release(root: Path, expected: str) -> dict:
    """读取并校验交付记录，拒绝缺失或被改写的声明。"""
    path = root / RELEASE_FILE
    try:
        content = path.read_bytes()
        if path.is_symlink() or hashlib.sha256(content).hexdigest() != expected:
            raise ReleaseError(f"{path}: 发行记录摘要不符")
        data = json.loads(content)
    except (OSError, ValueError) as exc:
        raise ReleaseError(f"{path}: 无法读取发行记录（{exc}）") from exc
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise ReleaseError(f"{path}: 不支持的发行记录版本")
    for key in ("components", "wheels", "tarballs", "imports"):
        items = data.get(key)
        if not isinstance(items, list) or not all(isinstance(item, str) and item for item in items):
            raise ReleaseError(f"{path}: 缺少有效的 {key}")
    for key in ("distro", "web", "source_digest"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise ReleaseError(f"{path}: 缺少有效的 {key}")
    host = data.get("host")
    if not isinstance(host, str) or not _ENTRY.fullmatch(host):
        raise ReleaseError(f"{path}: 宿主入口非法")
    if not data["imports"] or not all(_MODULE.fullmatch(module) for module in data["imports"]):
        raise ReleaseError(f"{path}: 导入探针非法")
    return data


def release_sha256(root: Path, manifest: dict) -> str:
    """区分旧产物与必须声明验收信息的新产物。"""
    if manifest.get("schema_version", 1) == 1:
        if "release" in manifest or (root / RELEASE_FILE).exists():
            raise ReleaseError(f"{root}: 旧版产物清单含有新版发行记录")
        return ""
    field = manifest.get("release")
    if (
        manifest.get("schema_version") != RELEASE_ARTIFACT_SCHEMA
        or not isinstance(field, dict)
        or field.get("file") != RELEASE_FILE
        or not isinstance(field.get("sha256"), str)
        or not _SHA256.fullmatch(field["sha256"])
    ):
        raise ReleaseError(f"{root}: manifest.json 缺少有效的 release 摘要")
    return field["sha256"]


def probe_command(python: Path, record: dict) -> list[str]:
    """从模块名生成隔离的导入探针命令。"""
    return [str(python), "-I", "-c", _IMPORT, *record["imports"]]


def _artifact(root: Path, relative: str, digest: str, directory: str) -> Path:
    rel = _relative(relative, str(root / "manifest.json"))
    path = root / rel
    if (
        rel.parts[0] != directory
        or not path.is_file()
        or path.resolve() != root.resolve() / rel
        or sha256_file(path) != digest
    ):
        raise ReleaseError(f"{root}: 缺少交付文件、路径越界或摘要不符: {relative}")
    return path


def asset_digests(root: Path) -> dict[str, str]:
    """记录静态页面和随附文件的摘要，拒绝制品中的符号链接。"""
    directory = root / WEB_DIRECTORY
    entries = sorted(directory.rglob("*"))
    if directory.is_symlink() or any(entry.is_symlink() for entry in entries):
        raise ReleaseError(f"{directory}: Web 资产不能包含符号链接")
    return {
        path.relative_to(root).as_posix(): sha256_file(path) for path in entries if path.is_file()
    }


def verify_release(root: Path, manifest: dict) -> tuple[dict, list[Path], Path]:
    """验收发行记录和实际文件，返回唯一允许安装的 wheel 及依赖清单。"""
    record = read_release(root, release_sha256(root, manifest))
    try:
        python, web = manifest["python"], manifest["web"]
        wheels, tarballs = python["wheels"], web["tarballs"]
        for entries, declared, directory, suffix in (
            (wheels, record["wheels"], "wheels", "*.whl"),
            (tarballs, record["tarballs"], "tarballs", "*.tgz"),
        ):
            if sorted(entry["name"] for entry in entries) != sorted(set(declared)):
                raise ReleaseError(f"{root}: {directory} 成员与发行记录不符")
            paths = {
                _artifact(root, entry["file"], entry["sha256"], directory) for entry in entries
            }
            if len(paths) != len(entries) or paths != set((root / directory).glob(suffix)):
                raise ReleaseError(f"{root}: {directory} 文件与发行记录不符")
        pins = _artifact(root, python["pins_file"], python["pins_sha256"], "wheels")
        if asset_digests(root) != web["observer_web"]["sha256"]:
            raise ReleaseError(f"{root}: Web 资产摘要与发行产物清单不符")
        web_package = _load(root / WEB_DIRECTORY / "package.json", json_document=True)
        if web_package.get("name") != record["web"] or not (root / WEB_DIRECTORY / "dist").is_dir():
            raise ReleaseError(f"{root}: Web 页面组件身份或 dist 不符")
    except (KeyError, TypeError, OSError) as exc:
        raise ReleaseError(f"{root}: 发行产物清单不完整（{exc}）") from exc
    return record, [root / entry["file"] for entry in wheels], pins
