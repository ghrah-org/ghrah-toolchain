# SPDX-License-Identifier: Apache-2.0
"""原生锁和失败回退的保守边界。"""

from copy import deepcopy

import pytest
from mei.errors import MeiError

from ghrah_toolchain.package_release import check_requirements
from ghrah_toolchain.rolling import check_package_rollback


def test_development_member_cannot_be_repacked_as_official(tmp_path):
    from ghrah_toolchain.package_release import verify_release_inputs

    member = dict(id="web", revision=5, development_revision=1)
    assembly = dict(profile=dict(revision=7), lock=dict(members=[member]))
    plan = dict(assembly=assembly, packages={"web": {"package": member}})
    with pytest.raises(MeiError, match="含开发成员"):
        verify_release_inputs(tmp_path, plan)
    assembly["profile"] = None
    for number in (None, 2):
        meta = dict(id="web", revision=5)
        if number is not None:
            meta["development_revision"] = number
        plan["packages"]["web"]["package"] = meta
        with pytest.raises(MeiError, match="开发修订与组合锁不符"):
            verify_release_inputs(tmp_path, plan)


@pytest.mark.parametrize(
    "line",
    [
        "ghrah_kernel==1",
        "dep>=2",
        "dep==2.*",
        "dep @ file:///tmp/x.whl",
        "-r other",
        "dep==1\ndep==2",
        "--find-links=/tmp",
    ],
)
def test_invalid_native_pins(line):
    with pytest.raises((MeiError, ValueError)):
        check_requirements(line.encode(), {"ghrah-kernel": "kernel.whl"})


def test_rollback_needs_matching_data_writers():
    before = {
        "schema": 3,
        "id": "demo",
        "assembly": {
            "inputs": {"services": {}},
            "requirements_sha256": "pins",
            "lock": {
                "members": [{"id": "subject", "sha256": "code"}, {"id": "shell", "sha256": "style"}]
            },
        },
        "packages": {
            "subject": {"package": {"artifacts": [{"format": "wheel"}]}},
            "shell": {"package": {"artifacts": [{"format": "web-assets"}]}},
        },
        "services": {"subject": {"projections": [{"kind": "instance-path", "path": "db"}]}},
        "templates": {},
    }
    after = deepcopy(before)
    after["assembly"]["lock"]["members"][1]["sha256"] = "new-style"
    check_package_rollback(after, before)
    after["assembly"]["lock"]["members"][0]["sha256"] = "new-code"
    with pytest.raises(MeiError, match="数据"):
        check_package_rollback(after, before)
    after = deepcopy(before)
    after["services"]["subject"]["projections"][0]["path"] = "new-db"
    with pytest.raises(MeiError, match="数据"):
        check_package_rollback(after, before)
    with pytest.raises(MeiError, match="数据"):
        check_package_rollback(after, {"schema": 2})


def test_rule_digest_is_versioned(tmp_path, monkeypatch):
    from pathlib import Path
    from zipfile import ZipFile

    from mei import package_runtime
    from mei.package_contract import digest

    from ghrah_toolchain import package_release

    current = Path(package_runtime.__file__).read_bytes()
    legacy = b"older supported verifier"
    monkeypatch.setitem(package_release._RUNTIME_RULES, 3, {digest(legacy), digest(current)})
    plan = {"schema": 3, "system": {"manager": "manager.whl"}}
    for source in (current, legacy, b"unknown"):
        with ZipFile(tmp_path / "manager.whl", "w") as archive:
            archive.writestr("ghrah_service_manager/package_runtime.py", source)
        for version in (3, 4):
            plan["schema"] = version
            if source == current or (source == legacy and version == 3):
                package_release.verify_runtime_rules(tmp_path, plan)
            else:
                with pytest.raises(MeiError, match="核验规则"):
                    package_release.verify_runtime_rules(tmp_path, plan)


def test_package_bootstrap_uses_locked_role_and_disallows_rolling():
    from ghrah_toolchain.rolling import bootstrap, ranges

    plan = {
        "schema": 4,
        "system": {"kernel": "components/decoy/path"},
        "assembly": {
            "uses": {"system.kernel": "host"},
            "inputs": {"resources": {"host": {"package": "ghrah-kernel-rs"}}},
        },
    }
    assert bootstrap(plan) == {"ghrah-kernel", "ghrah-service-manager", "ghrah-kernel-rs"}
    with pytest.raises(MeiError, match="精确组合锁"):
        ranges(["ghrah-kernel-rs@>=0.1.0"], plan)
    with pytest.raises(MeiError, match="数据"):
        check_package_rollback(plan, {"schema": 3})


def test_python_profile_preserves_required_abi():
    from ghrah_toolchain.package_release import _profile_target

    target = "linux-x86_64"
    members = [{"target": target}]
    plan = {
        "schema": 3,
        "target": target,
        "assembly": {"snapshot_target": target + "-gnu", "lock": {"members": members}},
    }
    assert _profile_target(plan) == target
    members.append({"target": target + "-gnu"})
    assert _profile_target(plan) == target + "-gnu"
    members.append({"target": target + "-musl"})
    with pytest.raises(MeiError, match="快照平台"):
        _profile_target(plan)
