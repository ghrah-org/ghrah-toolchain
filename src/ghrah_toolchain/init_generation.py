# SPDX-License-Identifier: Apache-2.0
"""安装新版发布目录，并以真实 Init 的回执管理具名实例。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING

from packaging.specifiers import SpecifierSet
from packaging.version import Version

from ghrah_toolchain import kernel_recovery, snapshot, update_journal, winproc
from ghrah_toolchain.build import _sha256_file
from ghrah_toolchain.component import relative_path
from ghrah_toolchain.component_build import verify_component_artifacts
from ghrah_toolchain.errors import ToolchainError
from ghrah_toolchain.init_artifact import MANAGER_MODULE, validate_manager
from ghrah_toolchain.layout import (
    BootToml,
    DistroLayout,
    DistroToml,
    render_distro_toml,
    resolve_data_root,
)
from ghrah_toolchain.locks import acquire_distro_lock
from ghrah_toolchain.materialize import (
    FINGERPRINT_NAME,
    GENERATION_TOML,
    GenerationInfo,
    GenerationSpec,
    _install_python_env,
    _venv_python,
    generation_fingerprint,
    read_generation,
)
from ghrah_toolchain.recovery_data import data_lease
from ghrah_toolchain.release_output import PINS, PLAN, lock_release
from ghrah_toolchain.runtime_ref import (
    BootEntry,
    repoint_current,
)

if TYPE_CHECKING:
    from ghrah_toolchain.boot import BootTarget

logger = logging.getLogger(__name__)


def _file(root: Path, value: str) -> Path:
    path = root / relative_path(value, PLAN)
    if not path.resolve().is_relative_to(root.resolve()) or not path.is_file():
        raise ToolchainError(f"{PLAN}: 无效的发布文件 {value}")
    return path


def _python_request(system: dict) -> str:
    built = system["python"]
    requirement = SpecifierSet(system.get("python_version", ""))
    if Version(built) not in requirement:
        raise ValueError("运行描述的构建 Python 版本不满足 system.python_version")
    return built


def _plan(root: Path) -> dict:
    path = root / PLAN
    try:
        if path.is_symlink():
            raise ValueError("运行描述须为普通文件")
        plan = json.loads(path.read_text(encoding="utf-8"))
        if (
            plan["kind"] != "runtime-plan"
            or type(plan["schema"]) is not int
            or plan["schema"] not in (2, 3, 4)
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", plan["source_commit"])
            or not re.fullmatch(r"3\.\d+\.\d+", plan["system"]["python"])
        ):
            raise ValueError("需要正式的 runtime-plan Schema 2、3 或 4，请重新构建发行版")
        _python_request(plan["system"])
        startup_timeout = plan["system"].get("startup_timeout_ms", 30_000)
        if type(startup_timeout) is not int or startup_timeout <= 0:
            raise ValueError("无效的安装代引导期限")
        return plan
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ToolchainError(f"{path}: 无法读取运行描述: {exc}") from exc


def _wheels(root: Path, plan: dict) -> list[Path]:
    wheels = set()
    try:
        if plan["schema"] in (3, 4):
            from mei.package_runtime import verify_packages

            from ghrah_toolchain.package_release import check_requirements, verify_runtime_rules

            verify_packages(root, plan)
            verify_runtime_rules(root, plan)
            check_requirements((root / PINS).read_bytes(), plan["wheels"])
            return sorted(_file(root, path) for path in plan["wheels"].values())
        for name, item in plan["components"].items():
            manifest = _file(root, item["manifest"])
            if (
                item["manifest"] != f"components/{name}/manifest.json"
                or manifest.is_symlink()
                or _sha256_file(manifest) != item["sha256"]
            ):
                raise ToolchainError(f"{PLAN}: 组件 {name} 的交付记录摘要不一致")
            record = verify_component_artifacts(manifest.parent)
            if record["id"] != name or record.get("component_schema") not in (3, 4):
                raise ToolchainError(f"{PLAN}: 组件 {name} 的交付身份不一致")
            for spec in record["artifacts"].values():
                if spec["kind"] == "package" and spec.get("format") == "wheel":
                    path = manifest.parent / spec["path"]
                    wheels.add(path)
        selected = [_file(root, path) for path in plan["wheels"].values()]
        if not selected or len(selected) != len(wheels) or set(selected) != wheels:
            raise ToolchainError(f"{PLAN}: 运行环境的 wheel 集合与组件声明不一致")
        return sorted(selected)
    except (KeyError, TypeError, AttributeError, ValueError, OSError) as exc:
        raise ToolchainError(f"{PLAN}: 交付目录无效: {exc}") from exc


def _init_module(plan: dict) -> str:
    try:
        validate_manager(
            plan["system"]["manager"], plan["wheels"], packaged=plan.get("schema") in (3, 4)
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ToolchainError(f"{PLAN}: 无法确定服务管理器入口: {exc}") from exc
    return MANAGER_MODULE


def _environment(config: DistroToml) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GHRAH_SUBJECT_")}
    env.update(config.environment)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    return env


def _data_root(layout: DistroLayout, config: DistroToml) -> Path:
    data = resolve_data_root(layout, config)
    if not data.is_absolute():
        raise ToolchainError("新版发行版的 data.root 须为绝对路径")
    data = data.resolve()
    protected = (
        layout.generations,
        layout.root / "versions",
        layout.root / "logs",
        data.parent / "snapshots",
    )
    if layout.root.resolve().is_relative_to(data) or any(
        data.is_relative_to(path.resolve()) or path.resolve().is_relative_to(data)
        for path in protected
    ):
        raise ToolchainError("实例数据根不能与安装代、日志或快照目录重叠")
    return data


def _generation_inputs(root: Path) -> tuple[Path, Path]:
    # Init 分别从解释器和计划定位 site-packages 与 packages，二者都含深层资源。
    directory = Path(snapshot._long_path(root))
    return _venv_python(directory / "env" / ".venv"), directory / PLAN


def _preflight(root: Path, layout: DistroLayout, config: DistroToml, module: str) -> None:
    interpreter, plan_path = _generation_inputs(root)
    try:
        completed = subprocess.run(
            [
                str(interpreter),
                "-I",
                "-m",
                module,
                "--check",
                "--runtime-plan",
                str(plan_path),
                "--data-root",
                str(_data_root(layout, config)),
                "--instance-root",
                str(layout.root),
            ],
            env=_environment(config),
            cwd=layout.root,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ToolchainError(f"Init 预检无法完成: {exc}") from exc
    if completed.returncode:
        reason = (completed.stderr or completed.stdout).strip().splitlines()
        raise ToolchainError(f"Init 预检失败: {reason[-1] if reason else completed.returncode}")


def verify_generation_plan(root: Path, info: GenerationInfo) -> None:
    """将运行描述和安装依赖清单与本代元数据对账。"""
    for filename, digest in ((PLAN, info.runtime_plan_sha256), (PINS, info.pins_sha256)):
        path = root / filename
        if not digest or path.is_symlink() or not path.is_file() or _sha256_file(path) != digest:
            raise ToolchainError(f"安装代 {root.name} 的 {filename} 摘要不一致")


def require_formal_generation(root: Path) -> GenerationInfo:
    """拒绝原型安装代，并在启动者修改实例记录前校验正式制品。"""
    info = read_generation(root)
    if info is None:
        raise ToolchainError("安装代缺少正式运行描述，请重新构建发行版并用新实例名安装")
    verify_generation_plan(root, info)
    _init_module(_plan(root))
    return info


def _configure(layout: DistroLayout) -> None:
    if layout.distro_toml.exists():
        return
    layout.distro_toml.write_text(
        render_distro_toml(layout.root.name),
        encoding="utf-8",
    )


def _copy_release(source: Path, stage: Path, requirements: bytes) -> None:
    shutil.copy2(source / PLAN, stage / PLAN, follow_symlinks=False)
    schema = _plan(stage)["schema"]
    if schema == 4:
        from ghrah_toolchain.package_release import INPUTS, LAYOUT, LOCK

        for name in (INPUTS, LAYOUT, LOCK):
            shutil.copy2(source / name, stage / name, follow_symlinks=False)
    base = "packages" if schema in (3, 4) else "components"
    if (source / base).is_symlink() or (source / base).is_junction():
        raise ToolchainError(f"{base}: 交付目录不能是链接")
    shutil.copytree(source / base, stage / base, symlinks=True)
    (stage / PINS).write_bytes(requirements)


def _publish_generation(stage: Path, target: Path) -> None:
    # Windows 可能在预检后短暂锁住刚解包的可执行文件。
    deadline = time.monotonic() + 3
    while True:
        try:
            stage.rename(target)
            return
        except OSError as exc:
            if (
                os.name != "nt"
                or getattr(exc, "winerror", None) not in (5, 32)
                or target.exists()
                or time.monotonic() >= deadline
            ):
                raise
            time.sleep(0.1)


def _prepare(
    layout: DistroLayout,
    source: Path,
    spec: GenerationSpec,
    requirements: bytes,
    config: DistroToml,
    *,
    offline: bool = False,
) -> Path:
    target = layout.generations / spec.gen_id()
    if target.is_symlink():
        raise ToolchainError(f"安装代目录不能是符号链接: {target}")
    if target.exists():
        info = read_generation(target)
        if info is None or info.fingerprint != generation_fingerprint(spec):
            raise ToolchainError(f"安装代 {target.name} 的身份与候选不一致")
        verify_generation_plan(target, info)
        _preflight(target, layout, config, _init_module(_plan(target)))
        return target
    layout.generations.mkdir(exist_ok=True)
    # Windows 上即使预检失败，也要能清理已解包的长路径，保留原始诊断。
    # 扩展路径只供临时目录管理器使用，uv 与运行计划仍使用普通路径。
    with tempfile.TemporaryDirectory(
        prefix=".init-stage-", dir=snapshot._long_path(layout.root)
    ) as temp:
        stage = layout.root / Path(temp).name
        _copy_release(source, stage, requirements)
        if _sha256_file(stage / PLAN) != spec.runtime_plan_sha256:
            raise ToolchainError("复制期间发布目录的运行描述发生变化")
        plan = _plan(stage)
        module = _init_module(plan)
        wheels = _wheels(stage, plan)
        env = dict(os.environ)
        if offline:
            env.update(UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never")
        env.setdefault("UV_CACHE_DIR", str(layout.root / "cache" / "uv"))
        _install_python_env(
            stage / "env" / ".venv",
            python=_python_request(plan["system"]),
            wheels=wheels,
            pins=stage / PINS,
            environment=env,
        )
        _preflight(stage, layout, config, module)
        (stage / GENERATION_TOML).write_text(spec.canonical_content(), encoding="utf-8")
        (stage / FINGERPRINT_NAME).write_text(generation_fingerprint(spec) + "\n", encoding="utf-8")
        _publish_generation(stage, target)
    return target


def generation_spec(plan: dict, plan_hash: str, pins_hash: str) -> GenerationSpec:
    """整包和本地重放共用安装代标识，单独保留运行计划指纹。"""
    identity = hashlib.sha256((plan_hash + pins_hash).encode()).hexdigest()[:20]
    return GenerationSpec(
        f"plan-{identity}", plan["source_commit"], pins_hash, runtime_plan_sha256=plan_hash
    )


def install_release(
    layout: DistroLayout,
    source: Path,
    *,
    update: bool,
    requirements: Path | None = None,
    check: bool = False,
) -> dict:
    """物化并预检发布目录，按现有具名实例指针语义切换。"""
    from ghrah_toolchain.instances import _locked, assert_instance_stopped
    from ghrah_toolchain.runtime_ref import RuntimeRefManager

    source = source.expanduser().resolve()
    with ExitStack() as locks:
        locks.enter_context(lock_release(source, reading=True))
        plan = _plan(source)
        if plan["schema"] in (3, 4):
            from ghrah_toolchain.package_release import verify_release_inputs

            verify_release_inputs(source, plan)
            # 预览和复用已有代也必须验收本次传入的制品。
            _wheels(source, plan)
        plan_hash = _sha256_file(source / PLAN)
        pins = requirements or source / PINS
        if requirements is not None or pins.exists():
            pins_content = pins.expanduser().read_bytes()
        else:
            pins_content = b""
        pins_hash = hashlib.sha256(pins_content).hexdigest()
        if plan["schema"] in (3, 4) and pins_hash != plan.get("assembly", {}).get(
            "requirements_sha256"
        ):
            raise ToolchainError("原生依赖锁与装配记录不符")
        spec = generation_spec(plan, plan_hash, pins_hash)
        if update and not layout.current.exists():
            raise ToolchainError("请先安装该具名实例")
        locks.enter_context(acquire_distro_lock(layout.root))
        update_journal.require_idle(layout)
        manager = RuntimeRefManager(root=layout.root.parent)
        if not layout.current.exists() and (
            layout.current.is_symlink()
            or layout.last_good.exists()
            or (layout.root / ".session.json").exists()
        ):
            raise ToolchainError("current 指向的安装代不存在")
        old = manager.resolve(layout.root.name) if layout.current.exists() else None
        if update and old is None:
            raise ToolchainError("请先安装该具名实例")
        installed = require_formal_generation(old.path) if old is not None else None
        if check:
            return {
                "name": layout.root.name,
                "current": old.version,
                "candidate": spec.gen_id(),
                "update_available": old.version != spec.gen_id(),
            }
        result = {
            "name": layout.root.name,
            "generation": spec.gen_id(),
            "commit": spec.base_commit,
            "state": "installed",
            "started": False,
        }
        if old is not None and old.version == spec.gen_id():
            if installed is None or installed.fingerprint != generation_fingerprint(spec):
                raise ToolchainError(f"安装代 {old.version} 的身份与候选不一致")
            return result
        assert_instance_stopped(layout.root)
        config = DistroToml.load(layout.root)
        data_root = _data_root(layout, config)
        review = kernel_recovery.begin(locks, layout, data_root, old.path, plan) if old else None
        if review and (layout.generations / spec.gen_id()).exists():
            kernel_recovery.verify_installed(layout.generations / spec.gen_id())
        target = _prepare(layout, source, spec, pins_content, config)
        entry = BootEntry(
            layout.root.name,
            target.name,
            target,
            spec.base_commit,
        )
        if old and old.path != target:
            saved = snapshot.take(
                layout,
                config,
                old_entry=old,
                new_entry=entry,
                source=f"commit:{spec.base_commit}",
                gate="kernel-recovery" if review else "basic",
            )
            if review:
                kernel_recovery.confirm(
                    layout, _data_root(layout, DistroToml.load(layout.root)), target, review
                )
                result["recovery"] = review
            if saved is not None:
                snapshot.roll(layout, config, config.snapshot_keep)
        _configure(layout)
        data_root.mkdir(parents=True, exist_ok=True)
        repoint_current(layout.root, target.name)
        with _locked(layout.root.parent):
            boot = BootToml.load(layout.root.parent)
            if not boot.default or boot.default.partition("/")[0] == layout.root.name:
                boot.default = entry.label
                boot.save(layout.root.parent)
        return result


def _rollback_unready(target: BootTarget) -> None:
    from ghrah_toolchain.instances import _locked

    layout = target.layout
    with _locked(layout.root):
        if not layout.current.exists() or layout.current.resolve() != target.tree:
            return
        if not layout.last_good.exists():
            return
        previous = layout.last_good.resolve()
        if previous == target.tree or not layout.contains_generation(previous):
            return
        info = read_generation(previous)
        if info is None:
            return
        try:
            verify_generation_plan(previous, info)
            from ghrah_toolchain.rolling import check_package_rollback

            previous_plan = _plan(previous)
            _init_module(previous_plan)
            check_package_rollback(_plan(target.tree), previous_plan)
            _preflight(previous, layout, target.distro_toml, MANAGER_MODULE)
        except ToolchainError as exc:
            logger.warning("上一安装代不能作为回退目标：%s", exc)
            return
        repoint_current(layout.root, previous.name)
        with _locked(layout.root.parent):
            boot = BootToml.load(layout.root.parent)
            if boot.default == target.label:
                boot.default = f"{target.distro}/{previous.name}"
                boot.save(layout.root.parent)
        logger.warning("候选代未就绪，已恢复 current 至 %s", previous.name)


async def _finish(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=8)
        except TimeoutError:
            process.kill()
            await process.wait()


async def run_init_generation(
    target: BootTarget,
    info: GenerationInfo,
    *,
    stop_event: asyncio.Event | None,
    on_ready: Callable[[], None] | None,
    on_details: Callable[[dict], None] | None,
) -> int:
    """运行代内 Init，以 ready、stopped 和错误回执确认实例状态。"""
    from ghrah_toolchain.boot import _update_last_good

    loop = asyncio.get_running_loop()
    stop = stop_event or asyncio.Event()
    ready = False
    terminal = None
    process = None
    watchers = set()
    windows = os.name == "nt"
    signals = (
        signal.SIGTERM,
        signal.SIGINT,
        *([signal.SIGHUP] if hasattr(signal, "SIGHUP") else []),
    )
    if windows:
        signals += (signal.SIGBREAK,)
    rollback = True
    leases = ExitStack()
    previous_handlers = {}
    for signum in signals:
        if windows:
            previous_handlers[signum] = signal.signal(
                signum, lambda *_args: loop.call_soon_threadsafe(stop.set)
            )
        else:
            loop.add_signal_handler(signum, stop.set)
    try:
        verify_generation_plan(target.tree, info)
        plan = _plan(target.tree)
        module = _init_module(plan)
        data = _data_root(target.layout, target.distro_toml)
        data.mkdir(parents=True, exist_ok=True)
        if plan["schema"] in (3, 4):
            rollback = False
            leases.enter_context(data_lease(data))
            kernel_recovery.check_launch(target.layout, target.tree, data)
            rollback = True
        with tempfile.TemporaryDirectory(prefix="ghrah-ctl-") as control:
            endpoint = (
                rf"\\.\pipe\ghrah-{uuid.uuid4().hex}"
                if windows
                else str(Path(control) / "init.sock")
            )
            interpreter, plan_path = _generation_inputs(target.tree)
            environment = _environment(target.distro_toml)
            executable = (
                winproc.venv_base_interpreter(interpreter, environment) if windows else interpreter
            )
            command = [
                str(executable),
                "-I",
                "-X",
                "utf8",
                "-m",
                module,
                "--runtime-plan",
                str(plan_path),
                "--data-root",
                str(data),
                "--instance-root",
                str(target.layout.root),
                "--control-socket",
                endpoint,
            ]
            if windows:
                command.append("--watch-stdin")
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE if windows else None,
                stdout=asyncio.subprocess.PIPE,
                cwd=target.layout.root,
                env=environment,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0,
            )
            assert process.stdout is not None
            request = asyncio.create_task(stop.wait())
            watchers.add(request)
            deadline = loop.time() + plan["system"].get("startup_timeout_ms", 30_000) / 1000
            draining = False
            while True:
                read = asyncio.create_task(process.stdout.readline())
                watchers.add(read)
                remaining = max(0, deadline - loop.time()) if not ready or draining else None
                done, _ = await asyncio.wait(
                    {read, request} if not draining else {read},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    raise ToolchainError("Init 启停回执超时")
                if request in done and not draining:
                    draining = True
                    deadline = loop.time() + 12
                    if process.returncode is None:
                        if windows:
                            process.stdin.close()
                        else:
                            try:
                                process.terminate()
                            except ProcessLookupError:
                                pass
                if read not in done:
                    await asyncio.wait({read}, timeout=max(0, deadline - loop.time()))
                    if not read.done():
                        raise ToolchainError("Init 停机回执超时")
                watchers.discard(read)
                line = read.result()
                if not line:
                    break
                print(line.decode("utf-8", errors="replace").rstrip(), flush=True)
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ToolchainError("Init 生命周期回执必须是对象")
                if event.get("event") == "ready" and not ready and not draining:
                    ready = True
                    try:
                        if not update_journal.pending(target.layout):
                            _update_last_good(target)
                        (target.layout.root / ".kernel-recovery.json").unlink(missing_ok=True)
                    except OSError:
                        logger.warning("无法记录成功安装代", exc_info=True)
                    if on_details is not None:
                        on_details({**event, "control_socket": endpoint})
                    if on_ready is not None:
                        on_ready()
                if event.get("event") in {"failed", "stopped"}:
                    terminal = event
                    draining = True
                    deadline = loop.time() + 12
            code = await asyncio.wait_for(process.wait(), timeout=5)
        if (
            code != 0
            or terminal is None
            or terminal["event"] != "stopped"
            or (terminal.get("service_count") != 0 or terminal.get("kernel_exit_code") != 0)
        ):
            diagnostic = terminal.get("error") if terminal is not None else None
            raise ToolchainError(f"Init 未确认正常关闭: {diagnostic or code}")
        return 0
    except OSError, ValueError, TimeoutError, ToolchainError:
        if process is not None:
            await _finish(process)
        if (
            rollback
            and not ready
            and not stop.is_set()
            and not update_journal.pending(target.layout)
        ):
            _rollback_unready(target)
        raise
    finally:
        for task in watchers:
            task.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)
        if process is not None:
            await _finish(process)
        leases.close()
        for signum in signals:
            if windows:
                signal.signal(signum, previous_handlers[signum])
            else:
                loop.remove_signal_handler(signum)
