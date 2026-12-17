# SPDX-License-Identifier: Apache-2.0
"""合并自动提取的字段和人工说明，校验后输出单个动作的可读协议。"""

import json
import os
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml
from jsonschema import Draft202012Validator, SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

from ghrah_toolchain.component import delivery_path
from ghrah_toolchain.protocol.sources import publication, registry

FIELDS = {
    "description",
    "kind",
    "context",
    "input",
    "output",
    "semantics",
    "preconditions",
    "errors",
    "idempotency",
    "retry",
    "constraints",
    "input_constraints",
    "example",
}
DRAFT = "https://json-schema.org/draft/2020-12/schema"


class _Loader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ValueError("补充说明不支持 YAML 别名")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = {}
        for key, value in node.value:
            name = self.construct_object(key, deep=True)
            if not isinstance(name, str) or name in result:
                raise ValueError(f"补充说明键重复或不是字符串: {name!r}")
            result[name] = self.construct_object(value, deep=deep)
        return result


def _read(path):
    if not path:
        return {}
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)
        json.dumps(data, allow_nan=False)
    except (yaml.YAMLError, TypeError, ValueError) as exc:
        raise ValueError(f"{path}: 补充说明无效: {exc}") from exc
    if (
        not isinstance(data, dict)
        or data.keys() != {"actions"}
        or not isinstance(data["actions"], dict)
    ):
        raise ValueError("补充说明顶层应为 actions 映射")
    return data["actions"]


def _schema(value, label):
    if not isinstance(value, dict) or not value:
        raise ValueError(f"{label} 缺少公开类型，请提供类型标注或显式 Schema")
    if value.get("$schema", DRAFT) != DRAFT:
        raise ValueError(f"{label} 仅支持 JSON Schema Draft 2020-12")
    try:
        Draft202012Validator.check_schema(value)
    except SchemaError as exc:
        raise ValueError(f"{label} 无效: {exc.message}") from exc

    # 只遍历子 Schema，避免将字段名、示例或默认值中的 $ref 当成引用。
    root = DRAFT202012.create_resource(value)
    resolver = Registry().resolver_with_root(root)
    pending = [root]
    while pending:
        resource = pending.pop()
        node = resource.contents
        if isinstance(node, bool):
            continue
        if resource is not root and ("$id" in node or "$schema" in node):
            raise ValueError(f"{label} 不支持在子结构中改变引用根或 Schema 版本")
        if "$dynamicRef" in node:
            raise ValueError(f"{label} 不支持动态引用")
        if "$ref" in node:
            ref = node["$ref"]
            if not ref.startswith("#"):
                raise ValueError(f"{label} 仅支持文档内引用: {ref}")
            try:
                target = resolver.lookup(ref).contents
            except (Unresolvable, ValueError, TypeError, IndexError) as exc:
                raise ValueError(f"{label} 未解析的引用: {ref}") from exc
            if not isinstance(target, (dict, bool)):
                raise ValueError(f"{label} 引用目标不是 Schema: {ref}")
        pending.extend(resource.subresources())


def _constraints(inputs, extra):
    if not isinstance(extra, dict):
        raise ValueError("input_constraints 应为字段映射")
    for field, rules in extra.items():
        spec = inputs.get("properties", {}).get(field)
        if not isinstance(spec, dict) or not isinstance(rules, dict):
            raise ValueError(f"无法为 {field} 补充约束")
        for key, value in rules.items():
            if key not in {
                "minimum",
                "maximum",
                "minLength",
                "maxLength",
                "pattern",
                "enum",
                "minItems",
                "maxItems",
                "description",
                "x-utf8MaxBytes",
            }:
                raise ValueError(f"不支持的补充约束 {field}.{key}")
            if key in spec and spec[key] != value:
                raise ValueError(f"约束与代码冲突: {field}.{key}")
            if key == "x-utf8MaxBytes" and (type(value) is not int or value < 0):
                raise ValueError("x-utf8MaxBytes 需要非负整数")
            spec[key] = value


def _record(action, auto, manual, identity, routes):
    if not isinstance(auto, dict) or not isinstance(manual, dict):
        raise ValueError("每个动作都应是映射")
    if unknown := (auto.keys() | manual.keys()) - FIELDS:
        raise ValueError(f"未知或自动维护的字段: {sorted(unknown)}")
    for key in auto.keys() & manual.keys():
        if auto[key] != manual[key] and not (key == "description" and not auto[key]):
            raise ValueError(f"补充说明与导出字段冲突: {key}")
    fields = {**auto, **manual}
    for name in ("description", "semantics", "idempotency", "retry"):
        if name in fields and (not isinstance(fields[name], str) or not fields[name].strip()):
            raise ValueError(f"{name} 必须是非空文本")
    if "description" not in fields:
        raise ValueError("缺少 description，请补充用途")
    if "kind" in fields and fields["kind"] not in ("query", "command"):
        raise ValueError("kind 必须是 query 或 command")
    for name in ("context", "preconditions", "constraints"):
        if name in fields:
            values = fields[name]
            if not isinstance(values, list) or not all(
                isinstance(x, str) and x.strip() for x in values
            ):
                raise ValueError(f"{name} 应为文本数组")
    errors = fields.get("errors", {})
    if not isinstance(errors, dict) or not all(
        isinstance(v, str) and v.strip() for v in errors.values()
    ):
        raise ValueError("errors 应为错误码到说明的映射")
    inputs = fields.get("input")
    _schema(inputs, "input")
    if inputs.get("type") != "object":
        raise ValueError("input 必须声明为 object")
    if set(fields.get("context", [])) & inputs.get("properties", {}).keys():
        raise ValueError("受信上下文不能同时作为输入字段")
    if "input_constraints" in fields:
        _constraints(inputs, fields.pop("input_constraints"))
        _schema(inputs, "input")
    _schema(fields.get("output"), "output")
    if "example" in fields:
        error = next(Draft202012Validator(inputs).iter_errors(fields["example"]), None)
        if error:
            raise ValueError(f"example 不满足输入 Schema: {error.message}")
    doc = {"format": "ghrah-action/v1", **identity, "action": action}
    fields["http"] = routes
    for key in (
        "kind",
        "description",
        "semantics",
        "preconditions",
        "context",
        "input",
        "constraints",
        "http",
        "example",
        "output",
        "errors",
        "idempotency",
        "retry",
    ):
        if key in fields:
            doc[key] = fields[key]
    return doc


def _render(doc) -> bytes:
    # 消除共享对象，防止 YAML dumper 引入片段外的锚点。
    data = json.loads(json.dumps(doc, allow_nan=False))
    return yaml.safe_dump(
        data, sort_keys=False, allow_unicode=True, width=100, default_flow_style=None
    ).encode("utf-8")


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp as file:
            file.write(content)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def generate(args) -> int:
    """按动作生成，先校验整个所选集合。检查模式不创建文件或目录。"""
    if not args.out and (args.check or not args.action):
        raise ValueError("批量生成及 --check 必须提供 --out")
    if args.python_bin and not args.python:
        raise ValueError("--python-bin 仅用于 --python")
    identity, declared, bindings = publication(args)
    manual = _read(args.supplement)
    actions = registry(args)
    if unknown := actions.keys() - set(declared):
        raise ValueError(f"服务未声明动作: {sorted(unknown)}")
    if unknown := manual.keys() - actions.keys():
        raise ValueError(f"补充说明没有对应的处理器: {sorted(unknown)}")
    if args.complete and (missing := set(declared) - actions.keys()):
        raise ValueError(f"注册表缺少动作: {sorted(missing)}")
    if args.action is not None and args.action not in actions:
        raise ValueError(f"未找到动作 {args.action}")
    selected = [args.action] if args.action else sorted(actions)
    output = {}
    for action in selected:
        try:
            doc = _record(
                action, actions[action], manual.get(action, {}), identity, bindings.get(action, [])
            )
            output[action] = _render(doc)
        except (ValueError, re.error, RecursionError, Unresolvable) as exc:
            raise ValueError(f"{action}: {exc}") from exc
    if not args.out:
        sys.stdout.write(output[args.action].decode("utf-8"))
        return 0

    root = args.out.expanduser().resolve()
    folder = (
        root / delivery_path(identity["service"], "service") / delivery_path(args.scheme, "scheme")
    )
    if not folder.resolve().is_relative_to(root):
        raise ValueError("输出目录越界")
    files = {
        folder / delivery_path(action + ".yaml", "action"): raw for action, raw in output.items()
    }
    for path in files:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"无效输出路径: {path}")
    if args.check:
        stale = [str(p) for p, v in files.items() if not p.exists() or p.read_bytes() != v]
        if not args.action:
            stale.extend(str(p) for p in sorted(folder.glob("*.yaml")) if p not in files)
        if stale:
            raise ValueError("协议文件缺失、过期或多余: " + ", ".join(stale))
    else:
        for path, value in files.items():
            _write(path, value)
    print(f"{'已核对' if args.check else '已生成'} {len(files)} 个动作: {folder}")
    return 0
