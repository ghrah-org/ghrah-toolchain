# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# SPDX-License-Identifier: Apache-2.0

"""按固定 Git 提交导出源码，计算组件与发行制品的摘要。"""

import hashlib
import tarfile
from pathlib import Path

from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.process import run_command


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_commit(repo: Path, ref: str) -> str:
    """归一化候选 ref → 完整 commit sha（``rev-parse --verify <x>^{commit}`` peel）。"""
    cp = run_command(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
        check=False,
    )
    if cp.returncode != 0 or not cp.stdout.strip():
        raise BuildError(
            f"无法找到指定的源码版本: {ref!r}（{cp.stderr.strip() or '分支、标签或提交不存在'}）"
        )
    return cp.stdout.strip()


def _archive_source(repo: Path, sha: str, staging: Path) -> Path:
    """``git archive`` → ``<staging>/src/``（tarfile 解包，不依赖系统 tar）。"""
    src_tar = staging / "src.tar"
    run_command(["git", "-C", str(repo), "archive", "--format=tar", f"--output={src_tar}", sha])
    src = staging / "src"
    src.mkdir(parents=True)
    with tarfile.open(src_tar) as tf:
        tf.extractall(src, filter="data")
    src_tar.unlink()
    return src
