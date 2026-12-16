# SPDX-License-Identifier: Apache-2.0
"""从所选服务和发行版获取入口。加载处理器只发生在显式指定的子进程。"""

import json
import subprocess
import sys
from pathlib import Path

from ghrah_toolchain.component import load_component
from ghrah_toolchain.distribution import load_distribution
from ghrah_toolchain.errors import ToolchainError
from ghrah_toolchain.service import load_service, route_actions


def _unique(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError(f"注册表重复键 {key}")
        data[key] = value
    return data


def registry(args) -> dict:
    """所有导出入口均返回按动作索引的 JSON 对象。"""
    if args.registry:
        raw = args.registry.read_bytes()
    else:
        path = (args.python or args.node).expanduser().resolve(strict=True)
        if args.python:
            cmd = [args.python_bin or sys.executable, Path(__file__).with_name("python_export.py")]
        else:
            cmd = ["node", Path(__file__).with_name("node_export.mjs")]
        proc = subprocess.run(
            [*cmd, path, args.symbol, args.action or ""],
            capture_output=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
        )
        if proc.returncode:
            reason = proc.stderr.decode("utf-8", "replace").strip()
            raise ToolchainError(f"{path} 导出失败 ({proc.returncode}): {reason[-2000:]}")
        raw = proc.stdout
    data = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(data, dict) or not data:
        raise ValueError("注册表须包含至少一个动作")
    return data


def _select(args):
    if args.distribution_manifest:
        if not args.service:
            raise ValueError("发行版需要 --service 指定服务或模板")
        if args.feature:
            raise ValueError("发行版的 Observer 配置由该发行版选择，不接受 --feature")
        dist = load_distribution(args.distribution_manifest)
        service = dist.definitions.get(args.service)
        if not service:
            raise ValueError(f"服务未定义或制品尚未解析: {args.service}")
        choice = dist.data.get("integrations", {}).get("observer", {}).get(args.service)
        if not choice or "binding" not in choice:
            return service, args.service, {}, None
        binding = dist.instances[args.service]["bindings"][choice["binding"]]
        name = choice["feature"]
        return service, args.service, {name: service["observer"][name]}, binding

    if args.component_manifest:
        component = load_component(args.component_manifest)
        paths = [
            component.root / spec["path"]
            for spec in component.data["artifacts"].values()
            if spec.get("format") == "ghrah-service" and "task" not in spec
        ]
        matches = [p for p in paths if not args.service or p.stem == args.service]
        if len(matches) != 1:
            raise ValueError(
                "请用 --service 选择唯一的静态服务定义，候选: " + ", ".join(p.stem for p in paths)
            )
        path = matches[0]
        if not path.resolve().is_relative_to(component.root):
            raise ValueError("组件服务定义越界")
    else:
        path = args.service_manifest.expanduser().resolve()
    service = load_service(path)
    if args.service and args.service != service["id"]:
        raise ValueError("服务 ID 不匹配")
    features = service.get("observer", {})
    if args.feature:
        if args.feature not in features or features[args.feature].get("scheme") != args.scheme:
            raise ValueError(f"所选 Scheme 没有 Observer 配置 {args.feature}")
        features = {args.feature: features[args.feature]}
    return service, service["id"], features, None


def publication(args) -> tuple[dict, list[str], dict]:
    """以服务和 Scheme 限定动作身份，上传步骤保留所属路由和角色。"""
    service, name, features, binding = _select(args)
    if args.scheme not in service["schemes"]:
        raise ValueError(f"{name} 未声明 Scheme {args.scheme}")
    spec = service["schemes"][args.scheme]
    identity = {"service": name, "scheme": args.scheme, "contract": spec["contract"]}
    routes = {}
    for feature, entry in sorted(features.items()):
        if entry.get("scheme") != args.scheme:
            continue
        resource = entry.get("resource", "/")
        for key, raw in sorted(entry.get("routes", {}).items()):
            route = {"feature": feature, "route": key, "resource": resource, **raw}
            if binding:
                mount = binding["path"]
                route["target"] = mount if resource == "/" else mount.rstrip("/") + resource
            names = route_actions(raw)
            for index, action in enumerate(names):
                item = route.copy()
                if "upload" in raw:
                    item["step"] = ("begin", "append", "finish", "abort")[index]
                routes.setdefault(action, []).append(item)
    return identity, spec["actions"], routes
