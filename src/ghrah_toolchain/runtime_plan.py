# SPDX-License-Identifier: Apache-2.0
"""将已核验交付物投影为可重定位的 Init 运行描述。"""

import json
import platform
from pathlib import Path
from zipfile import ZipFile

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from packaging.specifiers import SpecifierSet
from packaging.tags import sys_tags
from packaging.utils import parse_wheel_filename
from packaging.version import Version

from ghrah_toolchain.distribution import Distribution
from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.init_artifact import locked_init
from ghrah_toolchain.manifest import _load
from ghrah_toolchain.native_artifact import host_target


def _artifact(distribution: Distribution, component: str, artifact: str) -> Path:
    directory, record = distribution.deliveries[component]
    return directory / record["artifacts"][artifact]["path"]


def _wheel(
    path: Path, module: str, *, bootstrap: str | None = None, init_script: bool = False
) -> None:
    name, _, _, tags = parse_wheel_filename(path.name)
    if bootstrap is not None and name != bootstrap:
        raise BuildError(f"{path.name}: 引导制品需要 {bootstrap} wheel")
    if tags.isdisjoint(sys_tags()):
        raise BuildError(f"{path.name}: wheel 与当前构建目标的 Python/ABI 不兼容")
    base = module.replace(".", "/")
    with ZipFile(path) as wheel:
        files = set(wheel.namelist())
        if not files.intersection({f"{base}.py", f"{base}/__main__.py"}):
            raise BuildError(f"{path.name}: 缺少可启动模块 {module}")
        if init_script:
            entry_points = next(
                (f for f in files if f.endswith(".dist-info/entry_points.txt")), None
            )
            if entry_points is None or not any(
                line.partition("=")[0].strip() == "ghrah-init"
                and line.partition("=")[2].strip() == f"{module}.__main__:main"
                for line in wheel.read(entry_points).decode().splitlines()
            ):
                raise BuildError(f"{path.name}: 缺少 ghrah-init 启动入口")


def _check_config_schema(path: Path) -> None:
    try:
        schema = json.loads(path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
    except (ValueError, OSError, SchemaError) as exc:
        raise BuildError(f"{path.name}: 无效的服务配置 Schema") from exc
    pending = [schema]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if any(
                key in value and not value[key].startswith("#") for key in ("$ref", "$dynamicRef")
            ):
                raise BuildError(f"{path.name}: 服务配置 Schema 仅支持文档内引用")
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)


def _service_plan(distribution: Distribution, key: str, root: Path) -> dict:
    choice = distribution.instances[key]
    definition = distribution.definitions[key]
    label = f"{distribution.path}:services.{key}"
    if definition.get("restart", {}).get("policy") == "on-failure":
        raise BuildError(f"{label}.restart: 目标 Init 尚未提供 on-failure 恢复")
    if "start_timeout_ms" in definition.get("lifecycle", {}):
        raise BuildError(f"{label}.lifecycle.start_timeout_ms: 目标 Init 尚未提供服务启动期限")
    entry = dict(definition["entry"])
    component = choice["component"]
    entry_file = _artifact(distribution, component, entry.pop("artifact"))
    if entry["type"] == "python-module":
        _wheel(entry_file, entry["module"])
    if entry["type"] == "node-script":
        raise BuildError(f"{label}.entry: 目标尚未锁定 Node 解释器")
    entry["path"] = entry_file.relative_to(root).as_posix()
    projections = []
    for name, projection in sorted(distribution.data.get("projections", {}).get(key, {}).items()):
        projection = dict(projection)
        if projection["kind"] == "artifact":
            base = _artifact(distribution, projection.pop("component"), projection.pop("artifact"))
            subpath = projection.pop("path", None)
            if subpath is not None:
                path = base / subpath
                if not base.is_dir() or not path.resolve().is_relative_to(base.resolve()):
                    raise BuildError(f"{label}.projections.{name}: 路径超出目录制品")
            else:
                path = base
            if not path.exists():
                raise BuildError(f"{label}.projections.{name}: 交付物路径不存在")
            projection.update(kind="release-path", path=path.relative_to(root).as_posix())
        projections.append({**projection, "source": f"projections.{key}.{name}"})
    for slot, source in sorted(choice.get("imports", {}).items()):
        if pointer := definition["imports"][slot].get("mount_setting"):
            target = source["service"]
            path = distribution.services[target]["bindings"][source["binding"]]["path"]
            resource = distribution.definitions[target]["exports"][source["export"]].get(
                "resource", "/"
            )
            if resource != "/":
                path = path.rstrip("/") + resource
            projections.append(
                {"to": pointer, "kind": "literal", "value": path, "source": f"imports.{key}.{slot}"}
            )
    configuration = {}
    for field, artifact in definition.get("config", {}).items():
        path = _artifact(distribution, component, artifact)
        if not path.is_file():
            raise BuildError(f"{label}.config.{field}: 需要文件制品")
        if field == "schema_artifact":
            _check_config_schema(path)
        elif field == "defaults_artifact":
            _load(path)
        configuration[field] = path.relative_to(root).as_posix()
    return {
        "definition": {
            "component": component,
            "id": definition["id"],
            "path": distribution.definition_paths[key].relative_to(root).as_posix(),
        },
        "provider": definition["provider"],
        "kind": definition["service_kind"],
        "entry": entry,
        "schemes": definition["schemes"],
        "bindings": {
            name: {"scope": "system", "namespace": "system", **value}
            for name, value in choice.get("bindings", {}).items()
        },
        "dependencies": choice.get("dependencies", {}),
        "imports": choice.get("imports", {}),
        "settings": distribution.data.get("settings", {}).get(key, {}),
        "configuration": configuration,
        "projections": sorted(projections, key=lambda item: item["to"]),
        **(
            {"python_caller_ipc": choice["python_caller_ipc"]}
            if "python_caller_ipc" in choice
            else {}
        ),
    }


def assemble_runtime_plan(
    distribution: Distribution, root: Path, commit: str, digests: dict[str, str]
) -> dict:
    """核对目标可用能力并输出只包含代内路径的运行描述。"""
    data = distribution.data
    if data.get("integrations", {}).get("observer"):
        raise BuildError("integrations.observer: 目标 Init 尚未提供 publish_ui 和恢复登记")
    system = dict(data["system"])
    if names := system.get("names"):
        actions = distribution.definitions[names]["schemes"]["ns"]["actions"]
        legacy = {"bind", "unbind", "inspect"}
        if set(actions) not in (legacy, legacy | {"replace_bindings", "binding_result"}):
            raise BuildError("system.names: 命名契约缺少完整的发布或对账动作")
    python = platform.python_version()
    if Version(python) not in SpecifierSet(system.get("python_version", ">=3.15,<3.16")):
        raise BuildError(f"system.python_version: 当前构建目标 Python {python} 不符合声明")
    system["python"] = python
    for role in ("init", "kernel"):
        reference = system[role]
        path = _artifact(distribution, reference["component"], reference["artifact"])
        system[role] = path.relative_to(root).as_posix()
    selected_wheels = {}
    for component, (directory, record) in distribution.deliveries.items():
        for artifact in record["artifacts"].values():
            if artifact["kind"] != "package" or artifact.get("format") != "wheel":
                continue
            path = directory / artifact["path"]
            wheel, _, _, tags = parse_wheel_filename(path.name)
            if wheel in selected_wheels or tags.isdisjoint(sys_tags()):
                raise BuildError(
                    f"components.{component}: Python wheel 重复或目标不兼容: {path.name}"
                )
            selected_wheels[wheel] = path.relative_to(root).as_posix()
    try:
        name, module = locked_init(system["init"], selected_wheels)
    except ValueError as exc:
        raise BuildError(str(exc)) from exc
    _wheel(root / system["init"], module, bootstrap=name, init_script=True)
    _wheel(root / system["kernel"], "ghrah_kernel", bootstrap="ghrah-kernel")
    return {
        "kind": "runtime-plan",
        "schema": 1,
        "id": data["id"],
        "version": data["version"],
        "source_commit": commit,
        "target": host_target(),
        "system": system,
        "components": {
            name: {
                "manifest": (directory / "manifest.json").relative_to(root).as_posix(),
                "sha256": digests[name],
            }
            for name, (directory, _) in distribution.deliveries.items()
        },
        "wheels": selected_wheels,
        "boot": sorted(data["boot"]["enabled"]),
        "services": {key: _service_plan(distribution, key, root) for key in distribution.services},
        "templates": {
            key: _service_plan(distribution, key, root) for key in distribution.templates
        },
        "access": distribution.access(),
        **({"project_agents": data["project_agents"]} if "project_agents" in data else {}),
    }
