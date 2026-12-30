# SPDX-License-Identifier: Apache-2.0
"""签名开发清单与精确基线导入的拒绝路径。"""

import io
import json
import tarfile
from types import SimpleNamespace

import pytest

from ghrah_toolchain import cli, dev_source
from ghrah_toolchain.errors import LayoutError


@pytest.mark.parametrize(
    "args",
    [
        ["--from-source", "lan"],
        ["--profile-sha256", "a" * 64],
        ["--from-source", "lan", "--wheels", "."],
    ],
)
def test_requires_exact_baseline(args, capsys):
    assert cli.main(["env", "init", "--json", *args]) != 0
    assert json.loads(capsys.readouterr().out)["diagnostics"]


def test_manifest_binding(tmp_path, monkeypatch):
    source = {"publisher": "test", "key": "test"}
    release = {"sha256": "b" * 64, "serial": 2}
    a = "a" * 64
    item = {"archives": [a, "c" * 64]}
    doc = {
        "kind": "ghrah-dev-source",
        "release_sha256": release["sha256"],
        "serial": 2,
        "profiles": {a: item},
    }

    def verify():
        (tmp_path / "manifest.json").write_text(json.dumps(doc))
        return dev_source.verify_manifest(source, release, tmp_path, a)

    monkeypatch.setattr(dev_source, "validity", lambda release: None)
    result = SimpleNamespace(returncode=1)
    monkeypatch.setattr(dev_source.subprocess, "run", lambda *a, **kw: result)
    with pytest.raises(LayoutError, match="签名"):
        verify()
    result.returncode = 0
    assert verify() == item
    doc["serial"] = 1
    with pytest.raises(LayoutError, match="串代"):
        verify()
    doc["serial"] = 2
    item["archives"].append(a)
    with pytest.raises(LayoutError, match="归档清单"):
        verify()
    doc["profiles"] = {}
    with pytest.raises(LayoutError, match="未提供"):
        verify()


@pytest.mark.parametrize("name", ["../a.whl", "/x.whl", "a/b.whl", "x.txt", "link.whl"])
def test_unpack_rejects_unexpected_entries(tmp_path, name):
    path = tmp_path / "test.tgz"
    with tarfile.open(path, "w:gz") as tar:
        member = tarfile.TarInfo(name)
        if name == "link.whl":
            member.type = tarfile.SYMTYPE
            member.linkname = "../x"
        tar.addfile(member, io.BytesIO())
    with pytest.raises(LayoutError):
        dev_source._unpack(path, tmp_path / "dest", "wheels")
    assert not (tmp_path / "a.whl").exists()
