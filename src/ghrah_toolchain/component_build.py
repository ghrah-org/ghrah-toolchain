# SPDX-License-Identifier: Apache-2.0
"""按组件计划执行构建，并原子交付可独立校验的产物目录。"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath, PureWindowsPath

from packaging.specifiers import SpecifierSet
from packaging.utils import InvalidWheelFilename, parse_wheel_filename

from ghrah_toolchain.build import _archive_source, _sha256_file, normalize_commit
from ghrah_toolchain.component import (
    Component,
    check_delivery_spelling,
    delivery_path,
    load_component,
    relative_path,
)
from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.manifest import ManifestError, _within
from ghrah_toolchain.native_artifact import host_target, target_parts, verify_native
from ghrah_toolchain.process import pnpm_command, run_command
from ghrah_toolchain.service import check_service_artifacts, load_service
from ghrah_toolchain.wheel_artifact import verify_wheel

_TOOL_VERSION = re.compile(r"(?<![\w.])v?(\d+(?:\.\d+)+(?:[a-z]+\d+)?)")
SOURCE_EPOCH = 315532800


def _tool_versions(
    task: dict, cwd: Path, *, preflight: bool = False, environment: dict | None = None
) -> dict[str, str | None]:
    tools = dict(task.get("tools", {}))
    backend = task["backend"]
    if backend in {"uv", "pnpm"}:
        tools.setdefault(backend, "")
    if backend == "pnpm":
        tools.setdefault("node", "")
    if preflight and backend == "command" and "/" not in task["argv"][0]:
        tools.setdefault(task["argv"][0], "")
    versions = {}
    failures = []
    for tool, constraint in sorted(tools.items()):
        if not shutil.which(tool):
            failures.append(f"缺少工具 {tool}")
            continue
        if preflight and not constraint and tool not in {"uv", "pnpm", "node"}:
            versions[tool] = None
            continue
        prefix = pnpm_command() if tool == "pnpm" else [tool]
        result = run_command([*prefix, "--version"], cwd=cwd, check=False, env=environment)
        output = result.stdout or result.stderr
        match = _TOOL_VERSION.search(output) if not result.returncode else None
        version = match[1] if match else None
        if preflight and version is None:
            failures.append(f"工具 {tool} 版本探测失败，要求 {constraint or '可探测版本'}")
        elif constraint and (version is None or not SpecifierSet(constraint).contains(version)):
            failures.append(f"工具 {tool} 要求 {constraint}，检测到 {version or '未知版本'}")
        versions[tool] = version
    if failures:
        raise BuildError("\n".join(failures))
    return versions


def _local_program(task: dict, cwd: Path, root: Path | None = None) -> str | None:
    if task["backend"] != "command":
        return None
    program = task["argv"][0]
    path = Path(program)
    if path.is_absolute() or ("/" not in program and "\\" not in program):
        return None
    found = shutil.which(str(cwd / path))
    if not found:
        raise BuildError(f"缺少可执行脚本 {program}")
    if root is not None and not Path(found).resolve().is_relative_to(root):
        raise BuildError(f"可执行脚本路径越界: {program}")
    return found


def _task_command(task: dict, output: Path | None = None, program: str | None = None) -> list[str]:
    backend, phase = task["backend"], task["phase"]
    if backend == "command":
        return [program, *task["argv"][1:]] if program else task["argv"]
    if backend == "uv":
        if phase == "prepare":
            return ["uv", "sync", "--locked"]
        return [
            "uv",
            "build",
            "--wheel",
            "--out-dir",
            str(output or "dist"),
            "--no-create-gitignore",
        ]
    if phase == "prepare":
        return [*pnpm_command(), "install", "--frozen-lockfile"]
    script = task.get("script", "build" if phase == "build" else "test")
    return [*pnpm_command(), "run", script]


def _execute(component: Component) -> dict:
    tasks = component.data.get("tasks", {})
    completed = {}
    recorded = {}
    recorded_versions = {}
    for name in component.order:
        task = tasks[name]
        cwd = _within(component.root, task.get("cwd", "."), directory=True)
        command = _task_command(task)
        dependencies = sorted({completed[dep] for dep in task.get("depends_on", [])})
        key = (
            cwd,
            task["phase"],
            task["backend"],
            tuple(command),
            tuple(sorted(task.get("tools", {}).items())),
            tuple(dependencies),
        )
        if key in recorded:
            completed[name] = recorded[key]
            continue
        try:
            versions = _tool_versions(task, cwd)
            run_command(_task_command(task, program=_local_program(task, cwd)), cwd=cwd)
        except (BuildError, OSError) as exc:
            raise BuildError(f"tasks.{name} ({task['phase']}): {exc}") from exc
        completed[name] = recorded[key] = name
        recorded_versions[name] = versions
    return {
        name: {"executed_as": first, "tools": recorded_versions[first]}
        for name, first in completed.items()
    }


def prepare_tasks(
    component: Component, *, environment: dict | None = None
) -> tuple[dict, dict, dict]:
    """解析并预检组件的程序与工具版本。"""
    tasks = component.data.get("tasks", {})
    cwds = {
        name: _within(component.root, tasks[name].get("cwd", "."), directory=True)
        for name in component.order
    }
    records = {}
    programs = {}
    failures = []
    for name, cwd in cwds.items():
        try:
            programs[name] = _local_program(tasks[name], cwd, component.root)
            records[name] = {
                "executed_as": name,
                "tools": _tool_versions(tasks[name], cwd, preflight=True, environment=environment),
            }
        except (BuildError, OSError) as exc:
            failures.append(f"tasks.{name}: {exc}")
    if failures:
        raise BuildError("\n".join(failures))
    return cwds, programs, records


def _execute_isolated(
    component: Component,
    outputs: Path,
    inputs: Path,
    prepared: tuple,
    environment: dict,
    python: str | None,
) -> dict:
    tasks = component.data.get("tasks", {})
    cwds, programs, records = prepared
    for name, cwd in cwds.items():
        task = tasks[name]
        output = outputs / name
        try:
            output.mkdir(parents=True)
            command = _task_command(task, output, programs[name])
            constraints = component.data.get("build", {}).get("uv_constraints")
            if task["backend"] == "uv":
                interpreter = python
                if constraints and task["phase"] == "build":
                    command.extend(("--build-constraints", str(component.root / constraints)))
                    interpreter = python or sys.executable
                if interpreter is not None:
                    command.extend(("--python", interpreter))
            run_command(
                command,
                cwd=cwd,
                env={
                    **environment,
                    "GHRAH_BUILD_OUTPUT": str(output),
                    "GHRAH_BUILD_INPUTS": str(inputs),
                },
            )
        except (BuildError, OSError) as exc:
            raise BuildError(f"tasks.{name} ({task['phase']}): {exc}") from exc
    return records


def _inventory(
    path: Path, root: Path, *, digest: bool = True, portable: bool = False
) -> list[dict]:
    """记录普通文件及内部相对链接，验证每一项都属于该目录。"""
    paths = [path]
    if not path.is_symlink() and path.is_dir():
        for parent, directories, filenames in path.walk():
            paths.extend(parent / name for name in (*directories, *filenames))
    records = []
    spellings: dict[PureWindowsPath, PurePosixPath] = {}
    for entry in sorted(paths):
        rel = entry.relative_to(root).as_posix()
        if portable and entry != root:
            check_delivery_spelling(delivery_path(rel, "交付路径"), spellings)
        try:
            resolved = entry.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise BuildError(f"无效制品路径 {entry}: {exc}") from exc
        if not resolved.is_relative_to(root):
            raise BuildError(f"制品路径越界: {entry}")
        if entry.is_symlink():
            target = os.readlink(entry)
            if Path(target).is_absolute() or Path(target).drive:
                raise BuildError(f"制品符号链接必须为相对路径: {entry}")
            records.append({"path": rel, "link": target})
        elif entry.is_file():
            record = {"path": rel, "mode": stat.S_IMODE(entry.stat().st_mode)}
            if digest:
                record["sha256"] = _sha256_file(entry)
            records.append(record)
        elif not entry.is_dir():
            raise BuildError(f"不支持的制品文件类型: {entry}")
    return records


def _source(component: Component, spec: dict, outputs: Path | None) -> tuple[Path, Path]:
    base = component.root
    boundary = component.root
    if "task" in spec:
        if outputs is not None:
            base = boundary = outputs / spec["task"]
            if base.resolve() != base:
                raise BuildError(f"任务输出目录已被替换: {spec['task']}")
        else:
            task = component.data["tasks"][spec["task"]]
            base = _within(base, task.get("cwd", "."), directory=True)
    matches = sorted(base.glob(spec["path"]))
    if len(matches) != 1:
        raise BuildError(f"来源 {spec['path']!r} 必须匹配一个文件或目录，实际有 {len(matches)} 项")
    return matches[0], boundary


def _wheel_version(path: Path) -> str:
    try:
        _, version, _, _ = parse_wheel_filename(path.name)
    except InvalidWheelFilename as exc:
        raise BuildError(f"无效 wheel {path}: {exc}") from exc
    return str(version)


def _collect(component: Component, out: Path, target: str, outputs: Path | None) -> dict:
    artifacts = {}
    portable = component.data["schema"] == 3
    destinations: list[PureWindowsPath | Path] = [
        PureWindowsPath("manifest.json") if portable else Path("manifest.json")
    ]
    spellings: dict[PureWindowsPath, PurePosixPath] = {}
    for name, spec in sorted(component.data["artifacts"].items()):
        try:
            source, boundary = _source(component, spec, outputs)
            _inventory(source, boundary, digest=False)
            if spec["kind"] != "assets" and not source.is_file():
                raise BuildError(f"{spec['kind']} 需要普通文件或指向文件的链接: {source}")
            if "target" in spec and target_parts(spec["target"]) != target_parts(target):
                raise BuildError(f"制品目标要求 {spec['target']}，当前为 {target}")
            relative = spec.get("destination", f"artifacts/{name}/{source.name}")
            dest = out / relative
            if portable:
                portable_path = delivery_path(relative, "交付路径")
                check_delivery_spelling(portable_path, spellings)
                key = PureWindowsPath(portable_path)
            else:
                key = Path(relative)
            if any(
                key.is_relative_to(other) or other.is_relative_to(key) for other in destinations
            ):
                raise BuildError(f"交付路径重叠: {dest.relative_to(out)}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir() and not source.is_symlink():
                shutil.copytree(source, dest, symlinks=True)
            else:
                shutil.copy2(source, dest, follow_symlinks=False)
            artifacts[name] = {
                **spec,
                "source": source.relative_to(boundary).as_posix(),
                "path": dest.relative_to(out).as_posix(),
            }
            destinations.append(key)
        except (BuildError, ManifestError, OSError) as exc:
            raise BuildError(f"artifacts.{name}: {exc}") from exc
    for name, record in artifacts.items():
        dest = out / record["path"]
        try:
            record["files"] = _inventory(dest, out)
            if record["kind"] == "package" and record["format"] == "wheel":
                record["version"] = _wheel_version(dest)
        except (BuildError, OSError) as exc:
            raise BuildError(f"artifacts.{name}: {exc}") from exc
    return artifacts


def _check_service_files(providers: dict, artifacts: dict, out: Path) -> None:
    for service, provider in providers.items():
        if "config" in provider:
            config = artifacts[provider["config"]]["path"]
            if not (out / config).is_file():
                raise BuildError(f"providers.{service}.config: 配置制品必须是文件: {config}")


def verify_component_artifacts(out: Path) -> dict:
    """从交付目录复核内容、路径及制品格式。"""
    out = out.resolve()
    manifest_path = out / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise BuildError(f"缺少组件制品记录: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("kind") != "component" or manifest.get("schema") != 1:
        raise BuildError("不支持的组件制品记录")
    artifacts = manifest["artifacts"]
    portable = manifest.get("component_schema") == 3
    declared = {"manifest.json"}
    for name, record in artifacts.items():
        try:
            path = out / relative_path(record["path"], f"artifacts.{name}.path")
            if _inventory(path, out) != record["files"]:
                raise BuildError("制品内容与发布记录不一致")
            kind = record["kind"]
            format_name = record.get("format")
            target = record.get("target", manifest["target"])
            if target_parts(target) != target_parts(manifest["target"]):
                raise BuildError(f"制品目标 {target} 与交付目标 {manifest['target']} 不一致")
            if (
                kind == "executable"
                and os.name != "nt"
                and target_parts(target)[0] != "windows"
                and not os.access(path, os.X_OK)
            ):
                raise BuildError(f"制品没有执行权限: {path}")
            if kind == "package" and format_name == "wheel":
                verify_wheel(path, record.get("version"))
            if portable and kind in {"executable", "library"}:
                verify_native(path, target, kind, record.get("abi"))
            if (
                portable
                and format_name == "node-script"
                and (
                    kind != "assets"
                    or not path.is_file()
                    or path.suffix != ".mjs"
                    or path.resolve().suffix != ".mjs"
                )
            ):
                raise BuildError("Node 服务入口必须是单个 .mjs 文件")
        except (BuildError, ManifestError, OSError) as exc:
            raise BuildError(f"artifacts.{name}: {exc}") from exc
        declared.update(file["path"] for file in record["files"])
    try:
        actual = {file["path"] for file in _inventory(out, out, digest=False, portable=portable)}
    except ManifestError as exc:
        raise BuildError(str(exc)) from exc
    if actual != declared:
        raise BuildError(f"组件交付目录含未声明文件: {', '.join(sorted(actual - declared))}")
    _check_service_files(manifest["providers"], artifacts, out)
    for name, record in artifacts.items():
        if portable and record.get("format") == "ghrah-service":
            path = out / record["path"]
            if not path.is_file():
                raise BuildError(f"artifacts.{name}: 服务定义必须是 TOML 文件")
            check_service_artifacts(load_service(path), artifacts, str(path))
    return manifest


def _build_inputs(
    component: Component, stage: Path, inputs: dict[str, Path], *, normalized: bool
) -> tuple[Path, dict]:
    dependencies = set(component.data.get("build", {}).get("depends_on", []))
    if dependencies != inputs.keys():
        different = ", ".join(sorted(dependencies ^ inputs.keys()))
        raise BuildError(f"build.depends_on: 缺少或多提供组件制品: {different}")
    index = {}
    hashes = {}
    for name, directory in sorted(inputs.items()):
        record = verify_component_artifacts(directory)
        if record["id"] != name or record.get("component_schema") != 3:
            raise BuildError(f"build.depends_on.{name}: 需要同名组件 Schema 3 的交付记录")
        view = stage / "inputs" / name
        shutil.copytree(directory, view, symlinks=True)
        (view / "manifest.json").unlink()
        if normalized:
            for path in (view, *view.rglob("*")):
                if not path.is_symlink():
                    os.utime(path, (SOURCE_EPOCH, SOURCE_EPOCH))
        index[name] = {
            key: str(view / artifact["path"]) for key, artifact in record["artifacts"].items()
        }
        hashes[name] = _sha256_file(directory / "manifest.json")
    path = stage / "build-inputs.json"
    path.write_text(json.dumps(index, sort_keys=True) + "\n", encoding="utf-8")
    path.chmod(0o444)
    return path, hashes


def build_component(
    repo: Path,
    ref: str,
    manifest_path: str,
    out: Path,
    *,
    inputs: dict[str, Path] | None = None,
    python: str | None = None,
) -> dict:
    """从固定 Git 提交构建一个组件，成功后原子发布目录。"""
    rel = relative_path(manifest_path, "组件清单")
    commit = normalize_commit(repo, ref)
    out = out.parent.resolve() / out.name
    if out.exists() or out.is_symlink():
        raise BuildError(f"组件交付目录已存在: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{out.name}-", dir=out.parent) as temporary:
        stage = Path(temporary)
        try:
            source = _archive_source(repo, commit, stage)
        except tarfile.TarError as exc:
            raise BuildError(f"无法安全解包源码 {commit}: {exc}") from exc
        component = load_component(source / rel, root=source)
        environment = None
        if component.data.get("build", {}).get("source_inputs"):
            from ghrah_toolchain.component_cache import build_environment, scope_snapshot

            component, _ = scope_snapshot(component, stage / "scoped")
            environment = build_environment(component)
        return build_snapshot(
            component,
            commit,
            out,
            stage,
            inputs=inputs or {},
            environment=environment,
            python=python,
        )


def build_snapshot(
    component: Component,
    commit: str,
    out: Path,
    stage: Path,
    *,
    inputs: dict[str, Path],
    prepared: tuple | None = None,
    environment: dict | None = None,
    python: str | None = None,
) -> dict:
    """构建调用者独占的源码快照，并验证完整交付目录。"""
    manifest_digest = _sha256_file(component.path)
    target = host_target()
    outputs = stage / "task-outputs" if component.data["schema"] == 3 else None
    dependency_hashes = {}
    if outputs is None:
        tasks = _execute(component)
    else:
        index, dependency_hashes = _build_inputs(
            component, stage, inputs, normalized=environment is not None
        )
        tasks = _execute_isolated(
            component,
            outputs,
            index,
            prepared or prepare_tasks(component, environment=environment),
            dict(os.environ) if environment is None else environment,
            python,
        )
    payload = stage / "output"
    payload.mkdir()
    manifest = {
        "schema": 1,
        "kind": "component",
        "id": component.data["id"],
        "version": component.data["version"],
        "commit": commit,
        "manifest_sha256": manifest_digest,
        "target": target,
        "tasks": tasks,
        "artifacts": _collect(component, payload, target, outputs),
        "providers": component.data.get("providers", {}),
    }
    if outputs is not None:
        manifest["component_schema"] = 3
        manifest["dependency_manifests"] = dependency_hashes
    (payload / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    verify_component_artifacts(payload)
    try:
        payload.rename(out)
    except OSError as exc:
        raise BuildError(f"无法发布组件交付目录 {out}: {exc}") from exc
    return manifest
