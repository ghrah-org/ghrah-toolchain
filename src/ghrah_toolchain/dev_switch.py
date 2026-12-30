# SPDX-License-Identifier: Apache-2.0
"""开发桌面切换意图。目录锁串行化写者，重试仍须重新核对源和安装代。"""

import json
import re

from ghrah_toolchain import update_journal
from ghrah_toolchain.dev_environment import DevEnvironment, _ordinary
from ghrah_toolchain.dev_runtime import _check_plan
from ghrah_toolchain.errors import LayoutError
from ghrah_toolchain.init_generation import generation_spec, require_formal_generation
from ghrah_toolchain.instances import assert_instance_stopped
from ghrah_toolchain.layout import BootToml
from ghrah_toolchain.locks import acquire_distro_lock
from ghrah_toolchain.runtime_ref import repoint_current
from ghrah_toolchain.toml_io import atomic_write

MARKER = ".dev-switch.json"


def pending(env: DevEnvironment) -> dict | None:
    path = env.root / MARKER
    _ordinary(path, file=True)
    try:
        doc = json.loads(path.read_bytes())
        if (
            doc["environment"] != env.id.hex
            or type(doc["running"]) is not bool
            or not re.fullmatch("[0-9a-f]{64}", doc["profile_sha256"])
            or any(not re.fullmatch("plan-[0-9a-f]{20}", doc[k]) for k in ("previous", "candidate"))
            or doc["previous"] == doc["candidate"]
        ):
            raise ValueError
        return doc
    except FileNotFoundError:
        return None
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise LayoutError(f"开发桌面切换记录无效，请检查 {path}") from exc


def record(env: DevEnvironment, doc: dict) -> None:
    atomic_write(env.root / MARKER, json.dumps(dict(doc, environment=env.id.hex)))


def recover_link(env: DevEnvironment, intent: dict) -> None:
    """Windows 删除旧联接后可能中断。仅在引导配置仍指向原代时补回缺失的链接。"""
    trial = env.trial
    with acquire_distro_lock(trial.root):
        assert_instance_stopped(trial.root)
        update_journal.require_idle(trial)
        previous = intent["previous"]
        if (
            trial.current.exists()
            or trial.current.is_symlink()
            or trial.current.is_junction()
            or BootToml.load(env.ghrah_home).default != f"trial/{previous}"
        ):
            raise LayoutError("开发桌面指针与切换记录不符，拒绝覆盖")
        tree = trial.generations / previous
        _ordinary(trial.generations)
        _ordinary(tree)
        info = require_formal_generation(tree)
        plan = _check_plan(env, tree)
        if generation_spec(plan, info.runtime_plan_sha256, info.pins_sha256).gen_id() != previous:
            raise LayoutError("开发桌面原代与切换记录不符")
        repoint_current(trial.root, previous)
