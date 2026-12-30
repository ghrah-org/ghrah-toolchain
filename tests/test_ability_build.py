# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
# SPDX-License-Identifier: Apache-2.0
"""能力包作者命令只经独立规则库读取声明，写回由命令显式选择。"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from ghrah_toolchain.cli import main

HEADER = """identity: {namespace: demo, name: units, version: 1.0.0}
title: 长度换算
description: 米转厘米
"""
OPERATION = """raise RuntimeError("不应加载操作")
import pint
from pydantic import BaseModel, ConfigDict
TITLE = "换算"
SUMMARY = "米转厘米"
class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")
    metres: int
class Output(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cm: int
"""
SKILL = "---\nname: guide\ndescription: 单位说明\n---\n1 m = 100 cm\n"
MCP = """format: ghrah.ability-definition
schema_version: '2'
origin: mcp
identity: {namespace: mcp, name: demo, version: 1.0.0}
title: 演示
description: 只检查引用
mcp: {server: demo}
"""


def _put(path: Path, text: str) -> None:
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(text.encode())


def _state(root: Path) -> dict:
    return {
        p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
        for p in (root, *root.rglob("*"))
    }


def _run(root: Path, *args: str) -> int:
    return main(["ability", "build", str(root), *args])


@pytest.fixture
def package(tmp_path, monkeypatch):
    monkeypatch.setenv("GHRAH_HOME", str(tmp_path / "no-instance"))
    root = tmp_path / "demo.units"
    _put(root / "ability.yaml", HEADER)
    _put(root / "operations/convert.py", OPERATION)
    _put(root / "skills/guide/SKILL.md", SKILL)
    return root


def test_build_check_and_rebuild(package, capsys, monkeypatch):
    from ghrah_toolchain import user_config

    monkeypatch.setattr(user_config, "config_view", lambda: pytest.fail("不应读取用户偏好"))
    index = package / "ability.yaml"
    before = _state(package)
    assert _run(package, "--check") == 1
    assert _state(package) == before
    assert "members" in capsys.readouterr().err
    assert _run(package) == 0
    doc = yaml.safe_load(index.read_bytes())
    assert doc["schema_version"] == "2"
    assert doc["identity"]["version"] == "1.0.0"
    assert [m["type"] for m in doc["members"]] == ["operation", "skill"]
    assert doc["members"][0]["data"]["title"] == "换算"
    clean = _state(package)
    assert _run(package, "--check") == _run(package) == 0
    assert _state(package) == clean
    _put(package / "operations/convert.py", OPERATION.replace("metres: int", "metres: str"))
    capsys.readouterr()
    stale = _state(package)
    assert _run(package, "--check") == 1
    out = capsys.readouterr()
    assert not out.out and "members[0].data.input_schema.properties.metres.type" in out.err
    assert _state(package) == stale
    assert _run(package) == _run(package, "--check") == 0
    data = yaml.safe_load(index.read_bytes())["members"][0]["data"]
    assert data["input_schema"]["properties"]["metres"]["type"] == "string"
    assert not (package.parent / "no-instance").exists()


def test_missing_and_equivalent_manifest(package):
    index = package / "ability.yaml"
    index.unlink()
    before = _state(package)
    assert _run(package, "--check") == 1
    assert _state(package) == before
    assert _run(package) == 0
    doc = yaml.safe_load(index.read_bytes())
    assert doc["identity"] == {"namespace": "demo", "name": "units", "version": "0.1.0"}
    _put(index, "# 保留注释\r\n" + yaml.safe_dump(doc, sort_keys=True))
    before = _state(package)
    assert _run(package, "--check") == 0
    assert _state(package) == before


@pytest.mark.parametrize("change", ["add", "remove", "rename", "reference", "v1"])
def test_drift(package, change):
    ref = package / "skills/guide/references/unit.md"
    _put(ref, "1m")
    assert _run(package) == 0
    op = package / "operations/convert.py"
    if change == "add":
        _put(op.with_name("more.py"), OPERATION)
    elif change == "remove":
        op.unlink()
    elif change == "rename":
        op.rename(op.with_name("renamed.py"))
    elif change == "v1":
        _put(package / "ability.yaml", HEADER + "schema_version: '1'\nmembers: {}\n")
    else:
        _put(ref, "2m")
    stale = _state(package)
    assert _run(package, "--check") == 1
    assert _state(package) == stale
    assert _run(package) == _run(package, "--check") == 0


@pytest.mark.parametrize(
    "name, content, diagnostic",
    [
        ("ability.yaml", HEADER + "extra: 1\n", "extra"),
        ("ability.yaml", HEADER + "title: 新名称\n", "重复键"),
        ("ability.yaml", "title: [", "ability.yaml"),
        (
            "operations/convert.py",
            OPERATION.replace("metres: int", "metres: Quantity"),
            "INPUT_SCHEMA",
        ),
        ("operations/convert.py", "class Input(", "convert.py"),
        ("operations/convert.py", OPERATION.replace("forbid", "invalid"), "extra"),
        ("skills/guide/SKILL.md", "缺少声明", "SKILL.md"),
    ],
)
def test_invalid_input(package, capsys, name, content, diagnostic):
    _put(package / name, content)
    before = _state(package)
    for args in ((), ("--check",)):
        assert _run(package, *args) == 1
        out = capsys.readouterr()
        assert not out.out and diagnostic in out.err
        assert _state(package) == before


def test_explicit_index(package, capsys):
    index = "INPUT_SCHEMA = {'type': 'object', 'properties': {}, 'additionalProperties': False}\n"
    op = package / "operations/convert.py"
    _put(op, index + OPERATION.replace("metres: int", "metres: Quantity"))
    assert _run(package) == 0
    assert "仅检查显式索引" in capsys.readouterr().err
    _put(op, index + OPERATION)
    assert _run(package, "--check") == 1
    assert "INPUT_SCHEMA" in capsys.readouterr().err


def test_mcp_never_rewritten(tmp_path, capsys):
    root = tmp_path / "mcp.demo"
    _put(root / "ability.yaml", MCP.replace("\n", "\r\n"))
    before = _state(root)
    for args in ((), ("--check",)):
        assert _run(root, *args) == 0
        assert "未执行工具发现" in capsys.readouterr().err
        assert _state(root) == before
    _put(root / "ability.yaml", MCP + "members: []\n")
    assert _run(root) == 1


def test_bare_skill(tmp_path, capsys):
    root = tmp_path / "guide"
    _put(root / "SKILL.md", SKILL)
    before = _state(root)
    assert _run(root) == 1
    assert "skills/" in capsys.readouterr().err
    assert _state(root) == before


def test_link_not_followed(package):
    index = package / "ability.yaml"
    other = package.parent / "external"
    index.rename(other)
    try:
        index.symlink_to(other)
    except OSError:
        pytest.skip("当前平台无法创建符号链接")
    assert _run(package) == _run(package, "--check") == 1
    assert index.is_symlink() and other.read_bytes() == HEADER.encode()


def test_conflicting_write(package, monkeypatch, capsys):
    from ghrah_ability_format import authoring

    build = authoring.build_source
    index = package / "ability.yaml"

    def concurrent_save(root):
        result = build(root)
        _put(index, HEADER + "# 外部修改\n")
        return result

    monkeypatch.setattr(authoring, "build_source", concurrent_save)
    assert _run(package) == 1
    assert "构建期间已改变" in capsys.readouterr().err
    assert index.read_text(encoding="utf-8").endswith("# 外部修改\n")


def test_atomic_failure(package, monkeypatch, capsys):
    index = package / "ability.yaml"
    replace = os.replace

    def fail(src, dest):
        if dest == index:
            assert Path(src).parent == package
            raise OSError("写入中断")
        replace(src, dest)

    monkeypatch.setattr(os, "replace", fail)
    assert _run(package) == 1
    assert "写入中断" in capsys.readouterr().err
    assert index.read_bytes() == HEADER.encode()
    assert not list(package.glob(".ability.yaml.*"))


@pytest.mark.parametrize("legacy", [["--python"], ["--python", "not-python"], ["--python=/bad"]])
def test_legacy_python(package, legacy, capsys, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("不应启动子进程"))
    before = _state(package)
    with pytest.raises(SystemExit) as exc:
        _run(package, *legacy)
    assert exc.value.code == 2
    assert "删除 --python" in capsys.readouterr().err
    assert _state(package) == before


def test_isolated_module_entry(package, tmp_path):
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "ghrah_toolchain", "ability", "build", package.name],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert _run(package, "--check") == 0
