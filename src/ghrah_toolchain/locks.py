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
