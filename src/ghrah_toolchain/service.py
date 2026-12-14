# SPDX-License-Identifier: Apache-2.0
"""离线校验服务定义及其组件制品引用。"""

from pathlib import Path

from packaging.specifiers import InvalidSpecifier, SpecifierSet

from ghrah_toolchain.manifest import ManifestError, _load, _reference, validate_toml

LIFECYCLE = "ghrah.service-lifecycle/v1"
RESERVED_ARGS = {
    "--provider-fd",
    "--caller-fd",
    "--credential",
    "--enrollment",
    "--config-json",
    "--windows-bootstrap",
}


def check_specifier(value: str, label: str) -> None:
    """核对工具版本约束的语法。"""
    try:
        SpecifierSet(value)
    except InvalidSpecifier as exc:
        raise ManifestError(f"{label}: {exc}") from exc


def load_service(path: Path) -> dict:
    """读取服务 Schema 1，检查文件身份、动作声明与本地引用。"""
    data = _load(path)
    validate_toml(data, "service", path, 1)
    if path.name != f"{data['id']}.toml":
        raise ManifestError(f"{path}:id: 服务定义 ID 必须与文件名一致")
    entry = data["entry"]
    for index, argument in enumerate(entry.get("args", [])):
        if argument.split("=", 1)[0] in RESERVED_ARGS:
            raise ManifestError(f"{path}:entry.args.{index}: 受管入口参数由 Kernel 注入")
    if "node_version" in entry:
        check_specifier(entry["node_version"], f"{path}:entry.node_version")

    schemes = data["schemes"]
    lifecycle = set()
    for name, scheme in schemes.items():
        if scheme["contract"] == LIFECYCLE:
            duplicates = lifecycle.intersection(scheme["actions"])
            if duplicates:
                actions = ", ".join(sorted(duplicates))
                raise ManifestError(f"{path}:schemes.{name}.actions: 生命周期动作重复 {actions}")
            lifecycle.update(scheme["actions"])
    for name, export in data.get("exports", {}).items():
        label = f"{path}:exports.{name}"
        scheme = _reference(schemes, export["scheme"], f"{label}.scheme")
        check_actions(export["actions"], scheme["actions"], f"{label}.actions")
    for name, feature in data.get("observer", {}).items():
        label = f"{path}:observer.{name}"
        if "publish_ui" not in lifecycle:
            raise ManifestError(f"{label}: 缺少生命周期动作 publish_ui")
        routes = feature.get("routes", {})
        if routes:
            scheme = _reference(schemes, feature["scheme"], f"{label}.scheme")
            for route_name, route in routes.items():
                actions = route_actions(route)
                route_label = f"{label}.routes.{route_name}"
                if len(actions) != len(set(actions)):
                    raise ManifestError(f"{route_label}: 上传动作须互异")
                check_actions(actions, scheme["actions"], route_label)
    return data


def route_actions(route: dict) -> list[str]:
    """枚举 Observer 路由所需的动作，包括上传步骤。"""
    actions = [route["action"]]
    if upload := route.get("upload"):
        actions.extend(upload[key] for key in ("append", "finish", "abort"))
    return actions


def check_actions(requested: list[str], available: list[str] | set[str], label: str) -> None:
    """拒绝未在目标契约中声明的动作。"""
    missing = set(requested).difference(available)
    if missing:
        raise ManifestError(f"{label}: 未获声明的动作 {', '.join(sorted(missing))}")


def check_service_artifacts(service: dict, artifacts: dict, label: str) -> None:
    """核对入口与配置引用所需的本组件制品格式。"""
    entry = service["entry"]
    kind, format_name = {
        "python-module": ("package", "wheel"),
        "node-script": ("assets", "node-script"),
        "executable": ("executable", None),
    }[entry["type"]]
    check_artifact(artifacts, entry["artifact"], kind, format_name, f"{label}:entry.artifact")
    for key, format_name in (
        ("defaults_artifact", "toml-defaults"),
        ("schema_artifact", "json-schema"),
        ("file_artifact", "config-file"),
    ):
        if reference := service.get("config", {}).get(key):
            check_artifact(artifacts, reference, "assets", format_name, f"{label}:config.{key}")


def check_artifact(
    artifacts: dict, key: str, kind: str, format_name: str | None, label: str
) -> dict:
    """解析制品并核对消费入口要求的类型。"""
    artifact = _reference(artifacts, key, label)
    if artifact["kind"] != kind or (format_name and artifact.get("format") != format_name):
        expected = f"{kind}/{format_name}" if format_name else kind
        raise ManifestError(f"{label}: 制品 {key!r} 必须为 {expected}")
    return artifact
