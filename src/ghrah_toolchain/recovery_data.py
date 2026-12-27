# SPDX-License-Identifier: Apache-2.0
"""在停机数据的私有副本上核验已知存储格式。此处不运行迁移或回放业务。"""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from ghrah_toolchain.build import _sha256_file
from ghrah_toolchain.errors import ToolchainError

# application_id、user_version、规范排序后的 sqlite_master 摘要，随读写程序一起审定。
_AGENTCONF = "agentconf.sqlite3"
_FORMATS = {
    _AGENTCONF: (
        0,
        6,
        "4adb648cf672644844c34fc801d9884b6af78083fe1089b46d202f86590fe9df",
    ),
    "service-policy.sqlite3": (
        0,
        1,
        "86e71f440a2ec27078153480925089f11db41f0e982fe0a6e77103f9929dc010",
    ),
    "project-agent-desired.sqlite3": (
        1195917641,
        1,
        "99ec044e87e9a3a0084e82eb26ce5a87e40efba5282dc32b3d6a42500ecad034",
    ),
    "core.sqlite3": (
        1195921987,
        46,
        "c07efd384b691c7ca938b3163f32a296b17f7d1cdbb48130b57597bde8a50dd6",
    ),
    "project.sqlite3": (
        1195921482,
        15,
        "455159e94ca5b9471e2b449ffcf5a2148b5fc6f73ccbc8b649f7595682f9b346",
    ),
    ".ghrah-workspaces.sqlite3": (
        1195923283,
        3,
        "93334eedfd045ca6a2c9b36f8944c0f8ffef339c2e2cb47d206e129a052d8b82",
    ),
    "chat.sqlite3": (
        1195921987,
        1,
        "2b0550282eb8c79a8518b7d3b395f503693a01bee1fb2cf8db4e1b1b112625e9",
    ),
}
_POLICY = "init/service-policy.sqlite3"
_PROJECT = "subject-project/project.sqlite3"
_SUBJECT = {_POLICY, _PROJECT, "init/project-agent-desired.sqlite3", "core-management/core.sqlite3"}
_STORES = {
    "kernel-only": {_POLICY},
    "agent-room": {_POLICY, "agent-room/chat.sqlite3"},
    "core-minimal": {_POLICY, "managed-core/core.sqlite3"},
    "subject-project": {_POLICY, _PROJECT},
    "subject-abilities": _SUBJECT,
    "ghrah": _SUBJECT,
}


def data_identity(data: Path) -> list:
    """同时绑定实际绝对路径与目录身份，避免换盘后把空目录当成原数据。"""
    stat = data.stat()
    return [str(data), stat.st_dev, stat.st_ino]


@contextmanager
def data_lease(data: Path) -> Iterator[None]:
    """同一数据根只允许一棵受管进程树或一次切换操作。"""
    if os.name == "nt":
        import msvcrt

        # 与数据目录同级，避免锁文件进入数据库快照。崩溃时系统自动释放字节锁。
        path = data.parent / f".ghrah-data-{data.stat().st_ino:x}.lock"
        if path.is_symlink() or path.is_junction():
            raise ToolchainError("数据锁不能是链接")
        with path.open("a+b") as handle:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise ToolchainError("无法独占实例数据根，请先确认所有写入者已退出") from exc
            yield
        return
    if not sys.platform.startswith("linux"):
        yield
        return
    import fcntl

    fd = os.open(data, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ToolchainError("无法独占实例数据根，请先确认所有写入者已退出") from exc
        yield
    finally:
        os.close(fd)


def _inspect(db: sqlite3.Connection, name: str) -> dict:
    db.execute("PRAGMA trusted_schema=OFF")
    app = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    schema = db.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master "
        "WHERE name NOT GLOB 'sqlite_*' ORDER BY type,name"
    ).fetchall()
    digest = hashlib.sha256(json.dumps(schema).encode()).hexdigest()
    if (app, version, digest) != _FORMATS[name]:
        raise ToolchainError(f"{name} 迁移版本或结构不兼容 ({app}, {version})")
    if (
        db.execute("PRAGMA quick_check").fetchall() != [("ok",)]
        or db.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise ToolchainError(f"{name} 完整性检查失败")
    result = {"application_id": app, "user_version": version, "schema_sha256": digest}
    if name == "core.sqlite3":
        rows = db.execute("SELECT * FROM agent_schema_versions").fetchall()
        if rows != [("agent_instance_store", 1)]:
            raise ToolchainError("Core 实例库迁移记录不兼容")
        result["agent_instance_store"] = 1
        if db.execute(
            "SELECT 1 FROM managed_tool_calls WHERE state='running' "
            "OR effect_state='unknown' LIMIT 1"
        ).fetchone():
            raise ToolchainError("工具调用仍在执行或业务效果未知，须先对账")
    return result


def _database(path: Path) -> dict:
    # immutable=1 会忽略 WAL。只让 SQLite 在临时副本上重建共享索引。
    with tempfile.TemporaryDirectory(prefix="ghrah-read-") as temp:
        private = Path(temp) / path.name
        shutil.copyfile(path, private)
        wal = path.with_name(path.name + "-wal")
        wal_copy = private.with_name(wal.name)
        if wal.exists():
            shutil.copyfile(wal, wal_copy)
        size = wal_copy.stat().st_size if wal_copy.exists() else 0
        with closing(sqlite3.connect(private.as_uri() + "?mode=ro", uri=True)) as db:
            result = _inspect(db, path.name)
            if size:
                # NOOP 仅读取 SQLite 已识别的已提交帧数。不能把损坏或截断的
                # 尾部忽略后，拿最后一版能读的旧结构作为兼容证明。
                frames = db.execute("PRAGMA wal_checkpoint(NOOP)").fetchone()[1]
                page_size = db.execute("PRAGMA page_size").fetchone()[0]
                if frames <= 0 or size != 32 + frames * (24 + page_size):
                    raise ToolchainError(f"{path.name} 的 WAL 存在无法核对的记录")
                result["wal_sha256"] = _sha256_file(wal_copy)
            result["sha256"] = _sha256_file(private)
            return result


def _paths(data: Path, stores: set[str]) -> set[str]:
    files = set()
    for root, dirs, names in data.walk(on_error=_walk_error):
        for name in dirs + names:
            path = root / name
            relative = path.relative_to(data).as_posix()
            if path.is_symlink() or path.is_junction() or not (path.is_dir() or path.is_file()):
                raise ToolchainError(f"数据路径不安全: {relative}")
            if name in dirs:
                if any(store.startswith(relative + "/") for store in stores):
                    continue
                if _PROJECT in stores and re.fullmatch(
                    r"subject-project/projects(?:/[0-9a-f]{32})?", relative
                ):
                    continue
                raise ToolchainError(f"未核验的数据目录: {relative}")
            if path.stat().st_nlink != 1:
                raise ToolchainError(f"数据文件存在硬链接: {relative}")
            files.add(relative)
            if _PROJECT in stores and re.fullmatch(
                r"subject-project/projects/[0-9a-f]{32}/\.ghrah-workspaces\.sqlite3", relative
            ):
                stores.add(relative)
    return files


def _walk_error(exc: OSError) -> None:
    raise exc


def inspect_data(data: Path, profile: str, *, initialized: bool) -> dict:
    """逐库检查实际格式和迁移记录，拒绝未知路径、孤立日志与未结束的迁移。"""
    stores = _STORES[profile].copy()
    try:
        files = _paths(data, stores)
        found = stores & files
        if initialized and stores - found:
            raise ToolchainError(f"已运行实例缺少数据库: {sorted(stores - found)}")
        # 只有该固定组合把 Agentconf 投影到实例根，首次访问时才创建。
        # 无主库时不接受孤立 WAL，也不能据此放行其他发行版的同名文件。
        if profile == "subject-abilities" and _AGENTCONF in files:
            found.add(_AGENTCONF)
        allowed = {p + ext for p in found for ext in ("", "-wal", "-shm")}
        for p in stores:
            name = Path(p).name
            if name == "core.sqlite3":
                allowed.add(p.removesuffix(".sqlite3") + ".log")
            lock = p if name in {"chat.sqlite3", "core.sqlite3"} else p.removesuffix(".sqlite3")
            allowed.add(lock + ".lock")
        if files - allowed:
            raise ToolchainError(f"发现未核验的数据或迁移文件: {sorted(files - allowed)}")
        for file in files:
            if file.endswith(".lock"):
                with (data / file).open("rb") as handle:
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return {p: _database(data / p) for p in sorted(found)}
    except BlockingIOError as exc:
        raise ToolchainError("数据文件仍有写入者") from exc
    except (sqlite3.Error, OSError) as exc:
        raise ToolchainError(f"不能确认当前数据可读: {exc}") from exc
