# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# SPDX-License-Identifier: Apache-2.0

"""正式安装代的持久化身份、依赖指纹与 Python 环境。"""

from __future__ import annotations

import hashlib
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from ghrah_toolchain.errors import MaterializeError
from ghrah_toolchain.process import run_command
from ghrah_toolchain.snapshot import _long_path

GENERATION_SCHEMA_VERSION = 1
FINGERPRINT_NAME = ".deps-fingerprint"
GENERATION_TOML = "GENERATION.toml"


@dataclass(frozen=True)
class GenerationSpec:
    """代的确定性身份输入（gen_id 与 canonical 内容都由它唯一决定）。"""

    base_version: str
    base_commit: str
    pins_sha256: str
    runtime_plan_sha256: str

    def gen_id(self) -> str:
        return self.base_version

    def canonical_content(self) -> str:
        return render_generation_toml(self, built_at=None)


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def render_generation_toml(spec: GenerationSpec, *, built_at: str | None) -> str:
    """GENERATION.toml 序列化；``built_at=None`` 输出 canonical 形态（指纹输入）。

    canonical 形态与最终形态逐字节一致，仅缺 ``built_at`` 行——排除物化时刻
    噪声，保证同组合指纹恒等。
    """
    # 已发布安装代的指纹包含首行注释，须保持字节兼容。
    lines = [
        "# ghrah-bootloader 组合代清单；由 materialize_generation 维护",
        "[generation]",
        f"schema_version = {GENERATION_SCHEMA_VERSION}",
        f'base_version = "{_escape(spec.base_version)}"',
        f'base_commit = "{_escape(spec.base_commit)}"',
        f'pins_sha256 = "{_escape(spec.pins_sha256)}"',
        f'runtime_plan_sha256 = "{_escape(spec.runtime_plan_sha256)}"',
    ]
    if built_at is not None:
        lines.append(f'built_at = "{_escape(built_at)}"')
    return "\n".join(lines) + "\n"


def generation_fingerprint(spec: GenerationSpec) -> str:
    """指纹 = canonical GENERATION.toml 内容哈希（排除 built_at）。"""
    return hashlib.sha256(spec.canonical_content().encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class GenerationInfo:
    """从代目录读回的身份与指纹面。"""

    gen_dir: Path
    base_version: str
    base_commit: str
    pins_sha256: str
    fingerprint: str | None
    runtime_plan_sha256: str


def read_generation(gen_dir: Path) -> GenerationInfo | None:
    """读代目录的 GENERATION.toml 与指纹文件；缺失/损坏 → ``None``。"""
    gen_dir = Path(gen_dir)
    toml_path = gen_dir / GENERATION_TOML
    if not toml_path.is_file():
        return None
    try:
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except ValueError, OSError:
        return None
    section = data.get("generation", {})
    if not isinstance(section, dict):
        return None
    if section.get("schema_version") != GENERATION_SCHEMA_VERSION:
        return None
    if not all(_is_sha256(section.get(key)) for key in ("pins_sha256", "runtime_plan_sha256")):
        return None
    fp_path = gen_dir / FINGERPRINT_NAME
    fingerprint = None
    if fp_path.is_file():
        try:
            fingerprint = fp_path.read_text(encoding="utf-8").strip() or None
        except UnicodeError, OSError:
            fingerprint = None
    return GenerationInfo(
        gen_dir=gen_dir,
        base_version=str(section.get("base_version", "")),
        base_commit=str(section.get("base_commit", "")),
        pins_sha256=str(section.get("pins_sha256", "")),
        fingerprint=fingerprint,
        runtime_plan_sha256=section["runtime_plan_sha256"],
    )


def _venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _install_python_env(
    venv: Path, *, python: str, wheels: list[Path], pins: Path, environment: dict[str, str]
) -> None:
    """按锁定输入装配环境，核验依赖后在临时代内预编译。"""
    if not wheels or not pins.is_file():
        raise MaterializeError("缺少安装代的 Python 制品或依赖清单")
    executable = str(_venv_python(venv))
    interpreter = f"--python={executable}"
    # compileall 会在模块旁创建更长的临时 pyc。扫描目录和剥离前缀必须一致。
    prefix = _long_path(venv)
    lib = str(Path(prefix) / ("Lib" if os.name == "nt" else "lib"))
    mode = "--invalidation-mode=checked-hash"
    for command in (
        ["uv", "venv", "--relocatable", "--python", python, str(venv)],
        ["uv", "pip", "install", interpreter, "--no-deps", *map(str, wheels), "-r", str(pins)],
        ["uv", "pip", "check", interpreter],
        # 使用目标解释器，去掉临时目录前缀。仅编译本代的库，避免写入共享解释器。
        [executable, "-IBS", "-m", "compileall", "-qf", mode, "-s", prefix, "-e", lib, lib],
    ):
        run_command(command, env=environment, error=MaterializeError)
