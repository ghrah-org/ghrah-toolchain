# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
# SPDX-License-Identifier: Apache-2.0
"""能力包文件选择、稳定 ZIP 和导入前的静态复验。"""

import hashlib
import os
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from ghrah_ability_format.archive import DEFAULT_LIMITS, MAX_TREE_DEPTH, extract_package
from ghrah_ability_format.authoring import check_source, inspect_archive
from ghrah_ability_format.definition import AbilityIdentity
from ghrah_ability_format.import_source import ROLES, prepare_source
from ghrah_ability_format.paths import check_relative_path, is_link
from ghrah_ability_format.yaml_input import load_yaml

# 目标 Core 导入服务对上传字节的限制，独立于共享库的解压预算。
MAX_UPLOAD_BYTES = 256 << 20
_IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".tox",
    ".cache",
    "dist",
    "build",
}
_IGNORED_FILES = {".ds_store", "desktop.ini", "thumbs.db", ".gitignore", ".gitattributes"}
_PRIVATE = re.compile(
    r"(?:\.env|\.?passwords?|\.?secrets?|\.?credentials?|\.?tokens?|id_rsa|id_ed25519|id_ecdsa|"
    r"\.netrc|\.npmrc|\.pypirc|\.ssh|\.aws)(?:[._-].*)?$|.*\.(?:key|pem|p12|pfx|lock\.ya?ml)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Report:
    """已复验的归档及其实际导入身份。"""

    identity: AbilityIdentity
    count: int | None
    files: tuple[str, ...]
    digest: str
    package_digest: str | None
    notes: tuple[str, ...]


def check_server(server: str | None) -> None:
    """作者包只能引用服务名，不允许将连接地址或凭据作为服务名交付。"""
    if server is not None and not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", server):
        raise ValueError("mcp.server 请只填服务名，不能填写 URL、连接参数或密钥")


def _allowed(name: str, bare: bool) -> bool:
    parts = name.split("/")
    if parts[-1].casefold() in _IGNORED_FILES or parts[-1].endswith((".pyc", ".pyo")):
        return False
    if any(_PRIVATE.fullmatch(part) for part in parts):
        return False
    if bare:
        return name == "SKILL.md" or (len(parts) >= 2 and parts[0] in ROLES)
    if name == "ability.yaml":
        return True
    if parts[0] == "operations":
        return len(parts) == 2 and parts[1].endswith(".py")
    return parts[0] == "skills" and (
        (len(parts) == 3 and parts[2] == "SKILL.md") or (len(parts) >= 4 and parts[2] in ROLES)
    )


def _check_files(names: list[str]) -> bool:
    bare = "SKILL.md" in names
    bad = sorted(name for name in names if not _allowed(name, bare))
    if bad:
        raise ValueError("拒绝未声明文件、安装记录或疑似凭据文件，" + "、".join(bad))
    if not bare and "ability.yaml" not in names:
        raise ValueError("缺少 ability.yaml，请先运行 ghrah ability build")
    return bare


def _raise(error: OSError) -> None:
    raise error


def _copy(path: Path, target: Path, budget: int) -> int:
    """只复制核对过的普通文件，按实际读取量限制字节。"""
    info = path.lstat()
    if is_link(path) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"拒绝链接或非普通文件 {path}")
    if info.st_size > budget:
        raise ValueError(f"文件超出体积预算 {path}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with path.open("rb") as src, target.open("xb") as dest:
        if not os.path.samestat(info, os.fstat(src.fileno())):
            raise ValueError(f"读取期间文件已被替换 {path}")
        remaining = info.st_size
        while chunk := src.read(1 << 20):
            remaining -= len(chunk)
            if remaining < 0:
                raise ValueError(f"读取期间文件已改变 {path}")
            dest.write(chunk)
        if remaining or os.fstat(src.fileno()).st_mtime_ns != info.st_mtime_ns:
            raise ValueError(f"读取期间文件已改变 {path}")
    return info.st_size


def _snapshot(source: Path, dest: Path) -> list[str]:
    files = {}
    seen = set()
    for folder, dirs, names in os.walk(source, onerror=_raise):
        base = Path(folder)
        for directory in dirs.copy():
            if is_link(base / directory):
                raise ValueError(f"拒绝链接 {base / directory}")
            if directory.casefold() in _IGNORED_DIRS:
                dirs.remove(directory)
        for filename in names:
            path = base / filename
            if is_link(path):
                raise ValueError(f"拒绝链接 {path}")
            if filename.casefold() in _IGNORED_FILES or path.suffix in {".pyc", ".pyo"}:
                continue
            name = check_relative_path(path.relative_to(source).as_posix(), what="能力包文件")
            if name.casefold() in seen:
                raise ValueError(f"路径冲突 {name}")
            if name.count("/") > MAX_TREE_DEPTH or len(files) >= DEFAULT_LIMITS.max_entries:
                raise ValueError(f"目录深度或文件数超出预算 {name}")
            seen.add(name.casefold())
            files[name] = path
    ordered = sorted(files)
    _check_files(ordered)
    budget = min(MAX_UPLOAD_BYTES, DEFAULT_LIMITS.max_total_bytes)
    for name in ordered:
        budget -= _copy(files[name], dest / name, min(budget, DEFAULT_LIMITS.max_file_bytes))
    return ordered


def _check_index(root: Path, names: list[str]) -> tuple[str, ...]:
    if _check_files(names):
        return ("裸 Skill 身份由导入文件名推导，改名后请重新验证",)
    result = check_source(root)
    check_server(result.server)
    return result.diagnostics


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def _write(root: Path, names: list[str], archive: Path) -> dict[str, str]:
    _check_index(root, names)
    # 由同源导入器规范化文本。裸 Skill 仅在副本中移动，写入 ZIP 时保留原始布局。
    prepared = prepare_source(root, archive.name)
    if "SKILL.md" in names:
        _, definition = prepared
        (key,) = definition.skills
        root = root / "skills" / key
    expected = {name: _digest(root / name) for name in names}
    with ZipFile(archive, "x", compression=ZIP_STORED) as z:
        for name in names:
            info = ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            with (root / name).open("rb") as src, z.open(info, "w") as dest:
                shutil.copyfileobj(src, dest, 1 << 20)
    return expected


def _entries(archive: Path) -> tuple[str, ...]:
    """包括目录项在内检查 ZIP，拒绝提取时会被隐藏或改名的条目。"""
    names = []
    seen = set()
    with ZipFile(archive) as z:
        if len(z.infolist()) > DEFAULT_LIMITS.max_entries:
            raise ValueError("压缩包条目过多")
        for info in z.infolist():
            raw = info.orig_filename
            if raw != info.filename or raw != raw.strip():
                raise ValueError(f"归档条目名不明确 {raw!r}")
            name = check_relative_path(raw.removesuffix("/"), what="归档条目")
            if name.casefold() in seen:
                raise ValueError(f"重复条目或路径冲突 {name}")
            seen.add(name.casefold())
            mode = stat.S_IFMT(info.external_attr >> 16)
            if mode and mode != (stat.S_IFDIR if info.is_dir() else stat.S_IFREG):
                raise ValueError(f"拒绝链接或特殊条目 {name}")
            if info.flag_bits & 1 or (info.is_dir() and info.file_size):
                raise ValueError(f"拒绝加密条目或含数据的目录 {name}")
            if any(part.casefold() in _IGNORED_DIRS for part in name.split("/")[:-1]):
                raise ValueError(f"归档中包含缓存或构建目录 {name}")
            if not info.is_dir():
                names.append(name)
    return tuple(sorted(names))


def _verify(archive: Path, dest: Path, expected: dict[str, str] | None = None) -> Report:
    if archive.stat().st_size > MAX_UPLOAD_BYTES:
        raise ValueError("ZIP 超出 Core 上传预算")
    names = _entries(archive)
    root = extract_package(archive, dest, format="zip", limits=DEFAULT_LIMITS)
    if expected is not None and (
        names != tuple(expected) or any(_digest(root / name) != expected[name] for name in names)
    ):
        raise ValueError("回读归档时文件清单或内容发生变化")
    # 允许只有一层或多层的外包装目录，不忽略包外文件。
    while len(children := list(root.iterdir())) == 1 and children[0].is_dir():
        if children[0].name in {"skills", "operations"}:
            break
        root = children[0]
    notes = _check_index(
        root, [p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]
    )
    # 另按导入端的清单优先策略计算实际安装摘要，保留合法注释及映射排版。
    result = inspect_archive(archive, limits=DEFAULT_LIMITS)
    manifest = load_yaml(result.manifest)
    identity = AbilityIdentity.model_validate(manifest["identity"])
    if len(identity.full_name) > 128:
        raise ValueError("包标识超过 Core 的 128 字符限制")
    for part in identity.full_name.split("."):
        check_relative_path(part, what="安装目录")
    return Report(
        identity,
        None if result.server else len(manifest["members"]),
        names,
        _digest(archive),
        result.package_digest,
        notes,
    )


def _zip_name(path: Path) -> None:
    if path.suffix.lower() != ".zip" or not path.name.isprintable():
        raise ValueError(f"请使用 .zip 文件名 {path}")
    check_relative_path(path.name, what="归档文件名")


def verify(archive: Path) -> Report:
    """对同一份归档副本完成检查和摘要计算，不安装、不执行。"""
    _zip_name(archive)
    with TemporaryDirectory() as temp:
        work = Path(temp)
        snapshot = work / archive.name
        _copy(archive, snapshot, MAX_UPLOAD_BYTES)
        return _verify(snapshot, work / "unpacked")


def pack(source: Path, output: Path) -> Report:
    """从私有快照写包，独立复验后无覆盖地发布。"""
    _zip_name(output)
    if is_link(source) or not source.is_dir():
        raise ValueError("源包根必须是普通目录")
    if output.resolve().is_relative_to(source.resolve()):
        raise ValueError("输出 ZIP 必须位于源码目录之外")
    if os.path.lexists(output):
        raise ValueError(f"拒绝覆盖已有交付物 {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp:
        work = Path(temp)
        root = work / "source"
        names = _snapshot(source, root)
        archive = work / output.name
        expected = _write(root, names, archive)
        result = _verify(archive, work / "unpacked", expected)
        os.link(archive, output)
        return result
