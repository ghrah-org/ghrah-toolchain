# SPDX-License-Identifier: Apache-2.0
"""由受信发行工具建源，核对交付物后交给 mei 登记。"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

from mei import sources
from mei.channel import check_target
from mei.entity.revision import revision_text
from mei.index import Index
from mei.native_artifact import execution_target

from ghrah_toolchain.errors import ToolchainError
from ghrah_toolchain.locks import source_lock

WINDOWS = "windows-x86_64"
LINUX = "linux-x86_64-gnu"


def add_executor_options(cmd):
    options = cmd.add_mutually_exclusive_group()
    options.add_argument("--lxc-exec", type=Path, help="Linux 官方 MXC 执行器绝对路径")
    options.add_argument("--wxc-exec", type=Path, help="Windows 官方 MXC 执行器绝对路径")


def register_repo(commands):
    """登记软件源管理入口。"""
    group = commands.add_parser("repo", help="管理九夏软件包仓库")
    actions = group.add_subparsers(dest="repo_action", required=True)
    cmd = actions.add_parser("create", help="从 GitHub 主线或本机原生制品建立目录源")
    cmd.add_argument("name", help="当前 MEI_HOME 内的新源名")
    cmd.add_argument("--at", type=Path, required=True, help="尚不存在的目录源路径")
    origin = cmd.add_mutually_exclusive_group()
    origin.add_argument("--from-native", type=Path, help="Windows 原生提交与开发快照目录")
    cmd.add_argument("--input-sha256", help="独立核对的原生输入清单摘要")
    origin.add_argument("--from-github", default="ghrah-org/ghrah", choices=["ghrah-org/ghrah"])
    cmd.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="PACKAGE",
        help="一并构建选装包，如 text-editor",
    )
    cmd.add_argument("--builder", type=Path, help="受信发行工具仓根，默认 GHRAH_REPO_BUILDER")
    cmd.add_argument(
        "--wheels", type=Path, help="本机锁定 wheel 目录，使用已预热的 uv 和 pnpm 缓存"
    )
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=create)
    cmd = actions.add_parser("derive", help="从本地源码制包并向指定目录源追加开发组合")
    cmd.add_argument("name", help="MEI_HOME 内已登记的本地目录源名称")
    cmd.add_argument("--component", type=Path, required=True, help="本地组件源码根或单包配方入口")
    cmd.add_argument(
        "--package",
        action="append",
        default=[],
        metavar="ID",
        help="从发行清单选取该组件的输出包，可重复。省略时只构建入口自身的配方",
    )
    cmd.add_argument("--base", help="要求当前默认组合匹配这个完整 SHA-256")
    cmd.add_argument("--dry-run", action="store_true", help="只预览配方和拟分配序号，不制包或写源")
    cmd.add_argument("--builder", type=Path, help="受信发行仓根，默认 GHRAH_REPO_BUILDER")
    add_executor_options(cmd)
    cmd.add_argument("--json", action="store_true")
    cmd.set_defaults(func=derive)


def local_directory(name: str) -> Path:
    """只从登记读取路径，不跟随默认源、同步快照或 MEI_INDEX。"""
    source = sources.configure("list")["sources"].get(name)
    if source is None:
        raise ToolchainError(f"未登记的软件源 {name}")
    if (
        source.get("kind") != "directory"
        or source["target"] not in (LINUX, WINDOWS)
        or source["channel"] != "unstable"
        or source["target"] != execution_target()
    ):
        raise ToolchainError("需要本机的 unstable 本地目录源")
    root = Path(source["path"])
    if root.resolve(strict=True) != root or not root.is_dir():
        raise ToolchainError(f"登记路径已变化 {root}")
    return root


def _builder(args, filename: str) -> Path:
    builder = args.builder or os.environ.get("GHRAH_REPO_BUILDER")
    if not builder:
        raise ToolchainError("请用 --builder 或 GHRAH_REPO_BUILDER 指定受信的 ghrah 发行仓")
    script = Path(builder).expanduser().resolve(strict=True) / "scripts" / filename
    if not script.is_file():
        raise ToolchainError(f"发行仓缺少入口 {script}")
    return script


def _verify(root: Path, repository: str, target: str, include: list[str]) -> dict:
    report = json.loads((root / "build-report.json").read_bytes())
    if (
        report.get("kind") != "ghrah-repo-create"
        or report.get("schema") != 1
        or report.get("target") != target
        or report.get("repository") != repository
    ):
        raise ToolchainError("建源回执版本、来源或目标不符")
    runtime = Index.load(root, expected=report["index_sha256"])
    admin = Index.load(root / "admin", expected=report["admin_sha256"])
    for index in (runtime, admin):
        check_target(index, target)
        index.verify()
    rows = [*runtime.entries, *admin.entries]
    keys = ("version", "revision", "development_revision", "sha256")
    actual = {r["id"]: {k: r[k] for k in keys if k in r} for r in rows}
    if (
        len(actual) != len(rows)
        or any(r["yanked"] for r in rows)
        or actual != report["verified"]["packages"]
        or set(report["verified"].get("optional", {})) != set(include)
        or {r["id"] for r in admin.entries} != {"mei", "ghrah-toolchain"}
        or "ghrah" not in actual
        or actual["ghrah"]["sha256"] != report["profile_sha256"]
    ):
        raise ToolchainError("软件源与已验收包组不符")
    plan = (root / "releases" / report["profile_sha256"] / "runtime-plan.json").read_bytes()
    if hashlib.sha256(plan).hexdigest() != report["verified"]["plan_sha256"]:
        raise ToolchainError("运行计划与建源回执不符")
    assembly = json.loads(plan)["assembly"]
    locked = [assembly["profile"], *assembly["lock"]["members"]]
    pins = {row["id"]: row["sha256"] for row in locked}
    if (
        len(pins) != len(locked)
        or pins.keys() & set(include)
        or pins.keys() | set(include) != {r["id"] for r in runtime.entries}
        or any(actual[name]["sha256"] != pin for name, pin in pins.items())
    ):
        raise ToolchainError("运行组合或选装包与软件源不符")
    if target == WINDOWS:
        folder = root / "releases" / report["profile_sha256"]
        origin = json.loads((folder / "origin.json").read_bytes())
        manifest = (root / "source.json").read_bytes()
        spec = json.loads(manifest)
        locked_bytes = (folder / "distribution-lock.json").read_bytes()
        requirements = (folder / "runtime-requirements.txt").read_bytes()
        if (
            len(runtime.entries) != 11
            or hashlib.sha256(manifest).hexdigest() != report["input_sha256"]
            or origin["input_sha256"] != report["input_sha256"]
            or origin["inputs"] != spec
            or spec["sources"] != {**report["sources"], "ghrah": report["commit"]}
            or spec["target"] != target
            or spec["kind"] != "native-development"
            or spec["revision"] != assembly["profile"]["revision"]
            or any(row["revision"] != spec["admin_revision"] for row in admin.entries)
            or json.loads(locked_bytes) != assembly["lock"]
            or hashlib.sha256(locked_bytes).hexdigest() != report["verified"]["members_sha256"]
            or hashlib.sha256(requirements).hexdigest() != report["verified"]["requirements_sha256"]
            or assembly["requirements_sha256"] != report["verified"]["requirements_sha256"]
            or (root / ".ghrah-local-source").read_bytes()
            != b"ghrah-local-source/1 windows-x86_64 unstable\n"
            or json.loads(plan)["target"] != "windows-amd64"
            or assembly["target"] != "windows-amd64"
            or assembly["snapshot_target"] != target
            or assembly["profile"]["sha256"] != report["profile_sha256"]
            or any(row["target"] != target for row in rows)
            or any(
                pin.get("development_revision") != 1
                or pin["target"] != target
                or any(pin[k] != v for k, v in actual[pin["id"]].items())
                for pin in locked
            )
            or any(r.get("development_revision") for r in admin.entries)
        ):
            raise ToolchainError("Windows 开发源标识、目标或开发序号不符")
    return report


def create(args) -> int:
    """在新目录完成构建，登记现有同名源或覆盖目录均不允许。"""
    target = execution_target()
    native = getattr(args, "from_native", None)
    if native is not None:
        if target != WINDOWS or args.include or not args.wheels or not args.input_sha256:
            raise ToolchainError("原生建源需要 Windows x64、输入摘要和依赖目录，不接受选装包")
    elif target not in (LINUX, WINDOWS) or getattr(args, "input_sha256", None):
        raise ToolchainError(
            "GitHub 建源需要 Linux x86_64 GNU 或 Windows x64，不能指定原生输入摘要"
        )
    elif target == WINDOWS and args.include:
        raise ToolchainError("Windows GitHub 建源只支持主版十包")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", args.name):
        raise ToolchainError("无效的软件源名称")
    if args.name in sources.configure("list")["sources"]:
        raise ToolchainError(f"软件源已存在 {args.name}")
    dest = args.at.expanduser().absolute()
    if dest.exists() or dest.is_symlink():
        raise ToolchainError(f"目标已存在 {dest}")
    script = _builder(args, "repo_create.py")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".repo-create-") as tmp:
        root = Path(tmp) / "source"
        command = [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            str(script),
            "--out",
            str(root),
        ]
        if native is not None:
            command.extend(
                [
                    "--from-native",
                    str(native.resolve(strict=True)),
                    "--input-sha256",
                    args.input_sha256,
                ]
            )
        else:
            command.extend(["--from-github", args.from_github])
        if args.wheels:
            command.extend(["--wheels", str(args.wheels.expanduser().resolve(strict=True))])
        for name in args.include:
            command.extend(["--include", name])
        subprocess.run(command, check=True, stdout=sys.stderr)
        try:
            report = _verify(root, args.from_github, target, args.include)
            if native is not None and report.get("input_sha256") != args.input_sha256:
                raise ToolchainError("原生建源输入摘要不符")
        except (KeyError, TypeError, AttributeError) as exc:
            raise ToolchainError("发行工具返回的建源回执不完整") from exc
        if dest.exists() or dest.is_symlink():
            raise ToolchainError("建源期间目标目录已被占用")
        root.rename(dest)
    try:
        registered = sources.configure("add-directory", args.name, dest, target=target)
    except (ToolchainError, OSError) as exc:
        raise ToolchainError(
            f"已保留完整源 {dest}，组合 {report['profile_sha256']}。"
            f"请用 mei source add-directory 补登记。{exc}"
        ) from exc
    packages = report["verified"]["packages"]
    data = dict(
        report,
        name=args.name,
        path=str(dest.resolve()),
        active=registered["active"],
        package_count=len(packages),
    )
    if args.json:
        print(json.dumps({"schema": 1, "scope": "repo", "data": data}, ensure_ascii=False))
    else:
        print(f"已登记 {args.name}  {dest}  共 {len(packages)} 个包，含 2 个管理包")
        print(f"当前默认源 {registered['active']}")
        print(f"组合 {report['profile_sha256']}")
        for name, row in sorted(packages.items()):
            print(f"  {name}  {row['version']} r{revision_text(row)}")
    return 0


def _plan_path(root: Path, key: str) -> Path:
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ToolchainError("需要完整的组合包 SHA-256")
    path = root / "releases" / key / "runtime-plan.json"
    if path.resolve(strict=True) != path or not path.is_file():
        raise ToolchainError("组合计划路径异常")
    return path


def _matches_pin(row: dict, pin: dict) -> bool:
    from mei.package_contract import IDENTITY

    return not row["yanked"] and {k: row[k] for k in (*IDENTITY, "sha256") if k in row} == pin


def _verify_derived(root: Path, report: dict, dry_run: bool) -> None:
    if report["kind"] != "ghrah-repo-derive" or report["schema"] != 1:
        raise ToolchainError("派生回执格式不符")
    if dry_run:
        if report["status"] != "planned":
            raise ToolchainError("预览回执状态不符")
        return
    if report["status"] not in ("published", "unchanged"):
        raise ToolchainError("派生结果状态不符")
    # 复核本次发布的不可变历史。其他写入者可能已推进活动指针。
    key = report["index_sha256"]
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ToolchainError("索引摘要无效")
    index = Index.load(root / "history" / key, expected=key)
    plan = _plan_path(root, report["profile"]["sha256"]).read_bytes()
    assembly = json.loads(plan)["assembly"]
    members = {p["id"]: p for p in assembly["lock"]["members"]}
    rows = {p["sha256"]: p for p in index.entries if not p["yanked"]}
    if (
        hashlib.sha256(plan).hexdigest() != report["plan_sha256"]
        or assembly["profile"] != report["profile"]
        or any(members[k] != v["after"] for k, v in report["members"].items())
        or any(
            not _matches_pin(rows[p["sha256"]], p) for p in [report["profile"], *members.values()]
        )
    ):
        raise ToolchainError("派生回执与索引或成员锁不符")


def derive_local(
    root: Path,
    script: Path,
    component: Path,
    packages: list[str],
    *,
    base: str | None,
    lxc_exec: Path | None,
    dry_run: bool,
    wxc_exec: Path | None = None,
    trial_env: dict[str, str] | None = None,
) -> dict:
    """交给受信发行仓制包与提交，沿用本次命令实际加载的 mei 和工具链。"""
    import mei
    from mei.package_contract import IDENTITY

    import ghrah_toolchain

    if "development_revision" not in IDENTITY:
        raise ToolchainError("当前 mei 不支持开发修订，请使用开发版管理工具")

    command = [
        sys.executable,
        "-X",
        "utf8",
        "-s",
        "-P",
        "-B",
        str(script),
        "--source",
        str(root),
        "--component",
        str(component.expanduser().absolute()),
    ]
    if trial_env is not None:
        command.append("--trial")
    for name in packages:
        command.extend(["--package", name])
    if base is not None:
        command.extend(["--base", base])
    for option, executor, target in (
        ("--lxc-exec", lxc_exec, LINUX),
        ("--wxc-exec", wxc_exec, WINDOWS),
    ):
        if executor is not None:
            if execution_target() != target or not executor.is_absolute():
                raise ToolchainError(f"{option} 需要 {target} 本机执行器的绝对路径")
            command.extend([option, str(executor)])
    if dry_run:
        command.append("--dry-run")
    modules = [Path(m.__file__).resolve().parents[1] for m in (mei, ghrah_toolchain)]
    env = dict(
        os.environ if trial_env is None else trial_env,
        PYTHONPATH=os.pathsep.join(map(str, modules)),
    )
    proc = subprocess.run(
        command, cwd=script.parents[1], env=env, capture_output=True, encoding="utf-8"
    )
    if proc.returncode:
        raise ToolchainError(proc.stderr.strip() or f"派生失败，退出码 {proc.returncode}")
    try:
        data = json.loads(proc.stdout)
        _verify_derived(root, data, dry_run)
    except (KeyError, IndexError, TypeError, AttributeError, json.JSONDecodeError) as exc:
        raise ToolchainError(f"派生回执不完整，请检查目录源 {root}") from exc
    return data


def derive(args) -> int:
    root = local_directory(args.name)
    data = derive_local(
        root,
        _builder(args, "repo_derive.py"),
        args.component,
        args.package,
        base=args.base,
        lxc_exec=args.lxc_exec,
        wxc_exec=args.wxc_exec,
        dry_run=args.dry_run,
    )
    from mei.entity.revision import revision_text

    data.update(name=args.name, path=str(root))
    if args.json:
        print(json.dumps({"schema": 1, "scope": "repo", "data": data}, ensure_ascii=False))
        return 0
    state = {"planned": "预览", "published": "已发布到本地源", "unchanged": "内容无变化"}
    print(f"{state[data['status']]}  {args.name}  {root}")
    for name, item in [
        ("ghrah", {"before": data["base"], "after": data["profile"]}),
        *data["members"].items(),
    ]:
        print(f"  {name}  r{revision_text(item['before'])} → r{revision_text(item['after'])}")
    if args.dry_run:
        print("仅估算序号，未制包或写入软件源")
    else:
        print(f"组合 {data['profile']['sha256']}")
        print(f"索引 {data['index_sha256']}")
        print(f"运行计划 {data['plan_sha256']}")
    return 0


def update_from_repo(instance: str, args) -> dict:
    """按显式摘要重放本地组合。读锁覆盖计划读取及整个换代操作。"""
    from ghrah_toolchain.local_update import local_update

    if not args.from_repo or not args.profile_sha256 or args.index or args.plan is not None:
        raise ToolchainError(
            "--from-repo 与 --profile-sha256 须同时指定，不能混用 --index 或 --plan"
        )
    root = local_directory(args.from_repo)
    if args.return_to_release and not args.baseline_repo:
        raise ToolchainError("回到正式组合须用 --baseline-repo 指定当前代的来源")
    baseline = None
    if args.baseline_repo is not None:
        baseline = local_directory(args.baseline_repo)
        if baseline.samefile(root):
            raise ToolchainError("跨源操作需要两个独立目录源，同源升级请省略 --baseline-repo")

    with ExitStack() as locks:
        for directory in sorted([baseline, root] if baseline else [root]):
            locks.enter_context(source_lock(directory, shared=True))
        path = _plan_path(root, args.profile_sha256)
        try:
            pin = json.loads(path.read_bytes())["assembly"]["profile"]
        except (KeyError, TypeError) as exc:
            raise ToolchainError("运行计划缺少组合身份") from exc
        if not any(
            row["id"] == "ghrah" and row["sha256"] == args.profile_sha256 and _matches_pin(row, pin)
            for row in Index.load(root).entries
        ):
            raise ToolchainError("指定组合已撤回、缺失或与运行计划不符")
        return local_update(
            instance,
            plan=path,
            indexes=[root],
            baseline_index=baseline,
            return_to_release=args.return_to_release,
            operation=args.operation,
            confirm=args.confirm,
            recover=args.recover,
        )
