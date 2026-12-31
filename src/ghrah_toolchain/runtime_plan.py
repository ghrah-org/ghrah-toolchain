# SPDX-License-Identifier: Apache-2.0
"""将已核验交付物投影为可重定位的 Init 运行描述。"""

import json
import platform
from pathlib import Path
from zipfile import ZipFile

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from mei.settings_modules import HOST, SETTING, settings_modules
from packaging.specifiers import SpecifierSet
from packaging.tags import sys_tags
from packaging.utils import parse_wheel_filename
from packaging.version import Version

from ghrah_toolchain.distribution import Distribution
from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.init_artifact import MANAGER, MANAGER_MODULE, validate_manager
from ghrah_toolchain.manifest import _load
from ghrah_toolchain.native_artifact import host_target
from ghrah_toolchain.service import resolve_entry, verify_contract, verify_manager_contract


def _artifact(distribution: Distribution, component: str, artifact: str) -> Path:
    directory, record = distribution.deliveries[component]
    return directory / record["artifacts"][artifact]["path"]


def _wheel(path: Path, module: str, *, bootstrap: str | None = None) -> None:
    name, _, _, tags = parse_wheel_filename(path.name)
    if bootstrap is not None and name != bootstrap:
        raise BuildError(f"{path.name}: 引导制品需要 {bootstrap} wheel")
    if tags.isdisjoint(sys_tags()):
        raise BuildError(f"{path.name}: wheel 与当前构建目标的 Python/ABI 不兼容")
    base = module.replace(".", "/")
    with ZipFile(path) as wheel:
        if not set(wheel.namelist()).intersection({f"{base}.py", f"{base}/__main__.py"}):
            raise BuildError(f"{path.name}: 缺少可启动模块 {module}")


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
    entry = resolve_entry(definition)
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
        **{field: definition[field] for field in ("lifecycle", "restart") if field in definition},
        **distribution.runtime_options(key),
    }


def _observer_plan(distribution: Distribution, root: Path) -> dict:
    publications = {}
    for publisher, choice in sorted(
        distribution.data.get("integrations", {}).get("observer", {}).items()
    ):
        feature = distribution.definitions[publisher]["observer"][choice["feature"]]
        assets = _artifact(
            distribution, choice["assets"]["component"], choice["assets"]["artifact"]
        )
        asset = assets / feature["module"]
        if not assets.is_dir() or not asset.is_file() or asset.resolve().parent != assets.resolve():
            raise BuildError(f"{publisher}: 核定 Observer 资源不存在或越界：{feature['module']}")
        descriptor = {
            "component": publisher,
            "node": feature["node"],
            "module": feature["module"],
            "slots": feature.get("slots", []),
            "routes": [route for _, route in sorted(feature.get("routes", {}).items())],
        }
        if "binding" in choice:
            mount = distribution.services[publisher]["bindings"][choice["binding"]]["path"]
            resource = feature.get("resource", "/")
            descriptor["target"] = mount if resource == "/" else mount.rstrip("/") + resource
        publications[publisher] = {
            "target": choice["target"],
            "binding": choice["register_binding"],
            "assets": assets.relative_to(root).as_posix(),
            "descriptor": descriptor,
            **({"placement": choice["placement"]} if "placement" in choice else {}),
        }
    # 使用 mei 的同一规则复读交付物，避免核验后替换描述或丢失子视图。
    selected = distribution.data.get("integrations", {}).get("observer", {})
    catalog = settings_modules(selected, distribution.definitions, distribution.deliveries)
    if catalog != distribution.settings_catalog:
        raise BuildError("设置模块目录在装配前发生变化")
    if catalog is not None:
        mounted = {
            (key, item["placement"]["slot"])
            for key, item in publications.items()
            if item.get("placement", {}).get("parent") == HOST
        }
        if mounted != {(row["provider"], row["slot"]) for row in catalog}:
            raise BuildError("设置模块与挂载集合不一致")
    return publications


def _startup_budget(services: dict) -> int:
    # Init 逐个启动服务。覆盖可把任一普通服务选入开机图，因此按许可目录计算上界。
    budget = 30_000
    for service in services.values():
        lifecycle = service.get("lifecycle", {})
        restart = service.get("restart", {})
        timeout = lifecycle.get("start_timeout_ms", 30_000)
        attempts = restart.get("max_attempts", 3) if restart.get("policy") == "on-failure" else 0
        budget += (attempts + 1) * (timeout + 12_000)
        budget += attempts * restart.get("delay_ms", 1000)
    return budget


def assemble_runtime_plan(
    distribution: Distribution,
    root: Path,
    commit: str,
    digests: dict[str, str],
    *,
    packages: dict | None = None,
) -> dict:
    """核对目标可用能力并输出只包含代内路径的运行描述。"""
    verify_contract()
    data = distribution.data
    system = distribution.system_plan()
    if names := system.get("names"):
        actions = distribution.definitions[names]["schemes"]["ns"]["actions"]
        legacy = {"bind", "unbind", "inspect"}
        if set(actions) not in (legacy, legacy | {"replace_bindings", "binding_result"}):
            raise BuildError("system.names: 命名契约缺少完整的发布或对账动作")
    python = platform.python_version()
    if Version(python) not in SpecifierSet(system.get("python_version", ">=3.15,<3.16")):
        raise BuildError(f"system.python_version: 当前构建目标 Python {python} 不符合声明")
    system["python"] = python
    reference = system["kernel"]
    system["kernel"] = (
        _artifact(distribution, reference["component"], reference["artifact"])
        .relative_to(root)
        .as_posix()
    )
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
        system["manager"] = selected_wheels[MANAGER]
        validate_manager(system["manager"], selected_wheels, packaged=packages is not None)
    except (KeyError, ValueError) as exc:
        raise BuildError(f"无法选择正式服务管理器引导制品：{exc}") from exc
    _wheel(root / system["manager"], MANAGER_MODULE, bootstrap=MANAGER)
    verify_manager_contract(
        root / system["manager"],
        require_current=(
            data["schema"] == 4
            or any(d["schema"] == 2 for d in distribution.definitions.values())
            or any(r.get("component_schema") == 4 for _, r in distribution.deliveries.values())
        ),
    )
    native = distribution.native_kernel
    if native:
        if packages is None or "ghrah-kernel" not in selected_wheels:
            raise BuildError("原生内核只能从包布局选择，且须保留 Python SDK")
    else:
        _wheel(root / system["kernel"], "ghrah_kernel", bootstrap="ghrah-kernel")
    services = {key: _service_plan(distribution, key, root) for key in distribution.services}
    templates = {key: _service_plan(distribution, key, root) for key in distribution.templates}
    publications = _observer_plan(distribution, root)
    if distribution.settings_catalog is not None:
        services[HOST]["settings"] = {
            **services[HOST]["settings"],
            SETTING: distribution.settings_catalog,
        }
    recovery = any(
        {"lifecycle", "restart"} & service.keys() for service in (services | templates).values()
    )
    if recovery or publications:
        with ZipFile(root / system["manager"]) as wheel:
            files = set(wheel.namelist())
        if recovery and f"{MANAGER_MODULE}/recovery.py" not in files:
            raise BuildError("引导 wheel 缺少服务启动期限和自动恢复能力")
        if publications and f"{MANAGER_MODULE}/observer_publication.py" not in files:
            raise BuildError("引导 wheel 缺少 Observer 登记和恢复能力")
        system["startup_timeout_ms"] = _startup_budget(services)
    return {
        "kind": "runtime-plan",
        "schema": 4 if native else 3 if packages is not None else 2,
        "id": data["id"],
        "version": data["version"],
        "source_commit": commit,
        "target": host_target(),
        "system": system,
        **(
            {"packages": packages}
            if packages is not None
            else {
                "components": {
                    name: {
                        "manifest": (directory / "manifest.json").relative_to(root).as_posix(),
                        "sha256": digests[name],
                    }
                    for name, (directory, _) in distribution.deliveries.items()
                }
            }
        ),
        "wheels": selected_wheels,
        "boot": sorted(data["boot"]["enabled"]),
        "services": services,
        "templates": templates,
        "access": distribution.access(),
        **({"observer_publications": publications} if publications else {}),
        **({"project_agents": data["project_agents"]} if "project_agents" in data else {}),
    }
