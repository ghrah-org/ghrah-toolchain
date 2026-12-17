# SPDX-License-Identifier: Apache-2.0
"""通过固定 Git 源码验证组件计划和多种真实制品。"""

from __future__ import annotations

import json
import os
import platform
import shutil
import struct
import subprocess
import sys
from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest

from ghrah_toolchain import component_build
from ghrah_toolchain.cli import main
from ghrah_toolchain.component import load_component
from ghrah_toolchain.component_build import build_component, verify_component_artifacts
from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.manifest import ManifestError
from ghrah_toolchain.native_artifact import host_target, verify_native

HEADER = 'schema = 2\nid = "probe"\nversion = "0.1.0a0"\n'
HEADER_V3 = 'kind = "component"\nschema = 3\nid = "probe"\nversion = "0.1.0-alpha.0"\n'
ASSET = """
[artifacts.asset]
kind = "assets"
path = "payload"
"""
NATIVE = """
[tasks.compile]
phase = "build"
backend = "command"
argv = ["cc", "-c", "probe.c", "-o", "probe.o"]
tools = { cc = "" }

[tasks.archive]
phase = "build"
backend = "command"
argv = ["ar", "rcs", "libprobe.a", "probe.o"]
depends_on = ["compile"]
tools = { ar = "" }

[tasks.link]
phase = "build"
backend = "command"
argv = ["cc", "main.c", "libprobe.a", "-o", "probe"]
depends_on = ["archive"]

[tasks.smoke]
phase = "check"
backend = "command"
argv = ["./probe"]
depends_on = ["link"]

[artifacts.library]
kind = "library"
task = "archive"
path = "libprobe.a"

[artifacts.program]
kind = "executable"
task = "link"
path = "probe"

[providers.probe]
provider = "probe"
kind = "probe"
entry = { artifact = "program" }
config = "asset"

[providers.probe.schemes.probe]
contract = "example.probe/v1"
actions = ["read"]
"""


def _git(repo: Path, *args: str) -> str:
    command = ["git", "-C", str(repo), *args]
    return subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "--quiet")
    return root


def _commit(repo: Path, manifest: str, *, header: str = HEADER, **files: str | bytes) -> str:
    (repo / "component.toml").write_text(header + manifest, encoding="utf-8")
    for name, value in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(value, bytes):
            target.write_bytes(value)
        else:
            target.write_text(value, encoding="utf-8")
    _git(repo, "add", ".")
    _git(
        repo,
        "-c",
        "user.name=Probe",
        "-c",
        "user.email=probe@example.test",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        "Probe",
    )
    return _git(repo, "rev-parse", "HEAD")


def test_check_metadata_and_asset_build_use_explicit_entry(repo, tmp_path, monkeypatch, capsys):
    commit = _commit(repo, ASSET, payload="fixed input")
    monkeypatch.setenv("GHRAH_HOME", str(tmp_path / "ghrah"))
    assert main(["metadata", "--component-manifest", str(repo / "component.toml")]) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["scope"] == "component"
    assert envelope["data"]["task_order"] == []
    (repo / "payload").write_text("uncommitted", encoding="utf-8")
    out = tmp_path / "output"
    assert (
        main(
            [
                "build",
                "--repo",
                str(repo),
                "--ref",
                f"commit:{commit}",
                "--component-manifest",
                "component.toml",
                "--out",
                str(out),
            ]
        )
        == 0
    )
    record = verify_component_artifacts(out)
    path = out / record["artifacts"]["asset"]["path"]
    assert path.read_text(encoding="utf-8") == "fixed input"
    path.write_text("tampered", encoding="utf-8")
    with pytest.raises(BuildError, match="artifacts.asset"):
        verify_component_artifacts(out)


@pytest.mark.parametrize(
    ("manifest", "pattern"),
    [
        (ASSET.replace('kind = "assets"', 'kind = "wheel"'), "artifacts.asset.kind"),
        (ASSET.replace('kind = "assets"', 'kind = "package"'), "format"),
        (ASSET.replace('path = "payload"', 'path = "../payload"'), "artifacts.asset.path"),
        (ASSET + NATIVE.replace('depends_on = ["archive"]', 'depends_on = ["smoke"]'), "后置阶段"),
        (
            ASSET + NATIVE.replace('depends_on = ["compile"]', 'depends_on = ["link"]'),
            "依赖成环",
        ),
    ],
)
def test_component_diagnostics(repo, manifest, pattern):
    _commit(repo, manifest)
    with pytest.raises(ManifestError, match=pattern):
        load_component(repo / "component.toml")


@pytest.mark.skipif(not (shutil.which("cc") and shutil.which("ar")), reason="需要 C 编译工具")
def test_native_deliverables_and_service_configuration(repo, tmp_path):
    commit = _commit(
        repo,
        ASSET + NATIVE,
        payload='value = "local"\n',
        **{
            "probe.c": "int probe(void) { return 7; }\n",
            "main.c": "int probe(void); int main(void) { return probe() != 7; }\n",
        },
    )
    out = tmp_path / "output"
    build_component(repo, commit, "component.toml", out)
    moved = out.rename(tmp_path / "relocated")
    result = verify_component_artifacts(moved)
    program = moved / result["artifacts"]["program"]["path"]
    library = moved / result["artifacts"]["library"]["path"]
    assert os.access(program, os.X_OK)
    subprocess.run([program], cwd=tmp_path, check=True)
    relinked = tmp_path / "relinked"
    subprocess.run(["cc", repo / "main.c", library, "-o", relinked], cwd=tmp_path, check=True)
    subprocess.run([relinked], cwd=tmp_path, check=True)
    assert result["providers"]["probe"]["config"] == "asset"
    config = moved / result["artifacts"]["asset"]["path"]
    assert config.read_text(encoding="utf-8") == 'value = "local"\n'


def test_failed_check_does_not_publish(repo, tmp_path):
    check = f"""
[tasks.test]
phase = "check"
backend = "command"
argv = [{json.dumps(sys.executable)}, "-c", "raise SystemExit(5)"]
"""
    commit = _commit(repo, ASSET + check, payload="configured")
    out = tmp_path / "output"
    with pytest.raises(BuildError, match=r"tasks.test \(check\)"):
        build_component(repo, commit, "component.toml", out)
    assert not out.exists()
    assert list(tmp_path.iterdir()) == [repo]


def test_concurrent_build_preserves_single_complete_output(repo, tmp_path):
    commit = _commit(repo, ASSET, payload="configured")
    out = tmp_path / "output"

    def attempt():
        try:
            build_component(repo, commit, "component.toml", out)
        except BuildError:
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: attempt(), range(2))) == [False, True]
    assert verify_component_artifacts(out)["commit"] == commit


@pytest.mark.integration
@pytest.mark.skipif(not all(map(shutil.which, ("uv", "pnpm", "node"))), reason="需要 uv 和 pnpm")
@pytest.mark.parametrize("schema", [2, 3])
def test_uv_package_and_pnpm_asset_in_one_component(repo, tmp_path, schema):
    manifest = """
[tasks.python]
phase = "build"
backend = "uv"
cwd = "python"
member = "component-probe"

[tasks.web]
phase = "build"
backend = "pnpm"
cwd = "web"
member = "component-probe-web"

[tasks.web-alias]
phase = "build"
backend = "pnpm"
cwd = "web"
member = "component-probe-web"

[artifacts.package]
kind = "package"
format = "wheel"
task = "python"
path = "dist/*.whl"

[artifacts.frontend]
kind = "assets"
task = "web-alias"
path = "index.html"
"""
    pyproject = """
[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "component-probe"
version = "0.1.0"

[tool.setuptools]
py-modules = ["component_probe"]
"""
    package_json = {
        "name": "component-probe-web",
        "private": True,
        "scripts": {"build": "node ./build.mjs"},
    }
    commit = _commit(
        repo,
        manifest if schema == 2 else manifest.replace("dist/*.whl", "*.whl"),
        header=HEADER if schema == 2 else HEADER_V3,
        **{
            "python/pyproject.toml": pyproject,
            "python/component_probe.py": "VALUE = 7\n",
            "web/package.json": json.dumps(package_json),
            "web/build.mjs": "import {writeFileSync} from 'node:fs';"
            "import {join} from 'node:path';"
            "const output = process.env.GHRAH_BUILD_OUTPUT ?? '.';"
            "writeFileSync(join(output, 'index.html'), '<p>component</p>');",
        },
    )
    out = tmp_path / "output"
    result = build_component(repo, commit, "component.toml", out)
    assert result["tasks"]["web-alias"]["executed_as"] == ("web" if schema == 2 else "web-alias")
    package = result["artifacts"]["package"]
    assert (package["kind"], package["format"], package["version"]) == ("package", "wheel", "0.1.0")
    frontend = out / result["artifacts"]["frontend"]["path"]
    assert frontend.read_text(encoding="utf-8") == "<p>component</p>"
    target = tmp_path / "installed"
    subprocess.run(
        ["uv", "pip", "install", "--no-deps", "--target", target, out / package["path"]],
        check=True,
    )
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import component_probe; "
            "assert component_probe.VALUE == 7",
            target,
        ],
        check=True,
    )


@pytest.mark.skipif(not shutil.which("sh"), reason="需要 POSIX shell")
def test_v3_task_outputs_are_isolated_on_repeat_builds(repo, tmp_path):
    manifest = ""
    for name in ("first", "second"):
        write = json.dumps(f'printf %s {name} > "$GHRAH_BUILD_OUTPUT/payload"')
        manifest += f"""
[tasks.{name}]
phase = "build"
backend = "command"
argv = ["sh", "-c", {write}]

[artifacts.{name}]
kind = "assets"
task = "{name}"
path = "payload"
"""
    commit = _commit(repo, manifest, header=HEADER_V3, payload="stale")
    records = []
    for iteration in range(2):
        out = tmp_path / f"out-{iteration}"
        result = build_component(repo, commit, "component.toml", out)
        records.append(verify_component_artifacts(out))
        for name, artifact in result["artifacts"].items():
            assert artifact["task"] == name
            assert artifact["source"] == "payload"
            assert (out / artifact["path"]).read_text() == name
    assert records[0] == records[1]


@pytest.mark.skipif(not shutil.which("true"), reason="需要 true")
def test_v3_stale_source_file_cannot_satisfy_task_output(repo, tmp_path):
    manifest = """
[tasks.prepare]
phase = "prepare"
backend = "command"
argv = ["true"]

[artifacts.asset]
kind = "assets"
task = "prepare"
path = "payload"
"""
    commit = _commit(repo, manifest, header=HEADER_V3, payload="stale")
    out = tmp_path / "out"
    with pytest.raises(BuildError, match="artifacts.asset.*实际有 0 项"):
        build_component(repo, commit, "component.toml", out)
    assert not out.exists()


@pytest.mark.skipif(not shutil.which("sh"), reason="需要 POSIX shell")
def test_v3_preflight_reports_all_missing_tools_before_execution(repo, tmp_path):
    marker = tmp_path / "ran"
    write = json.dumps(f'touch "{marker}"')
    manifest = f"""
[tasks.prepare]
phase = "prepare"
backend = "command"
argv = ["sh", "-c", {write}]

[tasks.compile]
phase = "build"
backend = "command"
argv = ["ghrah-test-missing-compiler"]

[tasks.verify]
phase = "check"
backend = "command"
argv = ["ghrah-test-missing-verifier"]
"""
    commit = _commit(repo, manifest + ASSET, header=HEADER_V3, payload="fixed")
    with pytest.raises(BuildError, match=r"(?s)tasks.compile.*tasks.verify"):
        build_component(repo, commit, "component.toml", tmp_path / "out")
    assert not marker.exists()


@pytest.mark.skipif(
    not (sys.platform == "linux" and all(map(shutil.which, ("cc", "ar")))),
    reason="需要 Linux C 编译和归档工具",
)
def test_v3_build_and_run_native_deliverable(repo, tmp_path):
    compile_program = json.dumps(
        'cc main.c -o "$GHRAH_BUILD_OUTPUT/probe" && cc -c main.c -o probe.o '
        '&& ar rcs "$GHRAH_BUILD_OUTPUT/libprobe.a" probe.o'
    )
    manifest = f"""
[tasks.compile]
phase = "build"
backend = "command"
tools = {{ cc = "" }}
argv = ["sh", "-c", {compile_program}]

[artifacts.program]
kind = "executable"
target = "linux-{platform.machine().lower()}"
abi = "gnu"
task = "compile"
path = "probe"

[artifacts.library]
kind = "library"
target = "{host_target()}"
abi = "static"
task = "compile"
path = "libprobe.a"
"""
    commit = _commit(
        repo, manifest, header=HEADER_V3, **{"main.c": "int main(void) { return 0; }\n"}
    )
    out = tmp_path / "out"
    build_component(repo, commit, "component.toml", out)
    artifacts = verify_component_artifacts(out)["artifacts"]
    record = artifacts["program"]
    subprocess.run([out / record["path"]], check=True)
    assert artifacts["library"]["abi"] == "static"


def _wheel(tag, *, missing_info=False, bad_digest=False, requires_python=">=3"):
    info = "probe-1.0.0.dist-info"
    files = {"probe.py": b"VALUE = 7\n"}
    if not missing_info:
        files.update(
            {
                f"{info}/METADATA": (
                    f"Metadata-Version: 2.1\nName: probe\nVersion: 1.0.0\n"
                    f"Requires-Python: {requires_python}\n"
                ).encode(),
                f"{info}/WHEEL": (
                    f"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: {tag}\n"
                ).encode(),
            }
        )
        rows = []
        for name, data in files.items():
            digest = urlsafe_b64encode(sha256(data).digest()).decode().rstrip("=")
            rows.append(f"{name},sha256={digest},{len(data)}")
        rows.append(f"{info}/RECORD,,")
        files[f"{info}/RECORD"] = ("\n".join(rows) + "\n").encode()
        if bad_digest:
            files["probe.py"] = b"VALUE = 0\n"
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("options", "foreign", "error"),
    [
        ({}, False, None),
        ({"missing_info": True}, False, r"\.dist-info"),
        ({"bad_digest": True}, False, "RECORD 文件摘要不符"),
        ({}, True, "平台标签与当前目标不兼容"),
        ({"requires_python": "<3"}, False, "Requires-Python"),
    ],
)
def test_v3_wheel_checks_structure_record_and_python_target(
    repo, tmp_path, options, foreign, error
):
    tag = "py3-none-any"
    if foreign:
        tag = "py3-none-win_amd64" if sys.platform != "win32" else "py3-none-manylinux_2_17_x86_64"
    filename = f"probe-1.0.0-{tag}.whl"
    manifest = f"""
[artifacts.wheel]
kind = "package"
format = "wheel"
path = "{filename}"
"""
    commit = _commit(repo, manifest, header=HEADER_V3, **{filename: _wheel(tag, **options)})
    out = tmp_path / "out"
    if error:
        with pytest.raises(BuildError, match=error):
            build_component(repo, commit, "component.toml", out)
        assert not out.exists()
    else:
        build_component(repo, commit, "component.toml", out)
        assert verify_component_artifacts(out)["artifacts"]["wheel"]["version"] == "1.0.0"


@pytest.mark.skipif(
    not (sys.platform == "linux" and platform.libc_ver()[0] == "glibc" and shutil.which("cc")),
    reason="需要 Linux glibc 和 C 编译器",
)
@pytest.mark.parametrize("abi", ["static", "musl"])
def test_v3_rejects_wrong_linux_abi_at_publication(repo, tmp_path, abi):
    command = json.dumps('cc main.c -o "$GHRAH_BUILD_OUTPUT/probe"')
    manifest = f"""
[tasks.compile]
phase = "build"
backend = "command"
argv = ["sh", "-c", {command}]

[artifacts.program]
kind = "executable"
target = "{host_target()}"
abi = "{abi}"
task = "compile"
path = "probe"
"""
    commit = _commit(
        repo, manifest, header=HEADER_V3, **{"main.c": "int main(void) { return 0; }\n"}
    )
    out = tmp_path / "out"
    with pytest.raises(BuildError, match=f"声明 Linux ABI {abi}，实际为 gnu"):
        build_component(repo, commit, "component.toml", out)
    assert not out.exists()


@pytest.mark.skipif(
    not (sys.platform == "linux" and all(map(shutil.which, ("clang", "ld.lld", "lld-link")))),
    reason="需要可交叉编译的 Clang 和 LLD",
)
def test_v3_rejects_native_artifacts_with_foreign_arch_or_platform(repo, tmp_path):
    code = "int probe(void) { return 0; }"
    c_file = tmp_path / "probe.c"
    c_file.write_text(code, encoding="utf-8")
    arch = "x86_64" if platform.machine().lower() in {"aarch64", "arm64"} else "aarch64"
    elf = tmp_path / "probe.so"
    pe = tmp_path / "probe.exe"
    subprocess.run(
        [
            "clang",
            f"--target={arch}-linux-gnu",
            "-fuse-ld=lld",
            "-nostdlib",
            "-shared",
            "-fPIC",
            c_file,
            "-o",
            elf,
        ],
        check=True,
    )
    subprocess.run(
        [
            "clang",
            "--target=x86_64-pc-windows-msvc",
            "-fuse-ld=lld",
            "-nostdlib",
            "-Wl,/entry:probe",
            "-Wl,/subsystem:console",
            c_file,
            "-o",
            pe,
        ],
        check=True,
    )
    verify_native(pe, "windows-amd64", "executable", None)
    for artifact in (elf, pe):
        manifest = f"""
[artifacts.native]
kind = "library"
target = "{host_target()}"
abi = "gnu"
path = "{artifact.name}"
"""
        commit = _commit(repo, manifest, header=HEADER_V3, **{artifact.name: artifact.read_bytes()})
        out = tmp_path / "out"
        with pytest.raises(BuildError, match="实际二进制目标"):
            build_component(repo, commit, "component.toml", out)
        assert not out.exists()


def test_native_mach_load_command_distinguishes_apple_platforms(tmp_path):
    path = tmp_path / "probe"
    header = struct.pack("<8I", 0xFEEDFACF, 0x100000C, 0, 2, 1, 24, 0, 0)
    for platform_id in (1, 2):
        path.write_bytes(header + struct.pack("<6I", 0x32, 24, platform_id, 0, 0, 0))
        if platform_id == 1:
            verify_native(path, "darwin-aarch64", "executable", None)
        else:
            with pytest.raises(BuildError, match="不是 macOS"):
                verify_native(path, "darwin-arm64", "executable", None)


@pytest.mark.parametrize(
    ("destination", "diagnostic"),
    [
        ("docs/guide.txt", "Windows 交付路径冲突"),
        ("Docs/another.txt", "Windows 交付路径冲突"),
        ("docs/draft.", "Windows 不支持交付路径"),
        ("docs/NUL.txt", "Windows 不支持交付路径"),
    ],
)
def test_v3_rejects_nonportable_destinations_at_check(repo, destination, diagnostic):
    manifest = (
        ASSET
        + f"""
destination = "docs/Guide.txt"

[artifacts.second]
kind = "assets"
path = "other"
destination = "{destination}"
"""
    )
    _commit(repo, manifest, header=HEADER_V3, payload="one", other="two")
    with pytest.raises(ManifestError, match=diagnostic):
        load_component(repo / "component.toml")


def test_v3_checks_names_inside_copied_assets(repo, tmp_path):
    commit = _commit(
        repo,
        ASSET,
        header=HEADER_V3,
        **{"payload/Guide.txt": "first", "payload/guide.txt": "second"},
    )
    if len(list((repo / "payload").iterdir())) < 2:
        pytest.skip("需要能同时创建两种大小写拼写的文件系统")
    out = tmp_path / "out"
    with pytest.raises(BuildError, match="Windows 交付路径冲突"):
        build_component(repo, commit, "component.toml", out)
    assert not out.exists()


def test_v3_runs_the_same_absolute_program_resolved_during_preflight(repo, tmp_path, monkeypatch):
    manifest = """
[tasks.produce]
phase = "build"
backend = "command"
cwd = "work"
argv = ["./scripts/produce", "argument"]

[artifacts.asset]
kind = "assets"
task = "produce"
path = "payload"
"""
    commit = _commit(repo, manifest, header=HEADER_V3, **{"work/scripts/produce.exe": "fixture"})

    def windows_which(program):
        assert Path(program).is_absolute()
        resolved = Path(f"{program}.exe")
        assert resolved.is_file()
        return str(resolved)

    def run_resolved(command, *, cwd, env):
        assert command == [str(cwd / "scripts" / "produce.exe"), "argument"]
        (Path(env["GHRAH_BUILD_OUTPUT"]) / "payload").write_text("ok", encoding="utf-8")

    monkeypatch.setattr(component_build.shutil, "which", windows_which)
    monkeypatch.setattr(component_build, "run_command", run_resolved)
    out = tmp_path / "out"
    record = build_component(repo, commit, "component.toml", out)
    assert (out / record["artifacts"]["asset"]["path"]).read_text(encoding="utf-8") == "ok"


@pytest.mark.parametrize(
    ("source", "entry_files", "destination", "valid"),
    [
        ("worker.mjs", {"worker.mjs": "export const ready = true;"}, "bin/worker.mjs", True),
        ("worker.mjs", {"worker.mjs": "export const ready = true;"}, "bin/worker.js", False),
        (
            "worker.mjs",
            {"worker.mjs/entry.mjs": "export const ready = true;"},
            "bin/worker.mjs",
            False,
        ),
    ],
)
def test_v3_node_service_requires_one_mjs_file(
    repo, tmp_path, source, entry_files, destination, valid
):
    manifest = f"""
[artifacts.definition]
kind = "assets"
format = "ghrah-service"
path = "probe.toml"

[artifacts.script]
kind = "assets"
format = "node-script"
path = "{source}"
destination = "{destination}"
"""
    definition = """
kind = "service"
schema = 1
id = "probe"
provider = "probe"
service_kind = "probe"
entry = { type = "node-script", artifact = "script" }
schemes.probe = { contract = "example.probe/v1", actions = ["ready"] }
"""
    commit = _commit(repo, manifest, header=HEADER_V3, **{"probe.toml": definition, **entry_files})
    out = tmp_path / "out"
    if valid:
        build_component(repo, commit, "component.toml", out)
        assert verify_component_artifacts(out)["artifacts"]["script"]["path"] == destination
    else:
        with pytest.raises(BuildError, match=r"Node 服务入口必须是单个 \.mjs 文件"):
            build_component(repo, commit, "component.toml", out)
        assert not out.exists()


def test_v3_consumes_only_verified_component_inputs(repo, tmp_path):
    upstream = HEADER_V3.replace('"probe"', '"upstream"') + ASSET
    build_script = """
import json
import os
from pathlib import Path

index = json.loads(Path(os.environ["GHRAH_BUILD_INPUTS"]).read_text())
source = Path(index["upstream"]["asset"]).read_text()
(Path(os.environ["GHRAH_BUILD_OUTPUT"]) / "product").write_text(source.upper())
"""
    manifest = f"""
[build]
depends_on = ["upstream"]

[tasks.build]
phase = "build"
backend = "command"
argv = [{json.dumps(Path(sys.executable).name)}, "build-input.py"]

[artifacts.product]
kind = "assets"
path = "product"
task = "build"
"""
    commit = _commit(
        repo,
        manifest,
        header=HEADER_V3,
        payload="verified input",
        **{"upstream.toml": upstream, "build-input.py": build_script},
    )
    dependency = tmp_path / "upstream"
    result = build_component(repo, commit, "upstream.toml", dependency)
    out = tmp_path / "dependent"
    with pytest.raises(BuildError, match="build.depends_on.*upstream"):
        build_component(repo, commit, "component.toml", out)
    produced = build_component(repo, commit, "component.toml", out, inputs={"upstream": dependency})
    assert (out / produced["artifacts"]["product"]["path"]).read_text() == "VERIFIED INPUT"
    assert produced["dependency_manifests"] == {
        "upstream": sha256((dependency / "manifest.json").read_bytes()).hexdigest()
    }
    (dependency / result["artifacts"]["asset"]["path"]).write_text("tampered")
    with pytest.raises(BuildError, match="artifacts.asset.*制品内容"):
        build_component(
            repo, commit, "component.toml", tmp_path / "rejected", inputs={"upstream": dependency}
        )
    assert not (tmp_path / "rejected").exists()
