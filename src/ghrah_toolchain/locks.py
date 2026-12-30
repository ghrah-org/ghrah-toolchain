# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# SPDX-License-Identifier: Apache-2.0

"""实例与制品目录的互斥锁和持有者存活检查。"""

import contextlib
import logging
import os
import time
from pathlib import Path

from ghrah_toolchain.errors import RuntimeRefError

logger = logging.getLogger(__name__)
_STALE_LOCK_SECONDS = 600.0


# ── 锁 ──────────────────────────────────────────────────────


def distro_lock_path(distro_root: Path) -> Path:
    """发行级锁文件路径。"""
    return distro_root / ".bootloader.lock"


def _pid_alive(pid: int) -> bool | None:
    """pid 存活探测（三值：``None`` = 探测不可用，fail-closed 由调用方处理）。

    - POSIX：``os.kill(pid, 0)``（恒返回 bool）；
    - Windows：``winproc.pid_alive``（OpenProcess + GetExitCodeProcess；
      替换早期恒返回 True 的桩实现）。``None`` 仅在探测不可用时出现。
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        from ghrah_toolchain import winproc

        return winproc.pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _lock_is_stale(path: Path, stale_after: float) -> bool:
    try:
        age = time.time() - path.stat().st_mtime
        pid = int(path.read_text(encoding="utf-8").strip())
    except FileNotFoundError:
        return True
    except OSError, ValueError:
        # 刚创建的锁可能尚未写入 PID，不能在该竞窗抢走它。
        return path.exists() and time.time() - path.stat().st_mtime > stale_after
    # 探测不可用（None）不判死——时间兜底（600s）仍在，探测失败不应
    # 让锁被误回收（与 pidfile 的 fail-closed 语义一致）
    alive = _pid_alive(pid)
    return alive is False or (alive is None and age > stale_after)


def acquire_distro_lock(distro_root: Path, *, stale_after: float = _STALE_LOCK_SECONDS):
    """锁定具名实例的安装、切换或启动。"""
    return acquire_path_lock(distro_lock_path(distro_root), stale_after=stale_after)


@contextlib.contextmanager
def acquire_path_lock(path: Path, *, stale_after: float = _STALE_LOCK_SECONDS):
    """``O_CREAT|O_EXCL`` 锁 + 写 pid；陈旧（超时/死 pid）回收重试，否则报错。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if _lock_is_stale(path, stale_after):
                logger.warning("清理已失效的安装操作锁文件: %s", path)
                with contextlib.suppress(FileNotFoundError):
                    path.unlink()
                continue
            raise RuntimeRefError(
                f"另一工具链操作正在运行（锁: {path}）；请等待其完成后重试"
            ) from None
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        break
    try:
        yield path
    finally:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


@contextlib.contextmanager
def source_lock(path: Path, *, shared: bool = False, wait: bool = True):
    """在源目录本身上互斥。Windows 按卷号和文件 ID 串行，进程退出后由系统解锁。"""
    if path.is_symlink() or path.is_junction() or not path.is_dir():
        raise ValueError(f"需要真实目录 {path}")
    if os.name != "nt":
        import fcntl

        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            fcntl.flock(fd, mode if wait else mode | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)
        return

    import ctypes
    from ctypes import wintypes

    stat = path.stat()
    if not stat.st_ino:
        raise ValueError(f"无法识别本地目录 {path}")
    name = f"Global\\ghrah-source-{stat.st_dev:x}-{stat.st_ino:x}"
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateMutexW
    create.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    create.restype = wintypes.HANDLE
    handle = wintypes.HANDLE(create(None, False, name))
    if not handle.value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        status = kernel.WaitForSingleObject(handle, 0xFFFFFFFF if wait else 0)
        if status == 0x102:
            raise BlockingIOError(f"目录正在使用 {path}")
        # WAIT_ABANDONED 也已取得锁。调用方仍须重新读取活动索引。
        if status not in (0, 0x80):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not os.path.samestat(stat, path.stat()):
                raise ValueError(f"锁定期间目录已变化 {path}")
            yield
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)
