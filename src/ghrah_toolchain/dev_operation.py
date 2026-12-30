# SPDX-License-Identifier: Apache-2.0
"""为既有命令准备开发环境参数。这里只读检查，调用者负责执行和事务。"""

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from mei.native_artifact import execution_target
from mei.package_contract import check_structure

from ghrah_toolchain.dev_environment import DevEnvironment
from ghrah_toolchain.errors import LayoutError
from ghrah_toolchain.layout import DistroToml

type Action = Literal["status", "create", "derive", "assemble", "install", "update"]


@dataclass(frozen=True, slots=True)
class DevOperation:
    environment: DevEnvironment
    action: Action
    builder: Path | None = None
    builder_origin: Literal["argument", "environment.toml"] | None = None
    component: Path | None = None
    component_origin: Literal["argument", "cwd"] | None = None

    @property
    def args(self) -> tuple[str, ...]:
        """仅返回开发环境决定的参数。包选择、计划摘要和操作号仍由原命令处理。"""
        env = self.environment
        match self.action:
            case "create":
                return ("project", "--at", str(env.project_source), "--builder", str(self.builder))
            case "derive":
                return (
                    "project",
                    "--component",
                    str(self.component),
                    "--builder",
                    str(self.builder),
                )
            case "assemble":
                return ("ghrah", "--root", str(env.mei_root))
            case "install":
                return ("ghrah", "--root", str(env.mei_root), "--index", str(env.project_source))
            case "update":
                return ("trial", "--from-repo", "project")
            case "status":
                return ("trial",)


def _clean(parent: Mapping[str, str]) -> dict[str, str]:
    # Windows 的键不区分大小写。不要把日用索引、实例、编译缓存或离线模式带入子进程。
    return {
        key: value
        for key, value in parent.items()
        if not key.upper().startswith(("GHRAH_", "MEI_", "UV_", "PNPM_", "NPM_CONFIG_"))
    }


def child_env(op: DevOperation, parent: Mapping[str, str]) -> dict[str, str]:
    """传给整个管理命令的独立进程环境，不直接用作运行时服务的配置。"""
    result = _clean(parent)
    env = op.environment
    if op.action in {"create", "derive", "install", "update"}:
        result["MEI_HOME"] = str(env.mei_home)
    if op.action in {"status", "update", "assemble", "install"}:
        result["GHRAH_HOME"] = str(env.ghrah_home)
    if op.action != "status":
        result.update(UV_CACHE_DIR=str(env.cache_root / "uv"), UV_NO_CONFIG="1")
    if op.action in {"create", "derive"}:
        result.update(PNPM_HOME=str(env.cache_root / "pnpm"), XDG_CACHE_HOME=str(env.cache_root))
    if op.action == "derive" and env.target == "windows-x86_64":
        result.update(
            pnpm_config_store_dir=str(env.cache_root / "pnpm/store"),
            pnpm_config_cache_dir=str(env.cache_root / "pnpm/meta"),
        )
    if op.action in {"assemble", "install", "update"}:
        result.update(
            UV_OFFLINE="1",
            UV_NO_INDEX="1",
            UV_PYTHON_DOWNLOADS="never",
            UV_FIND_LINKS=env.wheels.as_uri(),
        )
    return result


def mei_command(env: DevEnvironment, *args: str) -> dict:
    """只在独立进程中使用开发环境的 mei 登记。"""
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "-m", "mei", *args, "--json"],
            env={**_clean(os.environ), "MEI_HOME": str(env.mei_home)},
            capture_output=True,
            check=True,
            timeout=30,
        )
        receipt = json.loads(result.stdout)
        if receipt["schema"] != 1 or receipt["scope"] != "source":
            raise ValueError
        return receipt["data"]
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError) as exc:
        raise LayoutError(f"开发环境 mei {args[0]} 失败: {env.mei_home}") from exc


def registered_sources(env: DevEnvironment) -> dict:
    try:
        sources = mei_command(env, "source", "list")["sources"]
        if not isinstance(sources, dict):
            raise ValueError
        return sources
    except (ValueError, TypeError, KeyError) as exc:
        raise LayoutError(f"无法读取开发环境的 mei 软件源登记: {env.mei_home}") from exc


def _project(env: DevEnvironment, *, creating: bool) -> None:
    sources = registered_sources(env)
    if creating:
        if "project" in sources or env.project_source.exists():
            raise LayoutError("开发源 project 已登记或目录已存在")
        return
    entry = sources.get("project")
    if (
        not isinstance(entry, dict)
        or entry.get("kind") != "directory"
        or entry.get("channel") != "unstable"
        or entry.get("target") != env.target
        or entry.get("path") != str(env.project_source)
        or not env.project_source.is_dir()
    ):
        raise LayoutError(f"开发源 project 缺失或登记不匹配: {env.project_source}")


def _input(value: str | Path, option: str) -> Path:
    if not isinstance(value, (str, Path)) or not value or "\0" in str(value):
        raise LayoutError(f"{option} 不能为空或包含空字符")
    try:
        return Path(value).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise LayoutError(f"{option} 路径不可用: {value}") from exc


def _component(value: str | Path | None) -> Path:
    if value is not None:
        path = _input(value, "--component")
        if path.is_dir() or (path.is_file() and path.parent.name == "ghrah"):
            return path
        raise LayoutError("--component 需要组件目录或 ghrah 下的配方")
    cwd = Path.cwd()
    choices = [p for p in (cwd, *cwd.parents) if (p / "ghrah/recipe.toml").is_file()]
    if len(choices) != 1:
        raise LayoutError("当前目录无法唯一确定组件，请显式指定 --component")
    return choices[0]


def check_location(env: DevEnvironment) -> None:
    for root in (env.root, env.cache_root):
        for parent in (root, *root.parents):
            if (parent / "ghrah/recipe.toml").is_file():
                raise LayoutError(f"开发环境或缓存不能放在组件源码树内: {root}")
            if parent != env.root and (parent / "environment.toml").is_file():
                raise LayoutError(f"开发环境或缓存不能嵌入其他开发环境: {root}")


def check_install_target(target: str, *, from_github: bool = False) -> None:
    """离线导入已建好的本机源，不要求具备从 GitHub 建源的能力。"""
    if target == "linux-x86_64-gnu" or (target == "windows-x86_64" and not from_github):
        return
    if from_github:
        raise LayoutError("从 GitHub 初始化仅支持 Linux x86_64 GNU，Windows 请使用 --from-repo")
    raise LayoutError("本地源初始化需要 Linux x86_64 GNU 或 Windows x64")


def resolve_operation(
    env: DevEnvironment,
    action: Action,
    *,
    builder: str | Path | None = None,
    component: str | Path | None = None,
) -> DevOperation:
    """优先本次显式输入，错误不回退。只读状态不要求本机构建能力。"""
    if action not in {"status", "create", "derive", "assemble", "install", "update"}:
        raise LayoutError(f"未知开发环境操作: {action}")
    if builder is not None and action not in {"create", "derive"}:
        raise LayoutError("仅建源和派生接受 --builder")
    if component is not None and action != "derive":
        raise LayoutError("仅派生接受 --component")
    env.revalidate()
    if action == "status":
        return DevOperation(env, action)
    if env.target != execution_target():
        raise LayoutError(f"开发环境与本机目标不符: {env.target}")
    if action in {"install", "derive", "update"}:
        check_install_target(env.target)
    if action == "create" and env.target != "linux-x86_64-gnu":
        raise LayoutError("当前从 GitHub 建源仅支持 Linux x86_64 GNU")
    check_structure("target", env.target)
    check_location(env)
    trial = env.trial
    config = DistroToml.load(trial.root)
    if config.name and config.name != trial.root.name:
        raise LayoutError("开发实例名称不符")
    if config.data_root and Path(config.data_root) != trial.data:
        raise LayoutError(f"开发实例 data.root 须指向 {trial.data}")

    selected = source = None
    if action in {"create", "derive"}:
        value = builder if builder is not None else env.builder
        if value is None:
            raise LayoutError("请显式指定受信发行仓 --builder")
        selected = _input(value, "--builder")
        env.exclude(selected)
        script = selected / "scripts" / f"repo_{action}.py"
        if not script.is_file() or script.resolve() != script:
            raise LayoutError(f"受信发行仓缺少普通入口文件: {script}")
    if action == "derive":
        source = _component(component)
        env.exclude(source if source.is_dir() else source.parent.parent)
    if action in {"create", "derive", "install", "update"}:
        _project(env, creating=action == "create")
    return DevOperation(
        env,
        action,
        selected,
        ("argument" if builder is not None else "environment.toml") if selected else None,
        source,
        ("argument" if component is not None else "cwd") if source else None,
    )
