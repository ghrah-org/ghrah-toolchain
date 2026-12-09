# SPDX-License-Identifier: Apache-2.0
"""正式代的最小目录和生命周期回执夹具。"""

import hashlib
import json
import platform
import sys
from pathlib import Path

from ghrah_toolchain.init_generation import PINS, PLAN
from ghrah_toolchain.materialize import GENERATION_TOML, GenerationSpec

MANAGER = "components/ghrah-service-manager/ghrah_service_manager-0.1.0-py3-none-any.whl"
INTERPRETER = Path("env/.venv/bin/python")


def plan(commit: str = "a" * 40) -> dict:
    return {
        "kind": "runtime-plan",
        "schema": 2,
        "source_commit": commit,
        "system": {"manager": MANAGER, "python": platform.python_version()},
        "wheels": {"ghrah-service-manager": MANAGER},
    }


def write_plan(root: Path, commit: str = "a" * 40) -> bytes:
    root.mkdir(parents=True, exist_ok=True)
    content = json.dumps(plan(commit)).encode()
    (root / PLAN).write_bytes(content)
    (root / PINS).write_bytes(b"")
    return content


def generation(root: Path, commit: str = "a" * 40) -> None:
    content = write_plan(root, commit)
    spec = GenerationSpec(
        "base",
        commit,
        hashlib.sha256(b"").hexdigest(),
        runtime_plan_sha256=hashlib.sha256(content).hexdigest(),
    )
    (root / GENERATION_TOML).write_text(spec.canonical_content())


def interpreter(root: Path, program: str) -> None:
    path = root / INTERPRETER
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{program}")
    path.chmod(0o755)
