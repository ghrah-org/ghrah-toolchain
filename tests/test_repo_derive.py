# SPDX-License-Identifier: Apache-2.0
"""显式软件源选择、派生预览和升级目标绑定。"""

import json
from types import SimpleNamespace

import pytest

from ghrah_toolchain import local_update
from ghrah_toolchain.cli import main
from ghrah_toolchain.commands import repo
from ghrah_toolchain.errors import ToolchainError


@pytest.fixture
def registered(tmp_path, monkeypatch):
    monkeypatch.setenv("GHRAH_HOME", str(tmp_path / "instances"))
    monkeypatch.setenv("MEI_HOME", str(tmp_path / "client"))
    monkeypatch.setenv("MEI_INDEX", str(tmp_path / "other"))
    monkeypatch.setenv("GHRAH_REPO_BUILDER", str(tmp_path / "builder"))
    monkeypatch.setattr(repo, "execution_target", lambda: "linux-x86_64-gnu")
    for name in ("other", "chosen"):
        root = tmp_path / name
        root.mkdir()
        repo.sources.configure("add-directory", name, root, target="linux-x86_64-gnu")
    return root


def test_only_explicit_registered_directory(registered, monkeypatch):
    assert repo.local_directory("chosen") == registered
    assert repo.sources.configure("list")["active"] == "other"
    with pytest.raises(ToolchainError, match="未登记"):
        repo.local_directory("missing")
    for source in ({"kind": "remote"}, {"branch": "unstable"}):
        monkeypatch.setattr(repo.sources, "configure", lambda _: {"sources": {"chosen": source}})
        with pytest.raises(ToolchainError, match="目录源"):
            repo.local_directory("chosen")


def test_derive_selects_named_source_without_switching_default(registered, tmp_path, capsys):
    pytest.importorskip("mei.entity.revision")
    script = tmp_path / "builder/scripts/repo_derive.py"
    script.parent.mkdir(parents=True)
    script.write_text(
        "import sys,json\n"
        "print(json.dumps(dict(kind='ghrah-repo-derive',schema=1,status='planned',argv=sys.argv)))"
    )
    args = [
        "repo",
        "derive",
        "chosen",
        "--component",
        str(tmp_path),
        "--package",
        "web",
        "--package",
        "service",
        "--dry-run",
        "--json",
    ]
    registry = repo.sources.configure("list")
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["scope"] == "repo" and result["data"]["name"] == "chosen"
    assert result["data"]["argv"] == [
        str(script),
        "--source",
        str(registered),
        "--component",
        str(tmp_path),
        "--package",
        "web",
        "--package",
        "service",
        "--dry-run",
    ]
    assert repo.sources.configure("list") == registry


def test_named_update_pins_plan_and_refuses_withdrawal(registered, monkeypatch, capsys):
    key = "f" * 64
    path = registered / "releases" / key / "runtime-plan.json"
    path.parent.mkdir(parents=True)
    pin = {
        "id": "ghrah",
        "version": "1.0.0",
        "target": "linux-x86_64",
        "revision": 4,
        "sha256": key,
    }
    path.write_text(json.dumps({"assembly": {"profile": pin}}))
    row = dict(pin, yanked=False)
    monkeypatch.setattr(repo.Index, "load", lambda _: SimpleNamespace(entries=[row]))
    calls = []

    def update(name, **options):
        calls.append((name, options))
        return {"state": "preview"}

    monkeypatch.setattr(local_update, "local_update", update)
    args = [
        "distro",
        "local-update",
        "trial",
        "--json",
        "--from-repo",
        "chosen",
        "--profile-sha256",
        key,
    ]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["data"]["state"] == "preview"
    assert calls[0][0] == "trial"
    assert calls[0][1]["plan"] == path
    assert calls[0][1]["indexes"] == [registered]
    assert calls[0][1]["operation"] is None
    row["yanked"] = True
    for invalid in (args, args[:-2], args + ["--index", "elsewhere"], args + ["--plan", "other"]):
        assert main(invalid) != 0
        assert json.loads(capsys.readouterr().out)["diagnostics"]
    assert len(calls) == 1


def test_cross_repo_cli_requires_two_named_directories(registered, monkeypatch, capsys):
    pin = dict(id="ghrah", version="1.0.0", revision=4, target="linux-x86_64", sha256="b" * 64)
    path = registered / "releases" / pin["sha256"] / "runtime-plan.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"assembly": {"profile": pin}}))
    monkeypatch.setattr(
        repo.Index, "load", lambda _: SimpleNamespace(entries=[dict(pin, yanked=False)])
    )
    calls = []

    def capture(name, **options):
        calls.append(options)
        return {"state": "preview"}

    monkeypatch.setattr(local_update, "local_update", capture)
    cmd = ["distro", "local-update", "trial", "--json"]
    args = [*cmd, "--from-repo", "chosen", "--profile-sha256", pin["sha256"]]
    for invalid in (
        cmd + ["--baseline-repo", "other"],
        args + ["--return-to-release"],
        args + ["--baseline-repo", "chosen"],
        args + ["--baseline-repo", "absent"],
    ):
        assert main(invalid) != 0
        assert json.loads(capsys.readouterr().out)["diagnostics"]
    assert not calls
    for extra in ([], ["--return-to-release"]):
        assert main([*args, "--baseline-repo", "other", *extra]) == 0
        assert calls[-1]["indexes"] == [registered]
        assert calls[-1]["baseline_index"] == registered.parent / "other"
        assert calls[-1]["return_to_release"] is bool(extra)
        assert calls[-1]["operation"] is None


def test_windows_executor_forwarded_only_on_matching_host(tmp_path, monkeypatch):
    script = tmp_path / "发行 仓/scripts/repo_derive.py"
    script.parent.mkdir(parents=True)
    script.write_text(
        "import sys,json\n"
        "print(json.dumps(dict(kind='ghrah-repo-derive',schema=1,status='planned',argv=sys.argv),"
        " ensure_ascii=False))"
    )
    exe = tmp_path / "工具 目录/wxc-exec.exe"
    opts = dict(base=None, lxc_exec=None, wxc_exec=exe, dry_run=True)
    monkeypatch.setattr(repo, "execution_target", lambda: repo.WINDOWS)
    report = repo.derive_local(tmp_path, script, tmp_path, [], **opts)
    assert report["argv"][-3:] == ["--wxc-exec", str(exe), "--dry-run"]
    with pytest.raises(ToolchainError, match="绝对路径"):
        repo.derive_local(
            tmp_path, script, tmp_path, [], **dict(opts, wxc_exec=exe.relative_to(tmp_path))
        )
    monkeypatch.setattr(repo, "execution_target", lambda: repo.LINUX)
    with pytest.raises(ToolchainError, match="本机"):
        repo.derive_local(tmp_path, script, tmp_path, [], **opts)
