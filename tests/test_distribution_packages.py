# SPDX-License-Identifier: Apache-2.0
"""用两个真实 wheel 测试发行版分包、按名安装和重新装配。"""

import hashlib
import json
from base64 import urlsafe_b64encode
from pathlib import Path
from zipfile import ZipFile

import pytest
from formal_generation_fixture import plan
from mei.component import load_component
from mei.component_build import build_snapshot
from mei.errors import MeiError
from mei.index import build_index
from mei.installation import change, status
from mei.package import inspect_package, pack

from ghrah_toolchain.cli import main
from ghrah_toolchain.distribution_packages import assemble_release, pack_release
from ghrah_toolchain.errors import BuildError


def component(root: Path, name: str, requires: str, version="1.0.0"):
    root.mkdir()
    filename = f"{name}-{version}-py3-none-any.whl"
    info = f"{name}-{version}.dist-info"
    files = {
        f"{info}/METADATA": (
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n{requires}"
        ).encode(),
        f"{info}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{name}.py": b"VALUE = 7\n",
    }
    with ZipFile(root / filename, "w") as wheel:
        rows = []
        for path, content in files.items():
            wheel.writestr(path, content)
            digest = urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("=")
            rows.append(f"{path},sha256={digest},{len(content)}\n")
        wheel.writestr(f"{info}/RECORD", "".join(rows) + f"{info}/RECORD,,\n")
    manifest = root / "component.toml"
    manifest.write_text(f"""
kind = "component"
schema = 3
id = "{name}"
version = "{version}"
[artifacts.wheel]
kind = "package"
format = "wheel"
path = "{filename}"
""")
    return load_component(manifest)


@pytest.fixture
def release(tmp_path):
    root = tmp_path / "build"
    (root / "components").mkdir(parents=True)
    data = plan()
    data.update(id="demo", version="1.0.0", components={}, wheels={})
    receipt = {"schema": 1, "source_commit": data["source_commit"], "components": {}}
    for name, requires in (("kernel", ""), ("subject", "Requires-Dist: kernel==1.0.0\n")):
        work = tmp_path / name
        directory = root / "components" / name
        manifest = build_snapshot(
            component(work, name, requires), data["source_commit"], directory, work, inputs={}
        )
        digest = hashlib.sha256((directory / "manifest.json").read_bytes()).hexdigest()
        data["target"] = manifest["target"]
        data["components"][name] = {
            "manifest": f"components/{name}/manifest.json",
            "sha256": digest,
        }
        data["wheels"][name] = f"components/{name}/" + manifest["artifacts"]["wheel"]["path"]
        receipt["components"][name] = {"manifest_sha256": digest}
    data["system"]["kernel"] = data["wheels"]["kernel"]
    data["services"] = {
        "service": {
            "entry": {
                "type": "python-module",
                "module": "subject",
                "path": data["wheels"]["subject"],
            }
        }
    }
    (root / "runtime-plan.json").write_text(json.dumps(data))
    (root / "build-receipt.json").write_text(json.dumps(receipt))
    (root / "runtime-requirements.txt").write_text("external==1.0.0\n")
    return root


def snapshot(path):
    return {p.relative_to(path): p.read_bytes() for p in path.rglob("*") if p.is_file()}


def test_roundtrip(release, tmp_path, monkeypatch):
    monkeypatch.setenv("GHRAH_HOME", str(tmp_path / "home"))
    packages, root, out = tmp_path / "packages", tmp_path / "root", tmp_path / "out"
    before = snapshot(release)
    assert main(["distro", "pack", "--release", str(release), "--out", str(packages)]) == 0
    assert inspect_package(packages / "subject.ghpkg")["package"]["requires"] == [
        {"id": "kernel", "version": "=1.0.0", "revision": 1}
    ]
    index = build_index(tmp_path / "index", list(packages.glob("*.ghpkg")))
    assert change(root, "add", ["demo"], simulate=False, index=index)["applied"]
    release.rename(tmp_path / "hidden")
    index.root.rename(tmp_path / "offline")
    assert main(["distro", "assemble", "demo", "--root", str(root), "--out", str(out)]) == 0
    assert snapshot(out) == before


def test_mixed_revision_preserves_previous(release, tmp_path):
    root, out = tmp_path / "db", tmp_path / "out"
    with pytest.raises(BuildError, match="未安装"):
        assemble_release(root, "demo", out)
    for revision in (1, 2):
        packages = tmp_path / f"packages-{revision}"
        pack_release(release, packages, revision)
        index = build_index(tmp_path / "index", list(packages.glob("*.ghpkg")))
        if revision == 1:
            assert change(root, "add", ["demo"], simulate=False, index=index)["applied"]
            assemble_release(root, "demo", out)
        else:
            for simulate in (True, False):
                result = change(root, "update", ["kernel"], simulate=simulate, index=index)
                assert not result["compatible"] and "固定" in result["diagnostics"][0]
            assert status(root)["revision"] == 1
            assert not change(root, "update", [], simulate=True, index=index)["diagnostics"]
            assemble_release(root, "demo", out)
            assert snapshot(out) == snapshot(release)


def upgrade(tmp_path, version="1.1.0", requires="Requires-Dist: kernel==1.0.0\n"):
    work = tmp_path / version
    delivery = work / "built"
    build_snapshot(
        component(work, "subject", requires, version), "b" * 40, delivery, work, inputs={}
    )
    options = work / "package.toml"
    options.write_text('requires=[{id="kernel",version="=1.0.0"}]')
    path = work / "subject.ghpkg"
    pack(delivery, options, path)
    return path


def test_transition_to_rolling(release, tmp_path, monkeypatch):
    monkeypatch.setenv("GHRAH_HOME", str(tmp_path / "home"))
    repo, root, out = tmp_path / "index", tmp_path / "root", tmp_path / "out"
    fixed = tmp_path / "fixed"
    rolling = tmp_path / "rolling"
    pack_release(release, fixed, 1)
    newer = upgrade(tmp_path)
    outside = upgrade(tmp_path, "2.0.0")
    index = build_index(repo, [*fixed.glob("*.ghpkg"), newer, outside])
    assert change(root, "add", ["demo"], simulate=False, index=index)["applied"]
    assert not change(root, "update", [], simulate=True, index=index)["changes"]
    assert not change(root, "update", ["subject"], simulate=True, index=index)["compatible"]
    assert (
        main(
            [
                "distro",
                "pack",
                "--release",
                str(release),
                "--out",
                str(rolling),
                "--profile-revision",
                "2",
                "--rolling",
                "subject@>=1.0.0,<2.0.0",
            ]
        )
        == 0
    )
    for member in ("kernel.ghpkg", "subject.ghpkg"):
        assert (rolling / member).read_bytes() == (fixed / member).read_bytes()
    index = build_index(repo, [rolling / "demo.ghpkg"])
    assert change(root, "update", ["demo"], simulate=False, index=index)["applied"]
    previous = status(root)
    preview = change(root, "update", ["subject"], simulate=True, index=index)
    assert status(root) == previous
    assert preview["compatible"] and preview["changes"][0]["after"]["version"] == "1.1.0"
    assert not change(root, "update", [str(outside)], simulate=True, index=index)["compatible"]
    result = change(root, "update", [], simulate=False, index=index)
    assert result["changes"] == preview["changes"] and result["applied"]
    assert len(status(root)["retained"]) == 2
    assert not change(root, "update", [], simulate=True, index=index)["changes"]
    assembled = assemble_release(root, "demo", out)
    receipt = json.loads((out / "build-receipt.json").read_bytes())
    assert receipt["selection"]["packages"] == assembled["packages"]
    assert receipt["components"]["subject"]["producer_commit"] == "b" * 40
    plan = json.loads((out / "runtime-plan.json").read_bytes())
    wheel = plan["wheels"]["subject"]
    assert "1.1.0" in wheel and (out / wheel).is_file()
    assert plan["services"]["service"]["entry"]["path"] == wheel
    first = snapshot(out)
    assemble_release(root, "demo", out)
    assert snapshot(out) == first
    fresh = tmp_path / "fresh"
    assert change(fresh, "add", ["demo"], simulate=False, index=index)["applied"]
    assert (
        assemble_release(fresh, "demo", tmp_path / "reinstalled")["packages"]
        == assembled["packages"]
    )


def test_reject_incompatible_rolling(release, tmp_path):
    packages = tmp_path / "packages"
    with pytest.raises(BuildError, match="引导"):
        pack_release(release, packages, 1, rolling=["kernel@>=1.0.0"])
    with pytest.raises(MeiError, match="要求"):
        pack_release(release, packages, 1, rolling=["subject@>=1.1.0"])
    assert not packages.exists()
    pack_release(release, packages, 1, rolling=["subject@>=1.0.0,<2.0.0"])
    index = build_index(tmp_path / "index", list(packages.glob("*.ghpkg")))
    root = tmp_path / "root"
    assert change(root, "add", ["demo"], simulate=False, index=index)["applied"]
    changed = upgrade(tmp_path, requires="Requires-Dist: other>=1.0.0\n")
    index = build_index(index.root, [changed])
    for simulate in (True, False):
        result = change(root, "update", ["subject"], simulate=simulate, index=index)
        assert not result["compatible"] and "交付接口" in result["diagnostics"][0]
    assert status(root)["revision"] == 1
