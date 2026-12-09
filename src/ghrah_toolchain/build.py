# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# # SPDX-License-Identifier: Apache-2.0

"""发行物构建侧：源仓 commit → wheels/tarballs/observer-web/manifest/BOOTSTRAP。

包管理化第一步（只做构建侧，不动安装域与状态机）：

```
git archive <commit> → <staging>/src/          # 钉死 commit，零 worktree 元数据
  ├── 各 Python 包逐包 uv build --wheel → <staging>/wheels/
  ├── uv export --frozen（第三方 pin 集）→ <staging>/wheels/pins.txt
  ├── pnpm（workspace 根 = 源仓根）install --frozen-lockfile
  │   → 逐包 --filter build（按依赖序）→ pack 三包 → <staging>/tarballs/
  │   → observer-web（private）整包拷贝构建产物形态 → <staging>/observer-web/
  └── manifest.json + BOOTSTRAP.toml → os.replace(staging, out_dir)
```

纯 stdlib + ``uv``/``pnpm``/``git`` 子进程；失败整 staging 清理（out 要么完整要么不存在）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from packaging.utils import InvalidWheelFilename, canonicalize_name, parse_wheel_filename
from packaging.version import Version

from ghrah_toolchain import __version__
from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.materialize import (
    CATALOG_FILE,
    LEGACY_ENTRY_POINT,
    RUNTIME_PYTHON,
    _venv_entry,
    _venv_python,
    pnpm_command,
    runtime_python,
)
from ghrah_toolchain.release import (
    RELEASE_ARTIFACT_SCHEMA,
    RELEASE_FILE,
    WEB_DIRECTORY,
    ReleaseComponent,
    ReleasePlan,
    asset_digests,
    probe_command,
    release_sha256,
    render_release,
    resolve_release,
    verify_release,
)

logger = logging.getLogger(__name__)

# 包管理面常量（测试以 fixtures 小仓 monkeypatch 重定向）
# 顺序 = monorepo 组件 depends_on 的拓扑序：ghrah-kernel 不依赖任何内部组件，
# 与 ghrah-plugin 同处最前端；其后的 protocol 依赖 plugin，core/subject 依赖
# protocol，subject 再汇合 core/plugin/taskstore。
PYTHON_PACKAGES = (
    "ghrah-kernel",
    "ghrah-core",
    "ghrah-protocol",
    "ghrah-plugin",
    "ghrah-taskstore",
    "ghrah-subject",
)
# webui 构建序 = 依赖拓扑序：
#   protocol → plugin-registry → observer-core → mock-server → observer-web
# mock-server 是测试工具（private），但必须先于 observer-web 构建：observer-web
# 的 `vue-tsc --noEmit` 覆盖整个 ``src/**/*.ts``（含 *.spec.ts），spec 从
# ``@ghrah/mock-server`` 取 fixture；``git archive`` 的干净检出没有 dist/（被
# .gitignore 忽略），缺它类型检查直接 TS2307（与 webui ``scripts/build.sh`` 同序）。
WEBUI_PACKAGES = (
    "@ghrah/protocol",
    "@ghrah/plugin-registry",
    "@ghrah/observer-core",
    "@ghrah/mock-server",
    "@ghrah/observer-web",
)
# 打包面 = 运行时闭包三包；observer-web 与 mock-server 均为 private，不 pack
WEBUI_PACK_TARBALLS = (
    "@ghrah/protocol",
    "@ghrah/plugin-registry",
    "@ghrah/observer-core",
)
OBSERVER_WEB_COPY = ("dist", "public", "locales", "package.json")
WEBUI_ROOT_DIR = "ghrah-observer-webui"
OBSERVER_WEB_PACKAGE_DIR = "observer-web"
MANIFEST_SCHEMA_VERSION = 1

# 验证面常量（fixtures 小仓映射到自有 import 面/入口）
VERIFY_IMPORTS = (
    "import ghrah.core, ghrah.protocol, ghrah.subject, ghrah.plugin, ghrah.taskstore, ghrah_kernel"
)


@dataclass(frozen=True)
class BuildResult:
    """构建产物摘要（CLI 展示与测试断言面）。"""

    out_dir: Path
    source_commit: str
    wheels: list[str]
    tarballs: list[str]
    pins_file: Path
    catalog: Path | None
    distro: str | None


# ── 子进程与哈希辅助 ─────────────────────────────────────────


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cp = subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        # 子进程（pnpm/uv）输出 UTF-8；中文 Windows 缺省 GBK 解码会崩读线程
        # （stderr 变 None → 报错信息丢失），显式钉 UTF-8 + 容错替换。
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and cp.returncode != 0:
        # 两路都收：pnpm 把脚本回显（$ vue-tsc ...）放 stderr、真正报错放 stdout，
        # 只用 stderr 会把最关键的诊断信息吞掉。
        detail = "\n".join(
            part for part in (cp.stderr.strip()[-2000:], cp.stdout.strip()[-2000:]) if part
        )
        raise BuildError(f"命令失败({cp.returncode}): {' '.join(str(c) for c in cmd)}\n{detail}")
    return cp


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _rmtree(path: Path) -> None:
    """递归删除，兼容 Windows 长路径（MAX_PATH）。

    pnpm 在源树内生成的 ``node_modules/.pnpm`` 深嵌套路径会超过 Windows
    260 字限量，裸 ``shutil.rmtree`` 会抛 ``FileNotFoundError``(WinError 3)
    且删不掉；Windows 下改用 ``\\\\?\\`` 扩展长度路径前缀（绝对路径）。
    """
    if os.name == "nt" and not str(path).startswith("\\\\?\\"):
        shutil.rmtree("\\\\?\\" + str(Path(path).resolve()))
    else:
        shutil.rmtree(path)


# ── 构建流程 ─────────────────────────────────────────────────


def normalize_commit(repo: Path, ref: str) -> str:
    """归一化候选 ref → 完整 commit sha（``rev-parse --verify <x>^{commit}`` peel）。"""
    cp = _run(["git", "-C", str(repo), "rev-parse", "--verify", f"{ref}^{{commit}}"], check=False)
    if cp.returncode != 0 or not cp.stdout.strip():
        raise BuildError(
            f"无法找到指定的源码版本: {ref!r}（{cp.stderr.strip() or '分支、标签或提交不存在'}）"
        )
    return cp.stdout.strip()


def read_source_commit(tree: Path) -> str | None:
    """读产物树 ``BOOTSTRAP.toml`` 的 ``source_commit``（纯文件身份，零 git）。

    文件缺失 / 解析失败 / 缺键 → ``None``（调用方决定回退策略）。
    """
    bootstrap = Path(tree) / "BOOTSTRAP.toml"
    if not bootstrap.is_file():
        return None
    try:
        data = tomllib.loads(bootstrap.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError, OSError:
        return None
    commit = data.get("bootstrap", {}).get("source_commit")
    return str(commit) if commit else None


def build_artifacts(
    repo: Path, commit: str, *, out_dir: Path, distro: str | None = None
) -> BuildResult:
    """从源仓固定 commit 构建发行物树并原子落位 ``out_dir``。

    staging 目录全程隔离，成功后 :func:`os.replace`；失败清理 staging、
    ``out_dir`` 保持不存在（要么完整要么不存在）。

    ``distro`` 是**发行版名**（区别于 ``dev`` 子命令里同名的实例名）；
    缺省取清单的 ``workspace.default_distro``。未显式选择发行版时，旧源码
    仍可生成无 catalog 的产物。
    """
    # 两个路径在此处归一为绝对路径，否则 staging 下的 src 也是相对的，
    # 而 _build_webui 以 cwd=src 调 `pnpm --dir=<相对路径>`——相对路径会以
    # src 为基准再拼一次，变成 src/src/... 而报「No such file or directory」。
    # 缺省 out_dir（<repo>/dist/toolchain/<sha>）在 --repo 给相对路径时同样中招。
    repo = Path(repo).resolve()
    out_dir = Path(out_dir).resolve()
    sha = normalize_commit(repo, commit)
    if out_dir.exists() and any(out_dir.iterdir()):
        raise BuildError(f"构建结果目录已存在且非空: {out_dir}（如需重建请先移除）")
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = out_dir.parent / f"{out_dir.name}.tmp-{os.getpid()}"
    if staging.exists():
        _rmtree(staging)
    staging.mkdir(parents=True)
    try:
        result = _build_into(repo, sha, staging, distro=distro)
        if out_dir.exists():  # 仅空目录（非空已在上方拒绝）；清掉再原子落位
            out_dir.rmdir()
        os.replace(staging, out_dir)
    except BaseException:
        try:
            _rmtree(staging)
        except OSError:
            shutil.rmtree(staging, ignore_errors=True)
        raise
    return replace(result, out_dir=out_dir)


def _build_into(repo: Path, sha: str, staging: Path, *, distro: str | None) -> BuildResult:
    wheels_dir = staging / "wheels"
    tarballs_dir = staging / "tarballs"
    src = _archive_source(repo, sha, staging)
    plan = resolve_release(src, distro)
    catalog_file, distro_name = None, None
    if plan is not None:
        distro_name = plan.name
    elif distro is None and _is_legacy_source(src):
        logger.info("旧版源码不含代内目录声明，沿用旧入口解析")
    else:
        catalog_file, distro_name = _write_catalog(src, staging, distro=distro)
    interpreter = _source_python(src)
    if plan is None:
        wheel_files = _build_wheels(src, wheels_dir)
        pins_file = _export_pins(src, wheels_dir)
        tarball_entries = _build_webui(src, tarballs_dir, staging)
    else:
        wheel_files, pins_file, tarball_entries = build_release_payload(src, staging, plan)
    _rmtree(src)  # 产物树不含源码 checkout（纯产物）
    _write_bootstrap(staging, sha)
    _write_manifest(
        staging,
        sha,
        wheel_files,
        pins_file,
        tarball_entries,
        interpreter=interpreter,
        catalog_file=catalog_file,
        plan=plan,
    )
    return BuildResult(
        out_dir=staging,
        source_commit=sha,
        wheels=[w.name for w in wheel_files],
        tarballs=[t.name for t, _, _ in tarball_entries],
        pins_file=pins_file.relative_to(staging),
        catalog=catalog_file.relative_to(staging) if catalog_file is not None else None,
        distro=distro_name,
    )


def _source_python(src: Path) -> str:
    pin = src / ".python-version"
    version = pin.read_text(encoding="utf-8").strip() if pin.is_file() else RUNTIME_PYTHON
    return runtime_python({"python": {"interpreter": version}})


def _is_legacy_source(src: Path) -> bool:
    """识别尚未引入 catalog 声明的历史源码。"""
    from ghrah_toolchain.manifest import ManifestError, _load, load_manifest

    manifest = src / "ghrah.toml"
    if not manifest.exists() and not manifest.is_symlink():
        return True
    try:
        distros = _load(manifest).get("distro")
        if not isinstance(distros, dict) or any(
            not isinstance(item, dict) or "system" in item or "identity" in item
            for item in distros.values()
        ):
            return False
        workspace = load_manifest(manifest)
    except ManifestError, OSError, ValueError:
        return False  # 交给 catalog 汇总并报告错误
    return "default_distro" in workspace.data["workspace"]


def _render_catalog(catalog: dict) -> str:
    return json.dumps(catalog, ensure_ascii=False, indent=2) + "\n"


def _write_catalog(src: Path, staging: Path, *, distro: str | None) -> tuple[Path, str]:
    """汇总 catalog 并写入 ``staging/catalog.json``（pretty JSON）。

    ``CatalogError`` 直接向上抛：诊断已逐行 render，CLI 负责整份打印并返回 3。
    """
    from ghrah_toolchain.catalog import build_catalog

    catalog = build_catalog(src, distro=distro)
    target = staging / CATALOG_FILE
    target.write_text(_render_catalog(catalog), encoding="utf-8", newline="")
    return target, str(catalog["distro"])


def _archive_source(repo: Path, sha: str, staging: Path) -> Path:
    """``git archive`` → ``<staging>/src/``（tarfile 解包，不依赖系统 tar）。"""
    src_tar = staging / "src.tar"
    _run(["git", "-C", str(repo), "archive", "--format=tar", f"--output={src_tar}", sha])
    src = staging / "src"
    src.mkdir(parents=True)
    with tarfile.open(src_tar) as tf:
        try:
            tf.extractall(src, filter="data")
        except TypeError:  # Python <3.12 无 filter 参数
            tf.extractall(src)
    src_tar.unlink()
    return src


def _build_wheels(src: Path, wheels_dir: Path) -> list[Path]:
    """逐包 ``uv build --wheel``（根 pyproject 是 legacy backend，整仓构建失败）。"""
    wheels_dir.mkdir(parents=True)
    for pkg in PYTHON_PACKAGES:
        _build_wheel(src / pkg, wheels_dir)
    wheels = sorted(wheels_dir.glob("*.whl"))
    if not wheels:
        raise BuildError(f"未生成任何 Python 安装包（.whl）: {wheels_dir}")
    return wheels


def _build_wheel(package_dir: Path, out: Path) -> None:
    if not package_dir.is_dir():
        raise BuildError(f"源码中缺少 Python 包目录: {package_dir}")
    _run(
        [
            "uv",
            "build",
            str(package_dir),
            "--wheel",
            f"--out-dir={out}",
            "--no-create-gitignore",
        ]
    )


def build_release_wheel(src: Path, wheels_dir: Path, component: ReleaseComponent) -> Path:
    """构建并核对所声明的 wheel，供发行构建和 dev 共用。"""
    with tempfile.TemporaryDirectory(prefix=".wheel-", dir=wheels_dir) as tmp:
        staging = Path(tmp)
        _build_wheel(src / component.path, staging)
        built = list(staging.glob("*.whl"))
        if len(built) != 1:
            raise BuildError(f"{component.id}: 应生成一个 wheel，实际生成 {len(built)} 个")
        try:
            name, version, _, _ = parse_wheel_filename(built[0].name)
        except InvalidWheelFilename as exc:
            raise BuildError(f"{component.id}: wheel 文件名无效: {built[0].name}") from exc
        if (name, version) != (canonicalize_name(component.member), Version(component.version)):
            raise BuildError(f"{component.id}: wheel 身份与清单不符: {built[0].name}")
        target = wheels_dir / built[0].name
        os.replace(built[0], target)
        return target


def build_release_payload(
    src: Path, staging: Path, plan: ReleasePlan
) -> tuple[list[Path], Path, list[tuple[Path, str, str]]]:
    """依清单构建运行时 wheel、前端包和页面，并导出运行依赖锁。"""
    wheels_dir = staging / "wheels"
    wheels_dir.mkdir(parents=True)
    wheels = [build_release_wheel(src, wheels_dir, component) for component in plan.wheels]
    pins = _export_release_pins(src, wheels_dir, plan.wheels)

    pnpm = pnpm_command()
    _run(pnpm + ["install", "--frozen-lockfile"], cwd=src)
    tarball_dir = staging / "tarballs"
    tarball_dir.mkdir()
    tarballs: list[tuple[Path, str, str]] = []
    for component in plan.components:
        if component.backend != "pnpm":
            continue
        _run(pnpm + ["--filter", component.member, "run", "build"], cwd=src)
        package_dir = src / component.path
        if component.delivery == "tarball":
            before = set(tarball_dir.glob("*.tgz"))
            _run(
                pnpm + [f"--dir={package_dir}", "pack", f"--pack-destination={tarball_dir}"],
                cwd=src,
            )
            produced = set(tarball_dir.glob("*.tgz")) - before
            if len(produced) != 1:
                raise BuildError(f"{component.id}: 应生成一个 tarball，实际生成 {len(produced)} 个")
            tarballs.append((produced.pop(), component.member, component.version))
        elif component.delivery == "web":
            _copy_release_web(package_dir, staging / WEB_DIRECTORY, component.assets)
    (staging / RELEASE_FILE).write_text(render_release(plan.record()), encoding="utf-8")
    return wheels, pins, tarballs


def _export_release_pins(src: Path, wheels_dir: Path, wheels: tuple[ReleaseComponent, ...]) -> Path:
    # uv 的 --extra 作用于这次 export 选中的所有包。分组保证只启用声明的 extra。
    groups: dict[tuple[str, ...], list[str]] = {}
    for component in wheels:
        groups.setdefault(tuple(sorted(component.extras)), []).append(component.member)
    frozen: set[str] = set()
    for extras, packages in groups.items():
        exported = _run(
            [
                "uv",
                "export",
                "--locked",
                "--no-dev",
                "--no-emit-project",
                "--no-emit-workspace",
                "--no-header",
                "--no-annotate",
                f"--project={src}",
                *[arg for member in packages for arg in ("--package", member)],
                *[arg for extra in extras for arg in ("--extra", extra)],
            ]
        ).stdout.strip()
        if exported:
            # uv 将一个依赖的所有哈希放在缩进的续行里。
            frozen.update(re.split(r"\n(?=\S)", exported))
    pins = wheels_dir / "pins.txt"
    pins.write_text("".join(f"{entry}\n" for entry in sorted(frozen)), encoding="utf-8")
    return pins


def _copy_release_web(source: Path, target: Path, assets: tuple[str, ...]) -> None:
    for asset in assets:
        path = source / asset
        dest = target / asset
        if path.is_symlink() or not path.resolve().is_relative_to(source.resolve()):
            raise BuildError(f"Web 资产路径无效: {path}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if path.is_dir():
            shutil.copytree(path, dest, symlinks=True)
        elif path.is_file():
            shutil.copy2(path, dest)
        else:
            raise BuildError(f"缺少声明的 Web 资产: {path}")


def _export_pins(src: Path, wheels_dir: Path) -> Path:
    """``uv export --frozen`` → ``wheels/pins.txt``（仅第三方闭包；安装期零解析）。

    ``--no-emit-project/--no-emit-workspace`` 排除根项目与各包自身（它们来自
    wheels）；``--no-dev`` 排除开发组——pin 集是运行时闭包。
    """
    pins = wheels_dir / "pins.txt"
    _run(
        [
            "uv",
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--no-emit-workspace",
            f"--project={src}",
            f"--output-file={pins}",
        ]
    )
    if not pins.is_file() or not pins.read_text(encoding="utf-8").strip():
        raise BuildError(f"导出的依赖版本清单为空: {pins}")
    return pins


def _build_webui(src: Path, tarballs_dir: Path, staging: Path) -> list[tuple[Path, str, str]]:
    """webui：install → 按依赖序逐包 build → pack 三包；observer-web 拷贝产物形态。

    pnpm workspace 根 = 源仓根（pnpm-workspace.yaml 在 monorepo 根，非 webui
    子目录）；不用根 ``build`` 脚本（含 vscode-extension，超出运行时闭包）。
    mock-server 只构建不打包：它是 observer-web 类型检查的 fixture 依赖
    （spec 文件 import），不进运行时闭包。
    返回 [(tarball, name, version)]——name/version 从各包 package.json 权威读取
    （文件名解析对 ``0.2.0-alpha.0`` 类预发布版本不可靠）。
    """
    if not (src / "pnpm-workspace.yaml").is_file():
        raise BuildError(f"源树缺少 pnpm-workspace.yaml: {src}")
    webui = src / WEBUI_ROOT_DIR
    if not webui.is_dir():
        raise BuildError(f"源码中缺少前端目录: {webui}")
    _run(pnpm_command() + ["install", "--frozen-lockfile"], cwd=src)
    for pkg in WEBUI_PACKAGES:
        _run(pnpm_command() + ["--filter", pkg, "run", "build"], cwd=src)
    tarballs_dir.mkdir(parents=True)
    entries: list[tuple[Path, str, str]] = []
    for pkg in WEBUI_PACK_TARBALLS:
        # pnpm pack 不支持 --filter（非递归命令）；--dir 直指包目录
        pkg_dir = webui / "packages" / pkg.rsplit("/", 1)[-1]
        _run(
            pnpm_command() + [f"--dir={pkg_dir}", "pack", f"--pack-destination={tarballs_dir}"],
            cwd=src,
        )
        meta = json.loads((pkg_dir / "package.json").read_text(encoding="utf-8"))
        produced = [t for t in tarballs_dir.glob("*.tgz") if t not in [e[0] for e in entries]]
        if len(produced) != 1:
            raise BuildError(f"前端安装包数量不符合预期（{pkg}）: {[t.name for t in produced]}")
        entries.append((produced[0], str(meta["name"]), str(meta["version"])))
    observer_src = webui / "packages" / OBSERVER_WEB_PACKAGE_DIR
    observer_dst = staging / "observer-web"
    observer_dst.mkdir(parents=True)
    copied: list[str] = []
    for item in OBSERVER_WEB_COPY:
        s = observer_src / item
        if item == "package.json":
            if s.is_file():
                shutil.copy2(s, observer_dst / s.name)
                copied.append(s.name)
        elif s.is_dir():
            shutil.copytree(s, observer_dst / item)
            copied.append(f"{item}/")
    if "package.json" not in copied:
        raise BuildError(f"observer-web 拷贝失败：缺少 package.json: {observer_src}")
    tarballs = entries
    if not tarballs:
        raise BuildError(f"未生成任何前端安装包（.tgz）: {tarballs_dir}")
    return tarballs


def _write_bootstrap(staging: Path, sha: str) -> None:
    built_at = datetime.now(UTC).isoformat(timespec="seconds")
    text = (
        "[bootstrap]\n"
        f'source_commit = "{sha}"\n'
        f'built_at = "{built_at}"\n'
        f'builder = "ghrah-toolchain {__version__}"\n'
    )
    (staging / "BOOTSTRAP.toml").write_text(text, encoding="utf-8")


def _write_manifest(
    staging: Path,
    sha: str,
    wheels: list[Path],
    pins_file: Path,
    tarballs: list[tuple[Path, str, str]],
    *,
    interpreter: str = "3.11",
    catalog_file: Path | None = None,
    plan: ReleasePlan | None = None,
) -> None:
    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "source_commit": sha,
        "python": {
            "interpreter": interpreter,
            "wheels": [
                {
                    "name": _wheel_name(w.name),
                    "version": _wheel_version(w.name),
                    "file": f"wheels/{w.name}",
                    "sha256": _sha256_file(w),
                }
                for w in wheels
            ],
            "pins_file": "wheels/pins.txt",
            "pins_sha256": _sha256_file(pins_file),
        },
        "web": {
            "tarballs": [
                {
                    "name": name,
                    "version": version,
                    "file": f"tarballs/{t.name}",
                    "sha256": _sha256_file(t),
                }
                for t, name, version in tarballs
            ],
            "observer_web": {"files": _observer_web_listing(staging)},
        },
    }
    if catalog_file is not None:
        # 代内目录的摘要与 wheels 条目同风格：文件字节的 sha256
        manifest["catalog"] = {
            "file": CATALOG_FILE,
            "sha256": _sha256_file(catalog_file),
        }
    if plan is not None:
        manifest["schema_version"] = RELEASE_ARTIFACT_SCHEMA
        manifest["release"] = {"file": RELEASE_FILE, "sha256": _sha256_file(staging / RELEASE_FILE)}
        manifest["web"]["observer_web"]["sha256"] = asset_digests(staging)
        verify_release(staging, manifest)
    (staging / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _wheel_name(whl: str) -> str:
    return whl.split("-", 1)[0].replace("_", "-")


def _wheel_version(whl: str) -> str:
    return whl.split("-")[1]


def _observer_web_listing(staging: Path) -> list[str]:
    observer = staging / "observer-web"
    return sorted(
        f"{child.name}/" if child.is_dir() else child.name for child in observer.iterdir()
    )


# ── 验证 ─────────────────────────────────────────────────────


def verify_artifacts(out_dir: Path) -> None:
    """把产物树当黑盒验证：清单完整 → 全新 venv 安装 → import 冒烟 + 入口存在。"""
    out_dir = Path(out_dir)
    manifest_path = out_dir / "manifest.json"
    if not manifest_path.is_file():
        raise BuildError(f"缺少 manifest.json: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise BuildError(f"构建文件清单必须是对象: {manifest_path}")
    if release_sha256(out_dir, manifest):
        record, wheels, pins = verify_release(out_dir, manifest)
        _verify_python_env(manifest, wheels, pins, record["host"], record)
        logger.info("构建结果检查通过: %s", out_dir)
        return
    for entry in manifest["python"]["wheels"] + manifest["web"]["tarballs"]:
        p = out_dir / entry["file"]
        if not p.is_file():
            raise BuildError(f"清单条目缺失: {entry['file']}")
        actual = _sha256_file(p)
        if actual != entry["sha256"]:
            raise BuildError(
                f"sha256 不符: {entry['file']}（清单 {entry['sha256'][:12]}… 实测 {actual[:12]}…）"
            )
    pins = out_dir / manifest["python"]["pins_file"]
    if not pins.is_file():
        raise BuildError(f"缺少依赖版本清单: {pins}")
    if _sha256_file(pins) != manifest["python"]["pins_sha256"]:
        raise BuildError(f"依赖版本清单的校验值不符: {pins}")

    entry_point = _verify_catalog(out_dir, manifest)

    wheels = sorted((out_dir / "wheels").glob("*.whl"))
    _verify_python_env(manifest, wheels, pins, entry_point)
    logger.info("构建结果检查通过: %s", out_dir)


def _verify_python_env(
    manifest: dict, wheels: list[Path], pins: Path, entry_point: str, record: dict | None = None
) -> None:
    with tempfile.TemporaryDirectory(prefix="bootloader-verify-") as td:
        venv = Path(td) / "venv"
        py = _venv_python(venv)
        _run(["uv", "venv", "--python", runtime_python(manifest), str(venv)])
        install = ["uv", "pip", "install", f"--python={py}"]
        if record is not None:
            install.append("--no-deps")
        install += [str(w) for w in wheels]
        install += ["-r", str(pins)]
        _run(install)
        if record is not None:
            _run(["uv", "pip", "check", f"--python={py}"])
        _run(probe_command(py, record) if record is not None else [str(py), "-c", VERIFY_IMPORTS])
        server = _venv_entry(venv, entry_point)
        if not server.exists():
            raise BuildError(f"缺少后端启动程序: {server}")
        # 入口存在性校验即可：真实入口 main() 不解析参数（--help 会直接启动
        # 服务器占端口），拉起冒烟属 boot 域验证，不在构建验证面


def _verify_catalog(out_dir: Path, manifest: dict) -> str:
    """校验 catalog 三件事并返回宿主入口名（新代不再有硬编码入口常量）。

    1. ``manifest["catalog"]`` 指向的文件存在且摘要相符；
    2. 文件本身通过 ``catalog-v1.json``（identity 经离线 registry 解析）；
    3. 摘要可重算且与文件内 ``digest`` 一致——不得只信文件里的值。

    入口名从 ``catalog.host.command[0]`` 推导：验证面与启动面共用同一份事实。
    旧代（无 catalog 条目）另作处理，见 :func:`_verify_catalog` 开头的回落。
    """
    from ghrah_toolchain.catalog import catalog_digest
    from ghrah_toolchain.manifest import _validate

    catalog_path = out_dir / CATALOG_FILE
    if "catalog" not in manifest:
        if catalog_path.exists() or catalog_path.is_symlink():
            raise BuildError("manifest.json 缺少现有 catalog.json 的条目")
        # 旧代兼容：清单未声明 system 时代目录里没有 catalog，验收回落到既有
        # 入口名。这不是放水——没有 catalog 就没有「新入口」可言，启动侧也
        # 仍走旧路径。启动面收敛到 catalog 是另一批的事。
        logger.info("manifest.json 无 catalog 条目：按旧代处理，沿用 %s 验收", LEGACY_ENTRY_POINT)
        return LEGACY_ENTRY_POINT
    entry = manifest["catalog"]
    if not isinstance(entry, dict) or entry.get("file") != CATALOG_FILE:
        raise BuildError("manifest.json 的 catalog 条目必须指向 catalog.json")
    if not catalog_path.is_file():
        raise BuildError(f"清单指向的 catalog 缺失: {catalog_path}")
    actual = _sha256_file(catalog_path)
    if actual != entry.get("sha256"):
        raise BuildError(
            f"catalog sha256 不符（清单 {str(entry.get('sha256'))[:12]}… 实测 {actual[:12]}…）"
        )

    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    _validate(catalog, "catalog", catalog_path)
    if catalog_digest(catalog) != catalog.get("digest"):
        raise BuildError("catalog 的 digest 与重算值不符（文件被改写或摘要算法漂移）")

    command = catalog.get("host", {}).get("command") or []
    if not command:
        raise BuildError("catalog.host.command 为空；构建期不猜测宿主入口")
    return str(command[0])
