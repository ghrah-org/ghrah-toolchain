# SPDX-License-Identifier: Apache-2.0
"""在组件选择的 Python 环境中提取类型。此脚本不依赖工具链包。"""

import inspect
import json
import runpy
import sys
from collections.abc import Mapping
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, get_type_hints

from pydantic import ConfigDict, TypeAdapter, create_model


def schema(value, mode):
    """允许显式的 JSON Schema，类型则按调用方向交给 Pydantic。"""
    if isinstance(value, dict):
        return value
    if value in (inspect.Signature.empty, Any, dict):
        return None
    return TypeAdapter(value).json_schema(mode=mode)


def describe(action, entry):
    """从绑定处理器导出调用参数和结果，不执行处理器。"""
    spec = dict(entry) if isinstance(entry, Mapping) else {"handler": entry}
    fn = spec.pop("handler")
    sig = inspect.signature(fn)
    hints = get_type_hints(fn, include_extras=True)
    context = spec.get("context", [])
    if not isinstance(context, list) or not all(isinstance(k, str) for k in context):
        raise ValueError("context 必须是参数名列表")
    if set(context) - sig.parameters.keys():
        raise ValueError("context 中存在未知参数")
    if "input" in spec:
        inputs = schema(spec.pop("input"), "validation")
    else:
        fields = {}
        for key, p in sig.parameters.items():
            if key in context:
                continue
            if p.kind not in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD):
                raise ValueError(f"{key} 需要显式指定 context 或 input")
            if key not in hints or hints[key] is Any:
                raise ValueError(f"参数 {key} 缺少类型，需补充注解或显式指定 input")
            fields[key] = (hints[key], ... if p.default is p.empty else p.default)
        model = create_model(action, __config__=ConfigDict(extra="forbid"), **fields)
        inputs = model.model_json_schema()
        if set(inputs.get("properties", {})) != fields.keys():
            raise ValueError("参数别名与签名冲突，请显式指定 input")
    output = schema(spec.pop("output", hints.get("return", sig.empty)), "serialization")
    spec.setdefault("description", inspect.getdoc(fn) or "")
    if inputs is not None:
        spec["input"] = inputs
    if output is not None:
        spec["output"] = output
    return spec


def export(path, symbol, selected):
    """显式加载受信文件中的注册表或无参工厂。"""
    sys.path.insert(0, str(path.parent))
    registry = runpy.run_path(str(path))[symbol]
    if callable(registry):
        registry = registry()
    if not isinstance(registry, Mapping):
        raise ValueError("处理器注册表须为映射")
    result = {}
    for action, entry in registry.items():
        try:
            if not isinstance(action, str):
                raise ValueError("动作名须为字符串")
            # 保留完整动作名集合供清单核对，单动作查询无需解析其他签名。
            result[action] = describe(action, entry) if not selected or selected == action else {}
        except Exception as exc:
            raise ValueError(f"{action}: {exc}") from exc
    return result


if __name__ == "__main__":
    try:
        with redirect_stdout(sys.stderr):
            records = export(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
        print(json.dumps(records, allow_nan=False))
    except Exception as exc:
        sys.exit(f"Python 导出失败: {exc}")
