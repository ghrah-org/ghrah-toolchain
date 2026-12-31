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


@pytest.mark.parametrize("name", ["C:drive.whl", "x.whl:ads.whl", "nul.whl", "CON.whl"])
def test_windows_reserved(tmp_path, name):
    path = tmp_path / "test.tgz"
    with tarfile.open(path, "w:gz") as tar:
        tar.addfile(tarfile.TarInfo(name), io.BytesIO())
    with pytest.raises(LayoutError):
        dev_source._unpack(path, tmp_path / "dest", "wheels")


@pytest.mark.parametrize(
    "host,remote", [("windows-x86_64", "linux-x86_64-gnu"), ("linux-x86_64-gnu", "windows-x86_64")]
)
def test_wrong_platform_before_fetch(tmp_path, monkeypatch, host, remote):
    monkeypatch.setattr(dev_source, "execution_target", lambda: host)
    source = dict(kind="remote", target=remote, channel="unstable")
    monkeypatch.setattr(dev_source.sources, "configure", lambda _: {"sources": {"win": source}})
    with pytest.raises(LayoutError, match=host):
        dev_source.fetch_profile("win", "a" * 64, tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("target", ["linux-x86_64-gnu", "windows-x86_64"])
def test_private_source_authorization_reaches_import(tmp_path, monkeypatch, target):
    """使用实际安装的 mei 登记并重读，仅在第一次下载前停止。"""
    from base64 import b64encode

    from mei.errors import MeiError

    monkeypatch.setenv("MEI_HOME", str(tmp_path / "mei"))
    monkeypatch.setattr(dev_source, "execution_target", lambda: target)
    key = tmp_path / "test.pub"
    blob = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes(range(32))
    key.write_bytes(b"ssh-ed25519 " + b64encode(blob))
    url = f"http://192.168.1.10:18080/unstable/{target}/"
    options = dict(url=url, publisher="test", target=target, key=key)
    with pytest.raises(MeiError, match="allow-insecure-http"):
        dev_source.sources.configure("add-remote", "lan", **options)
    dev_source.sources.configure("add-remote", "lan", allow_insecure_http=True, **options)

    def before_download(source, work):
        assert source["path"] == source["insecure_http_url"] == url
        assert source["target"] == target
        raise LayoutError("已核对授权")

    monkeypatch.setattr(dev_source, "_release", before_download)
    with pytest.raises(LayoutError, match="已核对授权"):
        dev_source.fetch_profile("lan", "a" * 64, tmp_path)
