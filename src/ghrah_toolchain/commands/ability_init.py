# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
# SPDX-License-Identifier: Apache-2.0
"""离线创建可立即检查与打包的能力源码。"""

from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from ghrah_ability_format.authoring import build_source
from ghrah_ability_format.definition import AbilityIdentity
from ghrah_ability_format.paths import check_relative_path, is_link

_GUIDE = """---
name: unit-guide
description: 长度换算
---
一米等于一百厘米。
"""
_CONVERT = """from pydantic import BaseModel, ConfigDict
from ghrah.types.results import ActionOutcome, ActionResult
TITLE = "米转厘米"
SUMMARY = "将米换算为厘米"

class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")
    metres: int

class Output(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cm: int

async def execute(call, services):
    return ActionResult(ActionOutcome.SUCCESS, {"cm": call.arguments["metres"] * 100})
"""


def _identity(name: str, mcp: bool) -> AbilityIdentity:
    namespace, dot, package = name.partition(".")
    if mcp and not dot:
        namespace, package = "mcp", name
    try:
        check_relative_path(name, what="目录名")
        if (mcp and namespace != "mcp") or (not mcp and namespace in {"mcp", "ghrah"}):
            raise ValueError
        identity = AbilityIdentity(
            namespace=namespace, name=package if dot or mcp else None, version="1.0.0"
        )
        if len(identity.full_name) > 128:
            raise ValueError
        for part in name.split("."):
            check_relative_path(part, what="包身份")
        return identity
    except ValueError as exc:
        example = "mcp.demo" if mcp else "demo.units"
        raise ValueError(f"无法从目录名 {name!r} 推导合法身份，请使用例如 {example}") from exc


def _template(identity: AbilityIdentity, template: str) -> dict[str, str]:
    header = {"identity": identity.model_dump(exclude_none=True)}
    files = {}
    if template == "mcp":
        header.update(
            format="ghrah.ability-definition",
            schema_version="2",
            origin="mcp",
            title=f"MCP 服务 {identity.name}",
            description="由目标系统按服务名发现工具",
            mcp={"server": identity.name},
        )
    else:
        header.update(title="长度换算", description="米转厘米")
        files["skills/unit-guide/SKILL.md"] = _GUIDE
        if template == "mixed":
            files["operations/convert.py"] = _CONVERT
        else:
            files["skills/unit-guide/references/example.md"] = "3 m = 300 cm\n"
    files["ability.yaml"] = yaml.safe_dump(header, allow_unicode=True, sort_keys=False)
    return files


def initialize(directory: Path, template: str) -> AbilityIdentity:
    """先在副本中验证并生成清单，只在新目录或空目录中创建文件。"""
    if is_link(directory) or (
        directory.exists() and (not directory.is_dir() or any(directory.iterdir()))
    ):
        raise ValueError(f"目标必须是空的普通目录或新目录，拒绝覆盖 {directory}")
    identity = _identity(directory.absolute().name, template == "mcp")
    files = _template(identity, template)
    with TemporaryDirectory() as temp:
        root = Path(temp)
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode())
        files["ability.yaml"] = build_source(root).manifest

    created = []
    directories = []
    try:
        if not directory.exists():
            directory.mkdir(parents=True)
            directories.append(directory)
        for name, content in files.items():
            path = directory / name
            parent = directory
            for part in Path(name).parts[:-1]:
                parent /= part
                if parent not in directories:
                    parent.mkdir()
                    directories.append(parent)
            with path.open("xb") as stream:
                created.append(path)
                stream.write(content.encode())
    except OSError:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        for path in reversed(directories):
            path.rmdir()
        raise
    return identity
