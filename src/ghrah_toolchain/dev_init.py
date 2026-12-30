# SPDX-License-Identifier: Apache-2.0
"""在最终位置初始化开发环境。重试依据各管理器的实际提交点，不另存安装状态。"""

import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import tomlkit
from mei import package_store
from mei.application.offline import apply, preview
from mei.channel import check_target
from mei.index import Index
from mei.native_artifact import execution_target
from mei.package_allocation import encode_record

from ghrah_toolchain.dev_environment import (
    DevEnvironment,
    DevLocation,
    NotInitializedError,
    _check_root,
    _ordinary,
    open_environment,
)
from ghrah_toolchain.dev_operation import (
    _input,
    check_location,
    child_env,
    mei_command,
    registered_sources,
    resolve_operation,
)
from ghrah_toolchain.dev_runtime import _check_plan, _release, assemble_trial, run_trial
from ghrah_toolchain.errors import LayoutError
from ghrah_toolchain.runtime_ref import RuntimeRefManager
from ghrah_toolchain.toml_io import atomic_write


@contextmanager
def _lock(path: Path, *, shared=False):
    # 目录锁与发行仓的本地源写锁兼容。空目录中不放占位文件，进程退出即解锁。
    import fcntl

    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LayoutError(f"目录正在使用，请稍后重试: {path}") from exc
        yield
    finally:
        os.close(fd)


def _identity(env: DevEnvironment) -> None:
    config = dict(schema=1, id=env.id.hex, name=env.name, target=env.target)
    if env.builder:
        config["builder"] = str(env.builder)
    atomic_write(env.root / "environment.toml", tomlkit.dumps(config))
    env.revalidate()


def _verify(path: Path, target: str, expected: str | None = None) -> str:
    marker = path / ".ghrah-local-source"
    _ordinary(marker, file=True)
    if (
        not marker.exists()
        or marker.read_bytes() != f"ghrah-local-source/1 {target} unstable\n".encode()
    ):
        raise LayoutError(f"需要 {target} 的 unstable 本地目录源: {path}")
    index = Index.load(path, expected=expected)
    check_target(index, target)
    index.verify()
    return index.digest


def _copy_tree(source: Path, dest: Path) -> None:
    _ordinary(source)
    dest.mkdir()
    for child in source.iterdir():
        if child.is_dir():
            _copy_tree(child, dest / child.name)
        else:
            _ordinary(child, file=True)
            shutil.copy(child, dest / child.name)


def _import_source(env: DevEnvironment, source: Path, digest: str) -> None:
    dest = env.project_source
    dest.parent.mkdir(exist_ok=True)
    with _lock(source, shared=True), tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp) / "project"
        stage.mkdir()
        for name in (".ghrah-local-source", "index.json"):
            _ordinary(source / name, file=True)
            shutil.copy(source / name, stage / name)
        for name in ("pool", "history", "releases"):
            _copy_tree(source / name, stage / name)
        _verify(stage, env.target, digest)
        stage.rename(dest)


def _wheels(path: Path) -> list[Path]:
    files = sorted(path.glob("*.whl"))
    if not files:
        raise LayoutError(f"缺少离线 wheel: {path}")
    for file in files:
        _ordinary(file, file=True)
    return files


def _cache_wheels(env: DevEnvironment, wheels: Path, *, installed: bool) -> None:
    # 安装缺件时允许追加，但禁止同名替换或链接回外部目录。
    missing = []
    for file in _wheels(wheels):
        dest = env.wheels / file.name
        _ordinary(dest, file=True)
        if not dest.exists():
            missing.append(file)
        elif dest.read_bytes() != file.read_bytes():
            raise LayoutError(f"已有同名不同内容的 wheel: {file.name}")
    if not missing:
        return
    if installed:
        raise LayoutError("初始化不能更改已安装环境的离线依赖")
    env.wheels.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=env.root) as tmp:
        for file in missing:
            copy = Path(tmp) / file.name
            shutil.copyfile(file, copy)
            copy.rename(env.wheels / file.name)


def _install(env: DevEnvironment, digest: str) -> None:
    if "project" not in registered_sources(env):
        mei_command(
            env,
            "source",
            "add-directory",
            "project",
            str(env.project_source),
            "--target",
            env.target,
        )
    resolve_operation(env, "update")
    if not package_store.exists(env.mei_root) or not package_store.status(env.mei_root)["revision"]:
        receipt = mei_command(env, "sync", "project", "--select", "ghrah")
        if receipt["sources"]["project"]["sha256"] != digest:
            raise LayoutError("同步过程中开发源索引发生变化")
        opts = dict(root=env.mei_root, root_id="ghrah", index=env.project_source, target=env.target)
        selection = preview("add", ["ghrah"], **opts)
        if not selection["compatible"]:
            raise LayoutError("开发桌面的组合与本机不兼容")
        apply("add", ["ghrah"], **opts, plan=encode_record(selection["plan"]), operation="add")
    with package_store.open_snapshot(env.mei_root) as snapshot:
        _, revision, _ = snapshot.identity()
    if not _release(env, revision).exists():
        assemble_trial(env)
    # install 会重新核对候选的成员、布局和依赖，再由实例事务选择 current。
    run_trial(env, "install")


def _build_source(env: DevEnvironment) -> None:
    """只在首次建源时联网。临时目录中的运行依赖和源通过同一批验收。"""
    from ghrah_toolchain.commands.repo import _verify as verify_build

    op = resolve_operation(env, "create")
    process = child_env(op, os.environ)
    process["pnpm_config_store_dir"] = str(env.cache_root / "pnpm/store")
    for directory in (
        env.cache_root / "uv",
        env.cache_root / "pnpm",
        env.cache_root / "pnpm/store",
    ):
        _ordinary(directory)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    env.project_source.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=env.project_source.parent) as tmp:
        source = Path(tmp) / "project"
        repository = "ghrah-org/ghrah"
        subprocess.run(
            [
                sys.executable,
                "-IB",
                op.builder / "scripts/repo_create.py",
                "--from-github",
                repository,
                "--out",
                source,
                "--keep-wheels",
            ],
            env=process,
            check=True,
            stdout=sys.stderr,
        )
        report = verify_build(source, repository, env.target, [])
        _verify(source, env.target, report["index_sha256"])
        _wheels(source / "wheels")
        env.revalidate()
        if env.project_source.exists():
            raise LayoutError("建源时目标目录已被占用")
        source.rename(env.project_source)


def initialize(
    location: DevLocation,
    *,
    source: str | Path | None = None,
    wheels: str | Path | None = None,
    builder: str | Path | None = None,
    from_github: bool = False,
    pnpm: Path | None = None,
) -> DevEnvironment:
    """首次导入本地源和离线依赖。再次调用不会切代、更新或启动已有桌面。"""
    target = execution_target()
    if target != "linux-x86_64-gnu":
        raise LayoutError("从本地目录源初始化目前仅支持 Linux x86_64 GNU")
    if from_github and (source is not None or wheels is not None):
        raise LayoutError("--from-github 不与已有目录源或 --wheels 混用")
    source = _input(source, "--from-repo") if source is not None else None
    wheels = _input(wheels, "--wheels") if wheels is not None else None
    builder = _input(builder, "--builder") if builder is not None else None
    try:
        env = open_environment(location)
    except NotInitializedError:
        env = DevEnvironment(
            location.root, location.cache_base, uuid4(), location.name or "default", target, builder
        )
        env._check_layout()
    if env.target != target:
        raise LayoutError(f"开发环境与本机目标不符: {env.target}")
    check_location(env)
    if from_github and env.builder is None:
        raise LayoutError("从 GitHub 建源需要受信发行仓 --builder")
    if builder is not None:
        env.exclude(builder)
        if env.builder != builder:
            raise LayoutError("初始化不能改写已有环境的 builder")
        for name in ("repo_create.py", "repo_derive.py"):
            script = builder / "scripts" / name
            if not script.is_file() or script.resolve() != script:
                raise LayoutError(f"受信发行仓缺少普通入口文件: {script}")
    if source is not None:
        env.exclude(source)
    if wheels is not None:
        env.exclude(wheels)
    if not from_github and source is None and not env.project_source.exists():
        raise LayoutError("首次初始化需要 --from-repo 指定本地目录源")
    if not from_github and wheels is None and not env.wheels.exists():
        raise LayoutError("首次初始化需要 --wheels 指定离线依赖目录")
    if not from_github:
        _wheels(wheels or env.wheels)
        digest = _verify(source or env.project_source, target)
        if source and env.project_source.exists():
            _verify(env.project_source, target, digest)
    env.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    _check_root(env.root)
    with _lock(env.root):
        try:
            existing = open_environment(location)
        except NotInitializedError:
            _identity(env)
        else:
            if existing != env:
                raise LayoutError("开发环境已变化，请重试")
        resolve_operation(env, "assemble")
        installed = env.trial.current.exists() or env.trial.current.is_symlink()
        if from_github and not installed and not env.project_source.exists():
            if env.mei_root.exists() or env.trial.root.exists():
                raise LayoutError("已有包根或实例但缺少开发源，请检查原环境")
            _build_source(env)
        if from_github:
            digest = _verify(env.project_source, target)
            staged = env.project_source / "wheels"
            _ordinary(staged)
            if not env.wheels.exists() and not installed:
                _wheels(staged)
                staged.rename(env.wheels)
            _wheels(env.wheels)
        if installed:
            resolve_operation(env, "update")
            current = RuntimeRefManager(root=env.ghrah_home).resolve("trial")
            _check_plan(env, current.path)
        elif env.trial.data.exists() and any(env.trial.data.iterdir()):
            raise LayoutError("实例已有业务数据但缺少 current，请先恢复原安装")
        if pnpm and not (env.cache_root / "pnpm").exists():
            env.cache_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.TemporaryDirectory(dir=env.cache_root) as tmp:
                stage = Path(tmp) / "pnpm"
                _copy_tree(pnpm, stage)
                stage.rename(env.cache_root / "pnpm")
        if wheels:
            _cache_wheels(env, wheels, installed=installed)
        if installed:
            return env
        if not env.project_source.exists():
            _import_source(env, source, digest)
        _install(env, digest)
        return env
