# SPDX-License-Identifier: Apache-2.0
"""只在显式指定的、可信的原生测试安装域中运行两个代内预检。"""

import os
import shutil
import subprocess
from pathlib import Path
from zipfile import ZipFile

import pytest
from mei.errors import MeiError
from mei.package_allocation import encode_record
from mei.package_contract import digest
from mei.package_runtime import NATIVE_PIN, NATIVE_SHA256, fingerprint

from ghrah_toolchain.init_generation import _plan, _wheels
from ghrah_toolchain.package_release import verify_release_inputs

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("GHRAH_NATIVE_TEST_HOME"), reason="需要独立原生测试安装域"),
]


def _copy(tmp_path, name):
    generation = (Path(os.environ["GHRAH_NATIVE_TEST_HOME"]) / name / "current").resolve(
        strict=True
    )
    root = tmp_path / "candidate"
    shutil.copytree(generation / "packages", root / "packages")
    for file in (
        "runtime-plan.json",
        "runtime-requirements.txt",
        "packages.toml",
        "distribution-lock.json",
        "distribution-inputs.json",
    ):
        shutil.copy2(generation / file, root / file)
    return generation / "env/.venv/bin/python", root, _plan(root)


def _check(python, root):
    return subprocess.run(
        [
            python,
            "-IB",
            "-m",
            "ghrah_service_manager",
            "--check",
            "--runtime-plan",
            root / "runtime-plan.json",
            "--instance-root",
            root.parent,
            "--data-root",
            root.parent / "data",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        cwd=root.parent,
    )


@pytest.mark.parametrize("name", ["kernel-only", "core-minimal"])
def test_native_preflight(tmp_path, name):
    python, root, plan = _copy(tmp_path, name)
    assert plan["schema"] == 4
    verify_release_inputs(root, plan)
    wheels = _wheels(root, plan)
    host = root / plan["system"]["kernel"]
    assert host not in wheels and digest(host.read_bytes()) == NATIVE_SHA256
    assert NATIVE_PIN in plan["assembly"]["lock"]["members"]
    assert (root / plan["wheels"]["ghrah-kernel"]) in wheels
    if name == "kernel-only":
        assert not plan["services"] and "names" not in plan["system"]
    else:
        assert plan["services"]["names"]["entry"]["path"] == plan["wheels"]["ghrah-kernel"]
    check = _check(python, root)
    assert check.returncode == 0, check.stderr


def _reseal_file(plan, root, package, path):
    record = plan["packages"][package]
    item = next(i for i in record["files"] if root / "packages" / package / i["path"] == path)
    item.update(size=path.stat().st_size, sha256=digest(path.read_bytes()))
    record["package"]["files_sha256"] = fingerprint(record["files"])


@pytest.mark.parametrize(
    "fault",
    [
        "path",
        "external",
        "file",
        "mode",
        "directory",
        "symlink",
        "hardlink",
        "abi",
        "pin",
        "private",
        "ordinary",
        "usage",
        "layout",
        "sidecar",
        "sdk",
        "worker",
        "names",
        "actions",
        "downgrade",
        "receipt",
    ],
)
def test_both_readers_reject_resealed_candidate(tmp_path, fault):
    python, root, plan = _copy(tmp_path, "core-minimal")
    assembly, system = plan["assembly"], plan["system"]
    package = NATIVE_PIN["id"]
    member = plan["packages"][package]["package"]
    pin = next(p for p in assembly["lock"]["members"] if p["id"] == package)
    ref = assembly["inputs"]["resources"][assembly["uses"]["system.kernel"]]
    host = root / system["kernel"]
    if fault == "path":
        system["kernel"] = plan["wheels"]["ghrah-kernel"]
    elif fault == "external":
        system["kernel"] = str(host.resolve())
    elif fault in ("file", "receipt"):
        path = host if fault == "file" else host.parents[1] / "share/kernel/result.json"
        path.write_bytes(path.read_bytes() + b" ")
        _reseal_file(plan, root, package, path)
    elif fault == "mode":
        host.chmod(0o644)
    elif fault == "directory":
        host.unlink()
        host.mkdir()
    elif fault in ("symlink", "hardlink"):
        other = host.rename(tmp_path / "other")
        (host.symlink_to if fault == "symlink" else host.hardlink_to)(other)
    elif fault == "abi":
        pin["target"] = member["target"] = assembly["snapshot_target"] = "linux-x86_64-musl"
    elif fault == "pin":
        pin["sha256"] = "0" * 64
    elif fault == "private":
        item = member["artifacts"][0]
        item["name"] = item.pop("export")
    elif fault == "ordinary":
        ref["package"] = "ghrah-core"
    elif fault == "usage":
        del assembly["uses"]["system.kernel"]
    elif fault == "layout":
        path = root / "packages.toml"
        path.write_bytes(path.read_bytes().replace(b'export = "kernel-host"', b'export = "other"'))
        assembly["layout_sha256"] = digest(path.read_bytes())
    elif fault == "sdk":
        del plan["wheels"]["ghrah-kernel"]
    elif fault == "worker":
        path = root / plan["wheels"]["ghrah-kernel"]
        with ZipFile(path) as wheel:
            files = {k: wheel.read(k) for k in wheel.namelist()}
        del files["ghrah_kernel/worker.py"]
        with ZipFile(path, "w") as wheel:
            for key, raw in files.items():
                wheel.writestr(key, raw)
        _reseal_file(plan, root, "ghrah-kernel", path)
    elif fault == "names":
        plan["services"]["names"]["definition"]["component"] = "ghrah-core"
        assembly["inputs"]["services"]["names"]["package"] = "ghrah-core"
    elif fault == "actions":
        plan["services"]["names"]["schemes"]["ns"]["actions"].pop()
    elif fault == "downgrade":
        plan["schema"] = 3
    for key in ("inputs", "lock"):
        (root / f"distribution-{key}.json").write_bytes(encode_record(assembly[key]))
    if fault == "sidecar":
        (root / "distribution-lock.json").write_bytes(b"{}")
    del plan["source_commit"]
    plan["source_commit"] = fingerprint(plan)
    (root / "runtime-plan.json").write_bytes(encode_record(plan))
    with pytest.raises(MeiError):
        _wheels(root, plan)
    check = _check(python, root)
    assert check.returncode == 1 and "Traceback" not in check.stderr, check.stderr
