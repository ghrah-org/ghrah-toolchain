# SPDX-License-Identifier: Apache-2.0
"""校验发行版源文件与离线可读取的组件和服务定义。"""

import json
from pathlib import Path

from ghrah_toolchain.component import Component, load_component, relative_path, source_root
from ghrah_toolchain.errors import RuntimeRefError
from ghrah_toolchain.manifest import ManifestError, _acyclic, _load, _reference, validate_toml
from ghrah_toolchain.repository import RepositorySource
from ghrah_toolchain.service import (
    LIFECYCLE,
    check_actions,
    check_artifact,
    check_service_artifacts,
    check_specifier,
    load_service,
    route_actions,
)

NAMESPACE = "ghrah.namespace/v1"
OBSERVER = "ghrah.observer.registry/v1"
RESERVED_SETTINGS = {
    "service_id",
    "provider",
    "administrator",
    "identities",
    "entry_grants",
    "agent_control",
    "component_config",
    "instance_storage",
    "observer_publication",
    "observer_publications",
}


def _pointer(value: str, label: str) -> tuple[str, ...]:
    parts = tuple(part.replace("~1", "/").replace("~0", "~") for part in value[1:].split("/"))
    if parts[0] in RESERVED_SETTINGS:
        raise ManifestError(f"{label}: 保留字段 {parts[0]}")
    return parts


def _overlaps(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    length = min(len(left), len(right))
    return left[:length] == right[:length]


def _setting_occupies(value: dict, pointer: tuple[str, ...]) -> bool:
    node = value
    for part in pointer:
        if not isinstance(node, dict):
            return True
        if part not in node:
            return False
        node = node[part]
    return True


class Distribution:
    """发行版的离线校验视图，保留必须在构建后解析的引用。"""

    def __init__(
        self,
        path: Path,
        data: dict,
        components: dict[str, Component],
        deliveries: dict[str, tuple[Path, dict]] | None = None,
    ) -> None:
        self.path = path
        self.data = data
        self.components = components
        self.deliveries = deliveries or {}
        self.services = data.get("services", {})
        self.templates = data.get("templates", {})
        self.instances = self.services | self.templates
        self.definitions: dict[str, dict] = {}
        self.definition_paths: dict[str, Path] = {}
        self._boot = set(data["boot"]["enabled"])
        self._dependencies: dict[str, set[str]] = {}

    def metadata(self) -> dict:
        """导出静态声明及仍待从交付物解析的引用。"""
        return {
            **self.data,
            "unresolved_components": sorted(
                self.data["components"].keys() - self.components.keys()
            ),
            "unresolved_service_definitions": sorted(
                self.instances.keys() - self.definitions.keys()
            ),
            "validation": "static",
        }

    def _artifact(
        self, ref: dict, kind: str | None, format_name: str | None, field: str
    ) -> dict | None:
        label = f"{self.path}:{field}"
        name = ref["component"]
        _reference(self.data["components"], name, f"{label}.component")
        component = self.components.get(name)
        if name in self.deliveries:
            directory, record = self.deliveries[name]
        elif component is not None:
            directory, record = component.path, component.data
        else:
            return None
        artifacts = record["artifacts"]
        if kind is None:
            return _reference(artifacts, ref["artifact"], f"{label}.artifact")
        return check_artifact(
            artifacts, ref["artifact"], kind, format_name, f"{label}.artifact（{directory}）"
        )

    def _load_definitions(self) -> None:
        for name, instance in self.instances.items():
            prefix = "services" if name in self.services else "templates"
            label = f"{prefix}.{name}.definition"
            reference = {"component": instance["component"], "artifact": instance["definition"]}
            artifact = self._artifact(reference, "assets", "ghrah-service", label)
            if artifact is None:
                continue
            if instance["component"] in self.deliveries:
                root, record = self.deliveries[instance["component"]]
                matches = [root / artifact["path"]]
            else:
                if "task" in artifact:
                    continue
                component = self.components[instance["component"]]
                root, record = component.root, component.data
                matches = sorted(root.glob(artifact["path"]))
            if len(matches) != 1 or not matches[0].is_file():
                raise ManifestError(f"{self.path}:{label}: {root} 须提供单个服务 TOML")
            path = matches[0].resolve()
            if not path.is_relative_to(root):
                raise ManifestError(f"{self.path}:{label}: 服务定义路径越界 {matches[0]}")
            definition = load_service(matches[0])
            check_service_artifacts(definition, record["artifacts"], str(matches[0]))
            self.definitions[name] = definition
            self.definition_paths[name] = matches[0]

    def _check_graph(self) -> None:
        self._dependencies = {}
        bindings = set()
        for name, instance in self.instances.items():
            label = f"{self.path}:{'services' if name in self.services else 'templates'}.{name}"
            definition = self.definitions.get(name)
            slots = instance.get("dependencies", {})
            self._dependencies[name] = set(slots.values())
            for slot, target in slots.items():
                _reference(self.services, target, f"{label}.dependencies.{slot}")
            if definition is not None:
                deps = definition.get("dependencies", {})
                if slots.keys() != deps.keys():
                    raise ManifestError(
                        f"{label}.dependencies: 槽位须与 {self.definition_paths[name]} 一致"
                    )
                for slot, target in slots.items():
                    constraint = deps[slot]
                    if (
                        "component" in constraint
                        and constraint["component"] != self.instances[target]["component"]
                    ) or (
                        "definition" in constraint
                        and target in self.definitions
                        and constraint["definition"] != self.definitions[target]["id"]
                    ):
                        raise ManifestError(
                            f"{label}.dependencies.{slot}: 目标 {target!r} 与定义约束不符"
                        )
                if (
                    "python_caller_ipc" in instance
                    and definition["entry"]["type"] != "python-module"
                ):
                    raise ManifestError(f"{label}.python_caller_ipc: 仅支持 python-module")
            for binding_id, binding in instance.get("bindings", {}).items():
                field = f"{label}.bindings.{binding_id}"
                if definition is not None:
                    _reference(definition["schemes"], binding["scheme"], f"{field}.scheme")
                key = (binding.get("scope", "system"), binding["path"])
                if key in bindings:
                    raise ManifestError(f"{field}.path: 重复命名路径 {binding['path']!r}")
                bindings.add(key)
        _acyclic(
            {name: self._dependencies[name] for name in self.services}, f"{self.path}:services"
        )
        for name in sorted(self._boot):
            _reference(self.services, name, f"{self.path}:boot.enabled")
            if missing := self._dependencies[name] - self._boot:
                raise ManifestError(
                    f"{self.path}:boot.enabled: {name} 缺少硬依赖 {', '.join(sorted(missing))}"
                )

    def _check_bootstrap(self) -> None:
        system = self.data["system"]
        self._artifact(system["kernel"], "package", "wheel", "system.kernel")
        name = "ghrah-service-manager"
        _reference(self.data["components"], name, f"{self.path}:components")
        source = self.deliveries.get(name)
        record = (
            source[1] if source else self.components[name].data if name in self.components else None
        )
        if (
            record is not None
            and sum(
                spec["kind"] == "package" and spec.get("format") == "wheel"
                for spec in record["artifacts"].values()
            )
            != 1
        ):
            raise ManifestError(f"{self.path}:components.{name}: 须提供唯一引导 wheel")
        check_specifier(
            system.get("python_version", ">=3.15,<3.16"), f"{self.path}:system.python_version"
        )
        name = system.get("names")
        policy = self.data.get("project_agents")
        if (policy is not None) != bool(self.templates):
            raise ManifestError(
                f"{self.path}:project_agents: 动态模板必须与 Project Agent 策略一同声明"
            )
        if not self.instances:
            if name is not None:
                raise ManifestError(f"{self.path}:system.names: 空服务图不能指定命名根")
            return
        if name not in self._boot or self._dependencies.get(name):
            raise ManifestError(f"{self.path}:system.names: 必须是开机集合中无硬依赖的普通服务")
        if name in self.definitions:
            definition = self.definitions[name]
            ns = definition["schemes"].get("ns", {})
            entry = definition["entry"]
            if (
                definition["provider"] != "namespace"
                or definition["service_kind"] != "namespace"
                or entry.get("module") != "ghrah_kernel.integration.entry"
                or ns.get("contract") != NAMESPACE
                or self.services[name]["component"] != system["kernel"]["component"]
                or entry["artifact"] != system["kernel"]["artifact"]
            ):
                raise ManifestError(
                    f"{self.path}:system.names: {self.definition_paths[name]} 不符合命名根契约"
                )
            check_actions(
                ["bind", "unbind", "inspect"], ns["actions"], f"{self.path}:system.names:ns.actions"
            )
            if definition.get("restart", {}).get("policy") == "on-failure":
                raise ManifestError(f"{self.path}:system.names: 命名根不接受单服务自动重启")
        for other, definition in self.definitions.items():
            if other != name and (
                definition["service_kind"] == "namespace"
                or any(scheme["contract"] == NAMESPACE for scheme in definition["schemes"].values())
            ):
                raise ManifestError(
                    f"{self.path}:system.names: {self.definition_paths[other]} 声明了额外命名根"
                )
        for template in self.templates.keys() & self.definitions.keys():
            if self.definitions[template].get("restart", {}).get("policy") == "on-failure":
                raise ManifestError(
                    f"{self.path}:templates.{template}: 动态模板不接受单服务自动重启"
                )
        if policy is not None:
            if policy["subject"] not in self._boot or self.templates.keys() != {policy["template"]}:
                raise ManifestError(f"{self.path}:project_agents: 需要开机 Subject 和唯一模板")
            for key, action in (
                (policy["subject"], "check_agent_start"),
                (policy["template"], "ready"),
            ):
                if key in self.definitions and not any(
                    s["contract"] == LIFECYCLE and action in s["actions"]
                    for s in self.definitions[key]["schemes"].values()
                ):
                    raise ManifestError(
                        f"{self.path}:project_agents: {self.definition_paths[key]} 缺少 {action}"
                    )
            relative_path(policy.get("data_dir", "init"), f"{self.path}:project_agents.data_dir")

    def _check_imports(self) -> None:
        for key, instance in self.instances.items():
            declared = instance.get("imports", {})
            definition = self.definitions.get(key)
            imports = definition.get("imports", {}) if definition is not None else {}
            label = f"{self.path}:{key}.imports"
            if definition is not None:
                required = {name for name, spec in imports.items() if spec.get("required", True)}
                if not required <= declared.keys() <= imports.keys():
                    raise ManifestError(f"{label}: 槽位须与 {self.definition_paths[key]} 一致")
            for slot, source in declared.items():
                field = f"{label}.{slot}"
                target = source["service"]
                service = _reference(self.services, target, f"{field}.service")
                binding = _reference(
                    service.get("bindings", {}), source["binding"], f"{field}.binding"
                )
                if target not in self.definitions:
                    continue
                offered = self.definitions[target]
                label_with_target = f"{field}（{self.definition_paths[target]}）"
                export = _reference(
                    offered.get("exports", {}), source["export"], f"{label_with_target}.export"
                )
                if binding["scheme"] != export["scheme"]:
                    raise ManifestError(f"{label_with_target}: 命名绑定和导出须指向同一 Scheme")
                if definition is not None:
                    scheme = offered["schemes"][export["scheme"]]
                    if imports[slot]["contract"] != scheme["contract"]:
                        raise ManifestError(f"{label_with_target}: 导入与导出契约不一致")
                    check_actions(imports[slot]["actions"], export["actions"], label_with_target)
                    for action in imports[slot]["actions"]:
                        self._grant(key, target, action, export["scheme"], f"imports.{key}.{slot}")

    def _grant(self, caller: str, target: str, action: str, scheme: str, source: str) -> None:
        self._automatic_access.setdefault((caller, target, action), {}).setdefault(
            scheme, set()
        ).add(source)

    def _requires(self, key: str, target: str) -> bool:
        pending = list(self._dependencies[key])
        visited = set()
        while pending:
            current = pending.pop()
            if current == target:
                return True
            if current not in visited:
                visited.add(current)
                pending.extend(self._dependencies[current])
        return False

    def _check_observer(self) -> None:
        selected = self.data.get("integrations", {}).get("observer", {})
        placements: dict[str, set[str]] = {name: set() for name in selected}
        slots: set[tuple[str, str]] = set()
        nodes: set[tuple[str, str]] = set()
        routes: set[tuple[str, str, str]] = set()
        for publisher, integration in selected.items():
            label = f"{self.path}:integrations.observer.{publisher}"
            source = _reference(self.services, publisher, label)
            target = integration["target"]
            observer = _reference(self.services, target, f"{label}.target")
            if publisher == target or self._requires(publisher, target):
                raise ManifestError(f"{label}.target: 发布者不能硬依赖登记目标")
            register = _reference(
                observer.get("bindings", {}),
                integration["register_binding"],
                f"{label}.register_binding",
            )
            if target in self.definitions:
                lifecycle = {
                    action
                    for contract in self.definitions[target]["schemes"].values()
                    if contract["contract"] == LIFECYCLE
                    for action in contract["actions"]
                }
                if not {"admit", "withdraw"} <= lifecycle:
                    raise ManifestError(f"{label}.target: Observer 缺少接纳与撤回动作")
                scheme = self.definitions[target]["schemes"][register["scheme"]]
                if scheme["contract"] != OBSERVER or "register" not in scheme["actions"]:
                    raise ManifestError(f"{label}.register_binding: 绑定须提供 Observer register")
                self._grant(
                    publisher,
                    target,
                    "register",
                    register["scheme"],
                    f"integrations.observer.{publisher}.register_binding",
                )
            if "binding" in integration:
                binding = _reference(
                    source.get("bindings", {}), integration["binding"], f"{label}.binding"
                )
            else:
                binding = None
            self._artifact(
                integration["assets"],
                "assets",
                "web-assets",
                f"integrations.observer.{publisher}.assets",
            )
            if publisher in self.definitions:
                feature = _reference(
                    self.definitions[publisher].get("observer", {}),
                    integration["feature"],
                    f"{label}.feature",
                )
                published = feature.get("routes", {})
                if bool(published) != (binding is not None) or (
                    binding is not None and binding["scheme"] != feature["scheme"]
                ):
                    raise ManifestError(f"{label}.binding: 仅带路由的特性须绑定到该特性的 Scheme")
                node = (target, feature["node"])
                route_keys = {
                    (target, route["method"], route["path"]) for route in published.values()
                }
                if node in nodes or len(route_keys) != len(published) or routes & route_keys:
                    raise ManifestError(f"{label}: Observer 节点或路由重复")
                for route_name, route in published.items():
                    for action in route_actions(route):
                        self._grant(
                            target,
                            publisher,
                            action,
                            feature["scheme"],
                            f"integrations.observer.{publisher}.routes.{route_name}",
                        )
                nodes.add(node)
                routes.update(route_keys)
            if placement := integration.get("placement"):
                parent = placement["parent"]
                other = _reference(selected, parent, f"{label}.placement.parent")
                slot = (parent, placement["slot"])
                if other["target"] != target or slot in slots:
                    raise ManifestError(
                        f"{label}.placement: 父子须使用同一 Observer 且插槽只能使用一次"
                    )
                if parent in self.definitions:
                    feature = _reference(
                        self.definitions[parent].get("observer", {}),
                        other["feature"],
                        f"{label}.placement.parent.feature",
                    )
                    if placement["slot"] not in feature.get("slots", []):
                        raise ManifestError(f"{label}.placement.slot: 父特性未声明插槽")
                placements[publisher].add(parent)
                slots.add(slot)
        _acyclic(placements, f"{self.path}:integrations.observer")

    def _check_settings(self) -> None:
        for area in ("settings", "projections", "overrides"):
            for key, value in self.data.get(area, {}).items():
                label = f"{self.path}:{area}.{key}"
                _reference(self.instances, key, label)
                if area == "settings":
                    try:
                        json.dumps(value, allow_nan=False)
                    except (ValueError, TypeError) as exc:
                        raise ManifestError(f"{label}: 值必须能转换为 JSON") from exc
                    if fields := RESERVED_SETTINGS.intersection(value):
                        raise ManifestError(f"{label}: 保留字段 {', '.join(sorted(fields))}")
                elif area == "projections":
                    for name, projection in value.items():
                        field = f"{label}.{name}"
                        if projection["kind"] == "artifact":
                            self._artifact(projection, None, None, f"{area}.{key}.{name}")
                        if "path" in projection:
                            relative_path(projection["path"], f"{field}.path", allow_dot=True)
                elif key in self.definitions and not self.definitions[key].get("config", {}).get(
                    "schema_artifact"
                ):
                    raise ManifestError(f"{label}: 允许实例覆盖时须声明配置 Schema")
        for key, instance in self.instances.items():
            settings = self.data.get("settings", {}).get(key, {})
            allowlist = self.data.get("overrides", {}).get(key, {}).get("fields", [])
            overrides = [
                _pointer(field, f"{self.path}:overrides.{key}.fields") for field in allowlist
            ]
            destinations = [
                (f"projections.{key}.{name}.to", projection["to"])
                for name, projection in self.data.get("projections", {}).get(key, {}).items()
            ]
            imports = self.definitions.get(key, {}).get("imports", {})
            for slot in instance.get("imports", {}):
                if pointer := imports.get(slot, {}).get("mount_setting"):
                    destinations.append((f"{key}.imports.{slot}.mount_setting", pointer))
            seen = []
            for field, destination in destinations:
                label = f"{self.path}:{field}"
                pointer = _pointer(destination, label)
                if _setting_occupies(settings, pointer) or any(
                    _overlaps(pointer, other) for other in (*seen, *overrides)
                ):
                    raise ManifestError(f"{label}: 投影 {destination} 与设置、覆盖或其他投影重叠")
                seen.append(pointer)

    def check(self) -> None:
        """核对本地可验证的跨文件引用及独立于制品内容的约束。"""
        if self.services.keys() & self.templates.keys() or "init" in self.instances:
            raise ManifestError(f"{self.path}:services/templates: 服务 ID 重复或保留")
        self._load_definitions()
        self._check_graph()
        self._check_bootstrap()
        self._automatic_access: dict[tuple[str, str, str], dict[str, set[str]]] = {}
        self._check_imports()
        self._check_observer()
        explicit = set()
        for index, grant in enumerate(self.data.get("access", [])):
            label = f"{self.path}:access.{index}"
            _reference(self.instances, grant["subject"], f"{label}.subject")
            _reference(self.instances, grant["resource"], f"{label}.resource")
            if definition := self.definitions.get(grant["resource"]):
                actions = {
                    action for s in definition["schemes"].values() for action in s["actions"]
                }
                check_actions(grant["actions"], actions, f"{label}.actions")
            explicit.update(
                (grant["subject"], grant["resource"], action) for action in grant["actions"]
            )
        for key, schemes in sorted(self._automatic_access.items()):
            caller, target, action = key
            affected = {
                name
                for name, s in self.definitions[target]["schemes"].items()
                if action in s["actions"]
            }
            if affected - schemes.keys() and key not in explicit:
                missing = ", ".join(sorted(affected - schemes.keys()))
                raise ManifestError(
                    f"{self.path}:access: {caller} → {self.definition_paths[target]} "
                    f"的动作 {action!r} 还会授予 Scheme {missing}"
                )
        self._check_settings()

    def access(self) -> list[dict]:
        """合并显式授权和已经核验的导入、Observer 授权，保留来源。"""
        rules: dict[tuple[str, str], dict[str, set[str]]] = {}
        for (caller, target, action), schemes in self._automatic_access.items():
            sources = rules.setdefault((caller, target), {}).setdefault(action, set())
            for fields in schemes.values():
                sources.update(fields)
        for index, grant in enumerate(self.data.get("access", [])):
            key = (grant["subject"], grant["resource"])
            for action in grant["actions"]:
                rules.setdefault(key, {}).setdefault(action, set()).add(f"access.{index}")
        return [
            {
                "subject": caller,
                "resource": target,
                "actions": sorted(actions),
                "sources": {action: sorted(sources) for action, sources in sorted(actions.items())},
            }
            for (caller, target), actions in sorted(rules.items())
        ]


def load_distribution(path: Path, *, root: Path | None = None) -> Distribution:
    """读取发行版 Schema 3，并在不拉取 Git 依赖的条件下校验本地声明。"""
    path = path.expanduser().absolute()
    root = (root or source_root(path)).resolve()
    path = path.resolve()
    if not path.is_relative_to(root):
        raise ManifestError(f"{path}: 发行版清单路径越界")
    data = _load(path)
    validate_toml(data, "distribution", path, 3)
    components = {}
    graph = {}
    for name, source in data["components"].items():
        label = f"{path}:components.{name}.manifest"
        graph[name] = set()
        remote = "git" in source
        relative = relative_path(source["manifest"], label, allow_parent=not remote)
        if remote:
            try:
                repository = RepositorySource.parse(source["git"]["url"])
            except RuntimeRefError as exc:
                raise ManifestError(f"{path}:components.{name}.git.url: {exc}") from exc
            if not repository.remote:
                raise ManifestError(f"{path}:components.{name}.git.url: 需要 Git URL")
            continue
        component_path = (path.parent / relative).resolve()
        if not component_path.is_relative_to(root):
            raise ManifestError(f"{label}: 组件清单路径越界")
        component = load_component(component_path, root=root)
        if component.data["schema"] != 3 or component.data["id"] != name:
            raise ManifestError(f"{label}: {component_path} 必须声明同名组件 Schema 3")
        components[name] = component
        graph[name] = set(component.data.get("build", {}).get("depends_on", []))
        for dependency in graph[name]:
            _reference(data["components"], dependency, f"{component_path}:build.depends_on")
    _acyclic(graph, f"{path}:components")
    distribution = Distribution(path, data, components)
    distribution.check()
    return distribution
