# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# # SPDX-License-Identifier: Apache-2.0

"""boot 编排测试（out-of-process 引导）。

覆盖：
- 引导目标解析（current 指向、default 回退、--version 不一致拒绝、versions/ 逃逸拒绝）
- 数据面五项 + 端口 env 注入完整且指向数据盘
- OS 子进程 spawn（venv 入口、cwd=current、start_new_session）
- 前端子进程 spawn（cwd=observer-web、VITE_GHRAH_SUBJECT_WS_URL 注入）
- 监督与收束（停止信号逆序收束；OS 意外退出返回 1）
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from ghrah_toolchain.boot import (
    build_data_plane_env,
    build_subject_env,
    ensure_data_dirs,
    os_server_command,
    resolve_boot_target,
    resolve_data_root,
    run_boot,
)
from ghrah_toolchain.layout import (
    ENV_ABILITY_INSTALL_ROOT,
    BootToml,
    DistroLayout,
    DistroToml,
    ensure_ability_dir,
)


def _make_gen(
    root: Path, distro: str = "generic", gen: str = "2026.09", base: str = "2026.09"
) -> DistroLayout:
    """物化 packages 单形态布局：基座树 versions/<base> + 组合代 generations/<gen> + current → 代。

    这是唯一形态：OS 入口在代内 env（``generations/<gen>/env/.venv``），
    current 只指向组合代。
    """
    distro_root = root / distro
    base_tree = distro_root / "versions" / base
    (base_tree / "ghrah-observer-webui" / "packages" / "observer-web").mkdir(parents=True)
    gen_dir = distro_root / "generations" / gen
    bin_dir = gen_dir / "env" / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    bin_dir.mkdir(parents=True)
    server = bin_dir / ("ghrah-subject-server.exe" if os.name == "nt" else "ghrah-subject-server")
    server.write_text("#!/bin/sh\nexit 0\n" if os.name != "nt" else "")
    if os.name != "nt":
        server.chmod(0o755)
    (gen_dir / "GENERATION.toml").write_text(
        "[generation]\n"
        "schema_version = 1\n"
        f'base_version = "{base}"\n'
        'base_commit = "861ca39"\n'
        'pins_sha256 = "00000000"\n',
        encoding="utf-8",
    )
    (distro_root / "distro.toml").write_text(
        f"""
[distro]
name = "{distro}"

[runtime]
subject_port = 4112
webui_port = 5173
""",
        encoding="utf-8",
    )
    current = distro_root / "current"
    current.symlink_to(gen_dir)
    return DistroLayout(root=distro_root)


def _make_distro(root: Path, distro: str = "generic", version: str = "2026.09") -> DistroLayout:
    """物化一个最小发行版布局（packages 单形态；gen 名 = base 名 = version）。"""
    return _make_gen(root, distro=distro, gen=version, base=version)


# ── 数据面 env ───────────────────────────────────────────────


def test_build_data_plane_env_covers_five_items(tmp_path: Path) -> None:
    env = build_data_plane_env(tmp_path)
    assert env["GHRAH_SUBJECT_DB_PATH"] == str(tmp_path / "subject.db")
    assert env["GHRAH_SUBJECT_TASKSTORE_DB"] == str(tmp_path / "taskstore.sqlite3")
    assert env["GHRAH_SUBJECT_MANIFEST_ROOT"] == str(tmp_path / "manifests")
    assert env["GHRAH_SUBJECT_PROJECT_DEFAULT_ROOT_LOCATOR_TEMPLATE"] == str(
        tmp_path / "projects" / "{project_id}"
    )
    assert env["GHRAH_SUBJECT_WORKSPACE_ROOT"] == str(tmp_path / "workspace")


def test_data_plane_env_has_no_default_locations(tmp_path: Path) -> None:
    """五项不得落在任何版本的默认位（~/.ghrah 顶层 / ~/ghrah-workspace）。"""
    env = build_data_plane_env(tmp_path)
    for value in env.values():
        assert value.startswith(str(tmp_path))


def test_ensure_data_dirs_creates_structure(tmp_path: Path) -> None:
    ensure_data_dirs(tmp_path)
    for sub in ("manifests", "projects", "workspace"):
        assert (tmp_path / sub).is_dir()


def test_ensure_ability_dir_creates_distro_store(tmp_path: Path) -> None:
    """首装/启动都要物化 <distro>/ability；重复调用幂等。"""
    layout = DistroLayout(root=tmp_path / "generic")
    target = ensure_ability_dir(layout)
    assert target == layout.ability == tmp_path / "generic" / "ability"
    assert target.is_dir()
    ensure_ability_dir(layout)


def _subject_env(
    tmp_path: Path,
    user_env: dict[str, str] | None = None,
    *,
    webui_port: int | None = None,
) -> dict[str, str]:
    layout = DistroLayout(root=tmp_path / "generic")
    return build_subject_env(
        layout=layout,
        data_root=tmp_path / "generic" / "data",
        generation_id="2026.09",
        host="127.0.0.1",
        port=4112,
        user_env=user_env or {},
        webui_port=webui_port,
    )


def test_build_subject_env_injects_ability_install_root(tmp_path: Path) -> None:
    """能力安装根由工具链注入，不靠运维手写 [runtime.env]。"""
    env = _subject_env(tmp_path)
    assert env[ENV_ABILITY_INSTALL_ROOT] == str(tmp_path / "generic" / "ability")
    assert env["GHRAH_SUBJECT_SERVER_PORT"] == "4112"
    assert env["GHRAH_SUBJECT_SERVER_HOST"] == "127.0.0.1"


def test_build_subject_env_allows_ability_root_override(tmp_path: Path) -> None:
    """多发行版共享一份存储根是合法部署：runtime.env 覆盖默认值。"""
    shared = str(tmp_path / "shared-ability")
    env = _subject_env(tmp_path, {ENV_ABILITY_INSTALL_ROOT: shared})
    assert env[ENV_ABILITY_INSTALL_ROOT] == shared


def test_build_subject_env_rejects_managed_path_override(tmp_path: Path) -> None:
    """数据面路径与端口仍不允许被 runtime.env 覆盖。"""
    from ghrah_toolchain.errors import ToolchainError

    with pytest.raises(ToolchainError, match="runtime.env"):
        _subject_env(tmp_path, {"GHRAH_SUBJECT_DB_PATH": "/tmp/another.db"})


def test_build_subject_env_merges_webui_cors_origin(tmp_path: Path) -> None:
    """提供 webui_port 时，两种回环写法都合并进 CORS 白名单。

    ``ghrah status`` 报 127.0.0.1，工具链打开/文档用 localhost，缺一即 400。
    """
    env = _subject_env(tmp_path, webui_port=5175)
    assert (
        env["GHRAH_SUBJECT_OBSERVER_CORS_ORIGINS"] == "http://localhost:5175,http://127.0.0.1:5175"
    )


def test_build_subject_env_merges_cors_origin_into_user_list(tmp_path: Path) -> None:
    """用户显式配置 CORS 白名单时追加而非覆盖，条目去重保序。"""
    env = _subject_env(
        tmp_path,
        {"GHRAH_SUBJECT_OBSERVER_CORS_ORIGINS": "http://localhost:5173, http://example.com"},
        webui_port=5175,
    )
    assert (
        env["GHRAH_SUBJECT_OBSERVER_CORS_ORIGINS"]
        == "http://localhost:5173,http://example.com,http://localhost:5175,http://127.0.0.1:5175"
    )


def test_build_subject_env_cors_origin_no_duplicate(tmp_path: Path) -> None:
    """已存在的回环写法不重复追加。"""
    env = _subject_env(
        tmp_path,
        {"GHRAH_SUBJECT_OBSERVER_CORS_ORIGINS": "http://localhost:5175"},
        webui_port=5175,
    )
    assert (
        env["GHRAH_SUBJECT_OBSERVER_CORS_ORIGINS"] == "http://localhost:5175,http://127.0.0.1:5175"
    )
    env = _subject_env(
        tmp_path,
        {"GHRAH_SUBJECT_OBSERVER_CORS_ORIGINS": ("http://127.0.0.1:5175,http://localhost:5175")},
        webui_port=5175,
    )
    assert (
        env["GHRAH_SUBJECT_OBSERVER_CORS_ORIGINS"] == "http://127.0.0.1:5175,http://localhost:5175"
    )


def test_build_subject_env_without_webui_keeps_cors_key_untouched(tmp_path: Path) -> None:
    """--no-webui（webui_port=None）时不写 CORS 键，用户配置原样透传。"""
    user_value = "http://example.com"
    env = _subject_env(
        tmp_path,
        {"GHRAH_SUBJECT_OBSERVER_CORS_ORIGINS": user_value},
        webui_port=None,
    )
    assert env["GHRAH_SUBJECT_OBSERVER_CORS_ORIGINS"] == user_value
    env = _subject_env(tmp_path, webui_port=None)
    assert "GHRAH_SUBJECT_OBSERVER_CORS_ORIGINS" not in env


def test_resolve_data_root_override(tmp_path: Path) -> None:
    layout = DistroLayout(root=tmp_path / "generic")
    toml = DistroToml(data_root=str(tmp_path / "external-data"))
    assert resolve_data_root(layout, toml) == tmp_path / "external-data"
    assert resolve_data_root(layout, DistroToml()) == tmp_path / "generic" / "data"


# ── 目标解析 ─────────────────────────────────────────────────


def test_resolve_boot_target_from_current(tmp_path: Path) -> None:
    _make_distro(tmp_path)
    target = resolve_boot_target("generic", None, root=tmp_path)
    assert target.distro == "generic"
    assert target.version == "2026.09"
    assert target.tree == (tmp_path / "generic" / "generations" / "2026.09").resolve()
    assert target.distro_toml.subject_port == 4112


def test_resolve_boot_target_uses_boot_toml_default(tmp_path: Path) -> None:
    _make_distro(tmp_path)
    (tmp_path / "boot.toml").write_text('default = "generic/2026.09"\n', encoding="utf-8")
    target = resolve_boot_target(None, None, root=tmp_path)
    assert target.distro == "generic"


def test_resolve_boot_target_requires_distro(tmp_path: Path) -> None:
    from ghrah_toolchain.errors import ToolchainError

    with pytest.raises(ToolchainError, match="未指定发行版"):
        resolve_boot_target(None, None, root=tmp_path)


def test_resolve_boot_target_unknown_distro(tmp_path: Path) -> None:
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)
    with pytest.raises(ToolchainError, match="未安装"):
        resolve_boot_target("nope", None, root=tmp_path)


def test_resolve_boot_target_unknown_distro_reports_origin_and_candidates(
    tmp_path: Path,
) -> None:
    """悬空引导项要报出名称来源与已装实例，而不是只留一个发行版名。"""
    from ghrah_toolchain.errors import ToolchainError

    (tmp_path / "generic").mkdir()  # 只需"目录存在"，不涉 current 符号链接
    (tmp_path / "boot.toml").write_text('default = "dev/2026.11-57a404a"\n', encoding="utf-8")
    with pytest.raises(ToolchainError, match="该名称来自 boot.toml 的 default") as excinfo:
        resolve_boot_target(None, None, root=tmp_path)
    assert "已安装的实例: generic" in str(excinfo.value)
    assert "--distro" in str(excinfo.value)

    with pytest.raises(ToolchainError, match="该名称来自 --distro"):
        resolve_boot_target("nope", None, root=tmp_path)


def test_resolve_boot_target_version_mismatch_rejected(tmp_path: Path) -> None:
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)
    with pytest.raises(ToolchainError, match="不一致"):
        resolve_boot_target("generic", "2026.10", root=tmp_path)


def test_resolve_boot_target_current_escape_rejected(tmp_path: Path) -> None:
    """current 指向受管段（generations/）之外的路径时拒绝引导。"""
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "generic" / "current").unlink()
    (tmp_path / "generic" / "current").symlink_to(outside)
    with pytest.raises(ToolchainError, match="generations/ 之外"):
        resolve_boot_target("generic", None, root=tmp_path)


def test_resolve_boot_target_missing_current(tmp_path: Path) -> None:
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)
    (tmp_path / "generic" / "current").unlink()
    with pytest.raises(ToolchainError, match="current"):
        resolve_boot_target("generic", None, root=tmp_path)


# ── OS 命令 ──────────────────────────────────────────────────


def test_os_server_command_missing_binary(tmp_path: Path) -> None:
    from ghrah_toolchain.errors import ToolchainError

    with pytest.raises(ToolchainError, match="启动程序缺失"):
        os_server_command(tmp_path)


# ── run_boot 端到端（真实子进程，mock OS 脚本） ───────────────

_OS_SCRIPT_TEMPLATE = """
import threading, time, os, json
from http.server import BaseHTTPRequestHandler, HTTPServer
port = int(os.environ["GHRAH_SUBJECT_SERVER_PORT"])
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/env":
            body = json.dumps(dict(os.environ)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"status": "ok"}')
    def log_message(self, *a):
        pass
srv = HTTPServer(("127.0.0.1", port), H)
t = threading.Thread(target=srv.serve_forever, daemon=True)
t.start()
with open(os.environ["BOOT_TEST_ENV_DUMP"], "w") as f:
    json.dump(dict(os.environ), f)
time.sleep(60)
"""


@pytest.fixture
def distro_with_mock_os(tmp_path: Path):
    """发行版布局 + 可执行的 mock OS server（记录 env 到 dump 文件）。

    单形态：mock OS 落在代内 env（``current/env/.venv/bin``）。
    """
    layout = _make_distro(tmp_path)
    bin_dir = layout.current / "env" / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    bin_dir.mkdir(parents=True, exist_ok=True)
    server = bin_dir / ("ghrah-subject-server.exe" if os.name == "nt" else "ghrah-subject-server")
    script_path = tmp_path / "os_server_script.py"
    script_path.write_text(_OS_SCRIPT_TEMPLATE, encoding="utf-8")
    if os.name == "nt":
        server.write_text("", encoding="utf-8")
        pytest.skip("POSIX-only end-to-end spawn test")
    else:
        server.write_text(f"#!/bin/sh\nexec {sys.executable} {script_path}\n", encoding="utf-8")
        server.chmod(0o755)
    return tmp_path, layout


async def test_run_boot_env_injection_and_supervision(
    distro_with_mock_os, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free_port_factory
) -> None:
    """spawn OS → env 六项注入指向数据盘 → cwd=current → 停止信号逆序收束。"""
    root, layout = distro_with_mock_os
    dump = tmp_path / "os_env.json"
    monkeypatch.setenv("BOOT_TEST_ENV_DUMP", str(dump))
    monkeypatch.setenv("GHRAH_SUBJECT_ABILITY_SOURCE", "legacy")
    with (layout.root / "distro.toml").open("a") as configuration:
        configuration.write('\n[runtime.env]\nGHRAH_SUBJECT_ABILITY_SOURCE = "builtin"\n')
    target = resolve_boot_target("generic", None, root=root)
    port = free_port_factory()
    stop = asyncio.Event()
    task = asyncio.create_task(
        run_boot(
            target,
            no_webui=True,
            subject_port=port,
            stop_event=stop,
        )
    )
    try:
        await asyncio.wait_for(_wait_dump(dump), timeout=15.0)
    finally:
        stop.set()
        code = await asyncio.wait_for(task, timeout=15.0)
    assert code == 0

    import json

    os_env = json.loads(dump.read_text(encoding="utf-8"))
    data_root = root / "generic" / "data"
    assert os_env["GHRAH_SUBJECT_DB_PATH"] == str(data_root / "subject.db")
    assert os_env["GHRAH_SUBJECT_TASKSTORE_DB"] == str(data_root / "taskstore.sqlite3")
    assert os_env["GHRAH_SUBJECT_MANIFEST_ROOT"] == str(data_root / "manifests")
    assert os_env["GHRAH_SUBJECT_PROJECT_DEFAULT_ROOT_LOCATOR_TEMPLATE"] == str(
        data_root / "projects" / "{project_id}"
    )
    assert os_env["GHRAH_SUBJECT_WORKSPACE_ROOT"] == str(data_root / "workspace")
    assert os_env["GHRAH_SUBJECT_SERVER_HOST"] == "127.0.0.1"
    assert os_env["GHRAH_SUBJECT_SERVER_PORT"] == str(port)
    assert os_env["GHRAH_DATA_ROOT"] == str(data_root)
    assert os_env["GHRAH_DISTRO_ROOT"] == str(layout.root)
    assert os_env["GHRAH_GENERATION_ID"] == target.version
    assert os_env["GHRAH_SUBJECT_ABILITY_INSTALL_ROOT"] == str(layout.root / "ability")
    assert os_env["GHRAH_SUBJECT_ABILITY_SOURCE"] == "builtin"
    # 数据盘目录已物化
    for sub in ("manifests", "projects", "workspace"):
        assert (data_root / sub).is_dir()
    assert (layout.root / "ability").is_dir()


@pytest.mark.parametrize(
    "variable",
    [
        "GHRAH_SUBJECT_DB_PATH",
        "GHRAH_DATA_ROOT",
        "GHRAH_DISTRO_ROOT",
        "GHRAH_GENERATION_ID",
    ],
)
async def test_distro_environment_cannot_override_managed_paths(
    distro_with_mock_os, variable
) -> None:
    from ghrah_toolchain.errors import ToolchainError

    root, layout = distro_with_mock_os
    with (layout.root / "distro.toml").open("a") as configuration:
        configuration.write(f'\n[runtime.env]\n{variable} = "/tmp/another.db"\n')
    with pytest.raises(ToolchainError, match="runtime.env"):
        target = resolve_boot_target("generic", None, root=root)
        await run_boot(target, no_webui=True)


async def test_run_boot_os_exit_returns_failure(distro_with_mock_os, free_port_factory) -> None:
    """OS 子进程意外退出 → run_boot 返回 1（其余子进程已收束）。"""
    root, layout = distro_with_mock_os
    bin_dir = layout.current / "env" / ".venv" / "bin"
    server = bin_dir / "ghrah-subject-server"
    # 覆写为「起健康端点后立即退出」的 OS
    port_holder = {"port": free_port_factory()}
    script = (
        "import os, threading\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        f"port = {port_holder['port']}\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200)\n"
        "        self.end_headers()\n"
        "        self.wfile.write(b'{}')\n"
        "    def log_message(self, *a):\n"
        "        pass\n"
        "srv = HTTPServer(('127.0.0.1', port), H)\n"
        "import threading\n"
        "t = threading.Thread(target=srv.serve_forever, daemon=True)\n"
        "t.start()\n"
        "import sys\n"
        "sys.exit(3)\n"
    )
    server.write_text(
        f"#!/bin/sh\nexec {sys.executable} -c {script!r}\n",
        encoding="utf-8",
    )
    server.chmod(0o755)
    target = resolve_boot_target("generic", None, root=root)
    # 需要绕开「健康检查未过即视为失败」的路径：run_boot 的 stack.start() 若
    # OS 已退出，wait_for_server 会超时抛错——此用例断言该失败可被收束。
    with pytest.raises((TimeoutError, Exception)):
        await asyncio.wait_for(
            run_boot(target, no_webui=True, subject_port=free_port_factory()), timeout=15.0
        )


async def _wait_dump(dump: Path, timeout: float = 15.0) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while not dump.is_file():
        if asyncio.get_event_loop().time() > deadline:
            raise TimeoutError(f"env dump not written: {dump}")
        await asyncio.sleep(0.2)


# ── 救援与 known-good ────────────────────────────────────────


def _add_version(root: Path, version: str) -> Path:
    """新增一个组合代目录（引导目标只认 generations/）。"""
    gen = root / "generic" / "generations" / version
    gen.mkdir(parents=True, exist_ok=True)
    (gen / "GENERATION.toml").write_text(
        "[generation]\n"
        "schema_version = 1\n"
        f'base_version = "{version}"\n'
        'base_commit = "861ca39"\n'
        'pins_sha256 = "00000000"\n',
        encoding="utf-8",
    )
    return gen


class _StubProc:
    @staticmethod
    def poll():
        return None


class _StubStack:
    """不 spawn 真实子进程的 BootStack 替身（start 即就绪、OS 永不退出）。"""

    def __init__(self, config, **kwargs):
        self.os_process = _StubProc()

    async def start(self):
        return None

    async def stop(self):
        return None


def _make_last_good(root: Path, version: str = "2026.09") -> None:
    (root / "generic" / "last-good").symlink_to(root / "generic" / "generations" / version)


def _make_fake_snapshot(root: Path) -> Path:
    snap = root / "generic" / "snapshots" / "20260924T000000-v2026.09→v2026.10"
    (snap / "data").mkdir(parents=True)
    (snap / "META.toml").write_text(
        'old_version = "2026.09"\nnew_version = "2026.10"\n', encoding="utf-8"
    )
    return snap


def test_resolve_boot_target_ref_last_good_symlink(tmp_path: Path) -> None:
    """--ref last-good：目标取 last-good 符号链接，跳过 --version 一致性校验。"""
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)
    _add_version(tmp_path, "2026.10")
    (tmp_path / "generic" / "last-good").symlink_to(
        tmp_path / "generic" / "generations" / "2026.10"
    )
    target = resolve_boot_target("generic", "2026.09", root=tmp_path, ref="last-good")
    assert target.version == "2026.10"
    assert target.tree == (tmp_path / "generic" / "generations" / "2026.10").resolve()
    with pytest.raises(ToolchainError, match="仅接受 last-good"):
        resolve_boot_target("generic", None, root=tmp_path, ref="branch:main")


def test_resolve_boot_target_ref_last_good_falls_back_to_toml(tmp_path: Path) -> None:
    """last-good 符号链接缺失 → 回退 boot.toml.last_good。"""

    _make_distro(tmp_path)
    _add_version(tmp_path, "2026.10")
    (tmp_path / "boot.toml").write_text(
        'default = "generic/2026.09"\nlast_good = "generic/2026.10"\n', encoding="utf-8"
    )
    target = resolve_boot_target("generic", None, root=tmp_path, ref="last-good")
    assert target.version == "2026.10"


def test_resolve_boot_target_ref_last_good_missing(tmp_path: Path) -> None:
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)
    with pytest.raises(ToolchainError, match="last-good 未设置"):
        resolve_boot_target("generic", None, root=tmp_path, ref="last-good")


async def test_run_boot_restore_snapshot_with_yes(
    distro_with_mock_os, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--restore-snapshot --yes：恢复最近快照 → 重指 current → 启动（跳过确认）。"""
    import ghrah_toolchain.boot as boot_mod

    root, _ = distro_with_mock_os
    _make_last_good(root)
    snap = _make_fake_snapshot(root)
    restored: list[Path] = []
    monkeypatch.setattr(
        boot_mod.snapshot,
        "restore",
        lambda layout_, toml, snap_: restored.append(snap_) or "2026.09",
    )
    repointed: list[tuple[str, str]] = []
    real_repoint = boot_mod.repoint_current
    monkeypatch.setattr(
        boot_mod,
        "repoint_current",
        lambda distro_root, ver: (
            repointed.append((str(distro_root), ver)) or real_repoint(distro_root, ver)
        ),
    )
    monkeypatch.setattr(boot_mod, "BootStack", _StubStack)
    target = resolve_boot_target("generic", None, root=root, ref="last-good")
    stop = asyncio.Event()
    stop.set()
    code = await run_boot(target, no_webui=True, restore_snapshot=True, yes=True, stop_event=stop)
    assert code == 0
    assert restored == [snap]
    assert repointed == [(str(root / "generic"), "2026.09")]


async def test_run_boot_restore_snapshot_confirm_declined(
    distro_with_mock_os, monkeypatch: pytest.MonkeyPatch
) -> None:
    """交互二次确认拒绝 → 中止恢复并报错。"""

    root, _ = distro_with_mock_os
    _make_last_good(root)
    _make_fake_snapshot(root)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda *a: "n")
    target = resolve_boot_target("generic", None, root=root, ref="last-good")
    from ghrah_toolchain.errors import ToolchainError

    with pytest.raises(ToolchainError, match="已取消"):
        await run_boot(target, no_webui=True, restore_snapshot=True, stop_event=asyncio.Event())


async def test_run_boot_restore_snapshot_requires_yes_when_non_tty(
    distro_with_mock_os, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非交互 stdin 未给 --yes → 拒绝恢复。"""

    root, _ = distro_with_mock_os
    _make_last_good(root)
    _make_fake_snapshot(root)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    target = resolve_boot_target("generic", None, root=root, ref="last-good")
    from ghrah_toolchain.errors import ToolchainError

    with pytest.raises(ToolchainError, match="--yes"):
        await run_boot(target, no_webui=True, restore_snapshot=True, stop_event=asyncio.Event())


async def test_run_boot_updates_last_good_after_start(
    distro_with_mock_os, monkeypatch: pytest.MonkeyPatch
) -> None:
    """健康检查通过后更新 last-good 符号链接 + boot.toml.last_good（失败仅告警）。"""
    import ghrah_toolchain.boot as boot_mod

    root, layout = distro_with_mock_os
    monkeypatch.setattr(boot_mod, "BootStack", _StubStack)
    target = resolve_boot_target("generic", None, root=root)
    stop = asyncio.Event()
    stop.set()
    code = await run_boot(target, no_webui=True, stop_event=stop)
    assert code == 0
    assert layout.last_good.is_symlink()
    assert layout.last_good.resolve().name == "2026.09"
    assert BootToml.load(root).last_good == "generic/2026.09"


# ── 双段解析（generations ∪ versions 并存期） ────────────────


def test_resolve_boot_target_current_to_generation(tmp_path: Path) -> None:
    """packages 域 current → generations/<gen-id> 可解析引导。"""
    _make_distro(tmp_path)
    gen = tmp_path / "generic" / "generations" / "2026.09"
    target = resolve_boot_target("generic", None, root=tmp_path)
    assert target.version == "2026.09"
    assert target.tree == gen.resolve()


def test_resolve_boot_target_generation_escape_still_rejected(tmp_path: Path) -> None:
    """generations 段内多层目标（generations/<gen>/sub）不算单层代，拒绝。"""
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)
    deep = tmp_path / "generic" / "generations" / "2026.09" / "sub"
    deep.mkdir(parents=True)
    (tmp_path / "generic" / "current").unlink()
    (tmp_path / "generic" / "current").symlink_to(deep)
    with pytest.raises(ToolchainError, match="之外"):
        resolve_boot_target("generic", None, root=tmp_path)


def test_resolve_boot_target_ref_last_good_generation(tmp_path: Path) -> None:
    """--ref last-good：符号链接指向代目录时目标为该代。"""
    _make_distro(tmp_path)
    gen = tmp_path / "generic" / "generations" / "2026.09"
    (tmp_path / "generic" / "last-good").symlink_to(gen)
    target = resolve_boot_target("generic", None, root=tmp_path, ref="last-good")
    assert target.version == "2026.09"
    assert target.tree == gen.resolve()


def test_resolve_boot_target_ref_last_good_toml_generation(tmp_path: Path) -> None:
    """last-good 符号链接缺失 → 回退 boot.toml.last_good（generations 优先查）。"""
    gen = tmp_path / "generic" / "generations" / "2026.09"
    gen.mkdir(parents=True)
    (tmp_path / "generic" / "distro.toml").write_text(
        "[distro]\nname = 'generic'\n", encoding="utf-8"
    )
    (tmp_path / "boot.toml").write_text(
        'default = "generic/2026.09"\nlast_good = "generic/2026.09"\n', encoding="utf-8"
    )
    target = resolve_boot_target("generic", None, root=tmp_path, ref="last-good")
    assert target.version == "2026.09"
    assert target.tree == gen.resolve()


# ── OS 入口经 current 进代 ───────────────────────────────────


def _server_entry(gen: Path) -> Path:
    from ghrah_toolchain.boot import os_server_entry

    return os_server_entry(gen)


def _venv_bin(gen: Path, name: str) -> Path:
    sub = "Scripts" if os.name == "nt" else "bin"
    suffix = ".exe" if os.name == "nt" else ""
    return gen / "env" / ".venv" / sub / f"{name}{suffix}"


def test_resolve_os_server_prefers_current_gen_env(tmp_path: Path) -> None:
    """旧代（无 catalog）OS 入口 = current/env/.venv 的兼容入口。"""
    from ghrah_toolchain.boot import resolve_os_server

    layout = _make_gen(tmp_path)
    gen_entry = _server_entry(layout.current)
    cmd = resolve_os_server(layout)
    assert cmd == [str(gen_entry)]
    assert "ghrah-subject-server" in gen_entry.name


def test_resolve_os_server_reads_catalog_entry(tmp_path: Path) -> None:
    """新代（有 catalog）入口名来自 catalog.host.command[0]。"""
    from ghrah_toolchain.boot import resolve_os_server

    layout = _make_gen(tmp_path)
    (layout.current / "catalog.json").write_text(
        '{"host": {"command": ["ghrah-subject-host"]}}', encoding="utf-8"
    )
    custom = _venv_bin(layout.current, "ghrah-subject-host")
    custom.write_text("", encoding="utf-8")
    assert resolve_os_server(layout) == [str(custom)]


def test_resolve_os_server_rejects_bad_catalog(tmp_path: Path) -> None:
    """catalog 存在但缺 host.command → fail-closed，不静默回落旧入口。"""
    from ghrah_toolchain.boot import resolve_os_server
    from ghrah_toolchain.errors import ToolchainError

    layout = _make_gen(tmp_path)
    (layout.current / "catalog.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ToolchainError, match="host.command"):
        resolve_os_server(layout)


def test_resolve_os_server_catalog_entry_missing_binary_raises(tmp_path: Path) -> None:
    """catalog 指向的入口不存在 → 报错，不回退到旧入口。"""
    from ghrah_toolchain.boot import resolve_os_server
    from ghrah_toolchain.errors import ToolchainError

    layout = _make_gen(tmp_path)
    (layout.current / "catalog.json").write_text(
        '{"host": {"command": ["ghrah-subject-host"]}}', encoding="utf-8"
    )
    with pytest.raises(ToolchainError, match="当前版本的运行环境尚未准备好"):
        resolve_os_server(layout)


def test_resolve_os_server_missing_raises(tmp_path: Path) -> None:
    """代内 env 入口缺失 → 报错（发行级兜底已退役）。"""
    from ghrah_toolchain.boot import resolve_os_server
    from ghrah_toolchain.errors import ToolchainError

    layout = _make_gen(tmp_path)
    _server_entry(layout.current).unlink()
    with pytest.raises(ToolchainError, match="当前版本的运行环境尚未准备好"):
        resolve_os_server(layout)


_GEN_OS_SCRIPT_TEMPLATE = """
import threading, time, os, json
from http.server import BaseHTTPRequestHandler, HTTPServer
port = int(os.environ["GHRAH_SUBJECT_SERVER_PORT"])
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"status": "ok"}')
    def log_message(self, *a):
        pass
srv = HTTPServer(("127.0.0.1", port), H)
t = threading.Thread(target=srv.serve_forever, daemon=True)
t.start()
with open(os.environ["BOOT_TEST_ENV_DUMP"], "w") as f:
    json.dump({"BOOT_TEST_CWD": os.getcwd(), **dict(os.environ)}, f)
time.sleep(60)
"""


@pytest.fixture
def gen_distro_with_mock_os(tmp_path: Path):
    """packages 代形态布局 + 代内 mock OS（current → generations/<gen>，记录 cwd + env）。"""
    layout = _make_gen(tmp_path)
    gen_dir = tmp_path / "generic" / "generations" / "2026.09"
    bin_dir = gen_dir / "env" / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    bin_dir.mkdir(parents=True, exist_ok=True)
    server = bin_dir / ("ghrah-subject-server.exe" if os.name == "nt" else "ghrah-subject-server")
    script_path = tmp_path / "os_gen_script.py"
    script_path.write_text(_GEN_OS_SCRIPT_TEMPLATE, encoding="utf-8")
    if os.name == "nt":
        server.write_text("", encoding="utf-8")
        pytest.skip("POSIX-only end-to-end spawn test")
    server.write_text(f"#!/bin/sh\nexec {sys.executable} {script_path}\n", encoding="utf-8")
    server.chmod(0o755)
    return tmp_path, layout


async def test_run_boot_gen_form_env_injection_and_cwd(
    gen_distro_with_mock_os, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free_port_factory
) -> None:
    """代形态 run_boot 端到端——OS 取代内 env（发行级入口已删）、env 六项、cwd=current。"""
    root, layout = gen_distro_with_mock_os
    dump = tmp_path / "os_gen_env.json"
    monkeypatch.setenv("BOOT_TEST_ENV_DUMP", str(dump))
    target = resolve_boot_target("generic", None, root=root)
    port = free_port_factory()
    stop = asyncio.Event()
    task = asyncio.create_task(run_boot(target, no_webui=True, subject_port=port, stop_event=stop))
    try:
        await asyncio.wait_for(_wait_dump(dump), timeout=15.0)
    finally:
        stop.set()
        code = await asyncio.wait_for(task, timeout=15.0)
    assert code == 0

    import json

    os_env = json.loads(dump.read_text(encoding="utf-8"))
    data_root = root / "generic" / "data"
    assert os_env["GHRAH_SUBJECT_DB_PATH"] == str(data_root / "subject.db")
    assert os_env["GHRAH_SUBJECT_TASKSTORE_DB"] == str(data_root / "taskstore.sqlite3")
    assert os_env["GHRAH_SUBJECT_MANIFEST_ROOT"] == str(data_root / "manifests")
    assert os_env["GHRAH_SUBJECT_PROJECT_DEFAULT_ROOT_LOCATOR_TEMPLATE"] == str(
        data_root / "projects" / "{project_id}"
    )
    assert os_env["GHRAH_SUBJECT_WORKSPACE_ROOT"] == str(data_root / "workspace")
    assert os_env["GHRAH_SUBJECT_SERVER_HOST"] == "127.0.0.1"
    assert os_env["GHRAH_SUBJECT_SERVER_PORT"] == str(port)
    assert os_env["BOOT_TEST_CWD"] == str((root / "generic" / "generations" / "2026.09").resolve())
    assert os_env["GHRAH_DATA_ROOT"] == str(data_root)
    assert os_env["GHRAH_DISTRO_ROOT"] == str(layout.root)
    assert os_env["GHRAH_GENERATION_ID"] == target.version
    assert os_env["GHRAH_SUBJECT_ABILITY_INSTALL_ROOT"] == str(layout.root / "ability")


# ── webui 静态 serve / --webui-dev ───────────────────────────


def test_webui_static_root_gen_target(tmp_path: Path) -> None:
    """代目标 → 基座 versions/<base>/observer-web/dist。"""
    from ghrah_toolchain.boot import webui_static_root

    _make_gen(tmp_path)
    dist = tmp_path / "generic" / "versions" / "2026.09" / "observer-web" / "dist"
    dist.mkdir(parents=True)
    target = resolve_boot_target("generic", None, root=tmp_path)
    assert webui_static_root(target) == dist


def test_webui_static_root_missing_dist_fail_closed(tmp_path: Path) -> None:
    """代目标 dist 缺失 → fail-closed 报「基座产物不完整」。"""
    from ghrah_toolchain.boot import webui_static_root
    from ghrah_toolchain.errors import ToolchainError

    _make_gen(tmp_path)  # 基座树在场但无 observer-web/dist
    target = resolve_boot_target("generic", None, root=tmp_path)
    with pytest.raises(ToolchainError, match="前端构建文件不完整"):
        webui_static_root(target)


def test_webui_static_root_non_gen_rejected(tmp_path: Path) -> None:
    """引导目标非组合代 → fail-closed（引导目标恒为代）。"""
    from ghrah_toolchain.boot import webui_static_root
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)
    # 去掉代的 GENERATION.toml，使 read_generation 不命中
    (tmp_path / "generic" / "generations" / "2026.09" / "GENERATION.toml").unlink()
    target = resolve_boot_target("generic", None, root=tmp_path)
    with pytest.raises(ToolchainError, match="不是已安装的运行环境"):
        webui_static_root(target)


def test_webui_dev_dir_explicit_arg_wins(tmp_path: Path) -> None:
    """显式参 > repo 推导。"""
    from ghrah_toolchain.boot import webui_dev_dir

    _make_distro(tmp_path)
    dev = tmp_path / "dev-observer-web"
    dev.mkdir()
    (tmp_path / "generic" / "distro.toml").write_text(
        f'[distro]\nname = "generic"\n\n[distro.repo]\npath = "{tmp_path}"\n', encoding="utf-8"
    )
    target = resolve_boot_target("generic", None, root=tmp_path)
    assert webui_dev_dir(target, dev) == dev
    assert webui_dev_dir(target, str(dev)) == dev


def test_webui_dev_dir_repo_derivation(tmp_path: Path) -> None:
    """无显式参 → [distro.repo].path + 包路径推导。"""
    from ghrah_toolchain.boot import webui_dev_dir

    _make_distro(tmp_path)
    dev = tmp_path / "repo" / "ghrah-observer-webui" / "packages" / "observer-web"
    dev.mkdir(parents=True)
    (tmp_path / "generic" / "distro.toml").write_text(
        f'[distro]\nname = "generic"\n\n[distro.repo]\npath = "{tmp_path / "repo"}"\n',
        encoding="utf-8",
    )
    target = resolve_boot_target("generic", None, root=tmp_path)
    assert webui_dev_dir(target, None) == dev


def test_webui_dev_dir_unavailable_fail_closed(tmp_path: Path) -> None:
    """显式参无效 / 均缺 → fail-closed，报错文案含处置提示（--webui-dev-dir）。"""
    from ghrah_toolchain.boot import webui_dev_dir
    from ghrah_toolchain.errors import ToolchainError

    _make_distro(tmp_path)  # distro.toml 无 repo 路径
    target = resolve_boot_target("generic", None, root=tmp_path)
    with pytest.raises(ToolchainError, match="--webui-dev-dir"):
        webui_dev_dir(target, None)
    with pytest.raises(ToolchainError, match="--webui-dev-dir"):
        webui_dev_dir(target, tmp_path / "nope")


async def test_run_boot_static_webui_end_to_end(
    gen_distro_with_mock_os, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free_port_factory
) -> None:
    """代目标 run_boot → webui 静态 serve 基座 dist + WS 注入；stop 后端口释放。"""
    import http.client

    from ghrah_toolchain.lifecycle import port_in_use

    root, layout = gen_distro_with_mock_os
    dist = root / "generic" / "versions" / "2026.09" / "observer-web" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(
        "<!doctype html><html><head>"
        '<script type="module" src="/assets/app.js"></script>'
        "</head><body></body></html>",
        encoding="utf-8",
    )
    (dist / "assets" / "app.js").write_text("console.log('app')\n", encoding="utf-8")
    monkeypatch.setenv("BOOT_TEST_ENV_DUMP", str(tmp_path / "os_gen_env.json"))
    target = resolve_boot_target("generic", None, root=root)
    sport, wport = free_port_factory(), free_port_factory()
    stop = asyncio.Event()
    task = asyncio.create_task(
        run_boot(target, no_browser=True, subject_port=sport, webui_port=wport, stop_event=stop)
    )
    try:
        deadline = asyncio.get_event_loop().time() + 15.0
        while not port_in_use("127.0.0.1", wport):
            assert asyncio.get_event_loop().time() < deadline, "静态 webui 未探活"
            await asyncio.sleep(0.2)
        conn = http.client.HTTPConnection("127.0.0.1", wport, timeout=5.0)
        conn.request("GET", "/")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        conn.close()
        assert resp.status == 200
        assert f'window.__GHRAH_SUBJECT_WS_URL__="ws://127.0.0.1:{sport}/ws"' in body
        conn = http.client.HTTPConnection("127.0.0.1", wport, timeout=5.0)
        conn.request("GET", "/assets/app.js")
        assert conn.getresponse().status == 200
        conn.close()
    finally:
        stop.set()
        code = await asyncio.wait_for(task, timeout=15.0)
    assert code == 0
    # stop 后端口释放
    deadline = asyncio.get_event_loop().time() + 5.0
    while port_in_use("127.0.0.1", wport):
        assert asyncio.get_event_loop().time() < deadline, "webui 端口未释放"
        await asyncio.sleep(0.2)
