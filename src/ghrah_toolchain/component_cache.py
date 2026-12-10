# SPDX-License-Identifier: Apache-2.0
"""核定组件构建输入，并复用完整的本地组件交付目录。"""

import hashlib
import json
import os
import platform
import shutil
import stat
import sys
import sysconfig
import tempfile
from pathlib import Path

from ghrah_toolchain.build import _sha256_file
from ghrah_toolchain.component import Component, load_component, relative_path
from ghrah_toolchain.component_build import SOURCE_EPOCH, verify_component_artifacts
from ghrah_toolchain.errors import BuildError, RuntimeRefError
from ghrah_toolchain.manifest import ManifestError
from ghrah_toolchain.native_artifact import host_target
from ghrah_toolchain.runtime_ref import acquire_distro_lock

_FINGERPRINT_VERSION = 2


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _tree_files(path: Path) -> list[Path]:
    if path.is_symlink() or not path.is_dir():
        return [path]
    result = [path]
    for base, directories, files in path.walk():
        result.extend(base / name for name in (*directories, *files))
    return result


def _file_identity(path: Path, root: Path) -> tuple:
    mode = stat.S_IMODE(path.lstat().st_mode)
    name = path.relative_to(root).as_posix()
    if path.is_symlink():
        return name, "link", os.readlink(path)
    if path.is_dir():
        return name, "dir", mode
    if path.is_file():
        return name, "file", mode, _sha256_file(path)
    raise BuildError(f"不支持的构建输入文件类型: {name}")


def _selected_source(component: Component) -> set[Path]:
    root = component.root
    build = component.data["build"]
    files = {component.path}
    if constraints := build.get("uv_constraints"):
        files.add(root / constraints)
    for pattern in build["source_inputs"]:
        relative_path(pattern, f"{component.path}:build.source_inputs")
        matches = list(root.glob(pattern))
        if not matches:
            raise BuildError(f"{component.path}:build.source_inputs: 没有匹配的输入 {pattern!r}")
        for match in matches:
            files.update(_tree_files(match))
    files.discard(root)
    for path in tuple(files):
        for parent in path.parents:
            if parent == root:
                break
            if parent.is_symlink():
                raise BuildError(
                    f"{component.path}: 源码选区经过链接目录 {parent.relative_to(root)}"
                )
            files.add(parent)
    for path in files:
        if path.is_symlink():
            target = path.resolve()
            if Path(os.readlink(path)).is_absolute() or target not in files:
                raise BuildError(
                    f"{component.path}: 源码链接目标须在选区内 {path.relative_to(root)}"
                )
    return files


def scope_snapshot(component: Component, root: Path) -> tuple[Component, str]:
    """复制输入选区，按实际执行快照计算源码指纹。"""
    files = sorted(_selected_source(component))
    root.mkdir()
    for path in files:
        dest = root / path.relative_to(component.root)
        if path.is_dir() and not path.is_symlink():
            dest.mkdir()
        else:
            shutil.copy2(path, dest, follow_symlinks=False)
    for path in reversed(files):
        dest = root / path.relative_to(component.root)
        if dest.is_dir() and not dest.is_symlink():
            shutil.copymode(path, dest)
        if not dest.is_symlink():
            os.utime(dest, (SOURCE_EPOCH, SOURCE_EPOCH))
    os.utime(root, (SOURCE_EPOCH, SOURCE_EPOCH))
    manifest = root / component.path.relative_to(component.root)
    result = load_component(manifest, root=root)
    identities = [_file_identity(root / path.relative_to(component.root), root) for path in files]
    return result, _digest(identities)


def artifact_digest(directory: Path, record: dict) -> str:
    """识别使用者实际可见的制品，同步覆盖路径、原生属性和目录内容。"""
    results = {}
    for name, artifact in sorted(record["artifacts"].items()):
        root = directory / artifact["path"]
        directories = [
            (path.relative_to(directory).as_posix(), stat.S_IMODE(path.stat().st_mode))
            for path in sorted(_tree_files(root))
            if path.is_dir() and not path.is_symlink()
        ]
        results[name] = {
            **{
                key: artifact[key]
                for key in ("kind", "path", "format", "target", "abi", "version", "files")
                if key in artifact
            },
            "directories": directories,
        }
    return _digest({"target": record["target"], "artifacts": results})


def build_environment(component: Component) -> dict[str, str]:
    """向声明选区的组件转发已知工具设置和显式环境输入。"""
    names = set(component.data["build"].get("env_inputs", []))
    names.update(
        {
            "PATH",
            "HOME",
            "USERPROFILE",
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "PATHEXT",
            "XDG_CACHE_HOME",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_RUNTIME_DIR",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "no_proxy",
            "CC",
            "CXX",
            "AR",
            "CFLAGS",
            "CXXFLAGS",
            "CPPFLAGS",
            "LDFLAGS",
            "PKG_CONFIG_PATH",
            "LD_LIBRARY_PATH",
            "MACOSX_DEPLOYMENT_TARGET",
        }
    )
    prefixes = ("UV_", "PNPM_", "NPM_CONFIG_", "npm_config_", "NODE_", "PIP_", "CARGO_", "RUST")
    return {
        **{k: v for k, v in os.environ.items() if k in names or k.startswith(prefixes)},
        "SOURCE_DATE_EPOCH": str(SOURCE_EPOCH),
        "TZ": "UTC",
        "PYTHONHASHSEED": "0",
    }


def build_fingerprint(
    component: Component,
    source_digest: str,
    records: dict,
    dependencies: dict,
    environment: dict,
    binaries: dict[Path, str],
) -> str:
    """生成版本化缓存键，仅记录环境摘要。"""
    tools = {}
    for record in records.values():
        for name in record["tools"]:
            path = Path(shutil.which(name) or name).resolve(strict=True)
            if path not in binaries:
                binaries[path] = _sha256_file(path)
            tools[name] = binaries[path]
    return _digest(
        {
            "schema": _FINGERPRINT_VERSION,
            "id": component.data["id"],
            "target": host_target(),
            "platform": [platform.libc_ver(), sysconfig.get_platform()],
            "python": [
                platform.python_version(),
                sys.implementation.name,
                sysconfig.get_config_var("SOABI"),
            ],
            "source": source_digest,
            "tools": tools,
            "tasks": records,
            "environment": _digest(environment),
            "dependencies": dependencies,
        }
    )


class ComponentCache:
    """本地构建缓存。锁只保护完整条目的替换与发布。"""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def _read(self, key: str, component: str) -> tuple[dict | None, str]:
        entry = self.root / key
        if not entry.exists():
            return None, "missing-cache-entry"
        try:
            directory = entry / "delivery"
            if entry.is_symlink() or directory.is_symlink() or (entry / "cache.json").is_symlink():
                raise BuildError("缓存条目路径无效")
            receipt = json.loads((entry / "cache.json").read_text(encoding="utf-8"))
            record = verify_component_artifacts(directory)
            if (
                receipt.get("fingerprint") != key
                or receipt.get("manifest_sha256") != _sha256_file(directory / "manifest.json")
                or receipt.get("artifacts_sha256") != artifact_digest(directory, record)
                or record.get("id") != component
                or record.get("component_schema") != 3
                or record.get("target") != host_target()
            ):
                raise BuildError("缓存制品与指纹记录不符")
        except OSError, ValueError, TypeError, KeyError, AttributeError, BuildError, ManifestError:
            return None, "invalid-cache-entry"
        return {
            "record": record,
            "artifacts_sha256": receipt["artifacts_sha256"],
        }, "verified-cache-entry"

    def materialize(self, key: str, component: str, out: Path) -> tuple[dict | None, str]:
        """从缓存复制经核验的交付目录，损坏或不可用时返回未命中。"""
        entry, reason = self._read(key, component)
        if entry is None:
            return None, reason
        try:
            shutil.copytree(self.root / key / "delivery", out, symlinks=True)
            materialized = verify_component_artifacts(out)
            if (
                materialized != entry["record"]
                or artifact_digest(out, materialized) != entry["artifacts_sha256"]
            ):
                raise BuildError("缓存物化改变了交付内容")
        except OSError, ValueError, TypeError, KeyError, BuildError, ManifestError:
            if out.exists():
                shutil.rmtree(out)
            return None, "invalid-cache-entry"
        return materialized, reason

    def publish(self, key: str, component: str, directory: Path, record: dict) -> None:
        """在同键锁内发布一个完整条目。同期写入可复用先发布的有效条目。"""
        try:
            with acquire_distro_lock(self.root / ".locks" / key):
                current, _ = self._read(key, component)
                if current is not None:
                    return
                with tempfile.TemporaryDirectory(prefix=".publish-", dir=self.root) as temporary:
                    stage = Path(temporary)
                    payload = stage / "new"
                    payload.mkdir()
                    shutil.copytree(directory, payload / "delivery", symlinks=True)
                    receipt = {
                        "fingerprint": key,
                        "manifest_sha256": _sha256_file(directory / "manifest.json"),
                        "artifacts_sha256": artifact_digest(directory, record),
                    }
                    (payload / "cache.json").write_text(
                        json.dumps(receipt, sort_keys=True), encoding="utf-8"
                    )
                    dest = self.root / key
                    if dest.exists() or dest.is_symlink():
                        dest.rename(stage / "invalid")
                    payload.rename(dest)
        except OSError, RuntimeRefError:
            return
