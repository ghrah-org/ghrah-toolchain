# SPDX-License-Identifier: Apache-2.0
"""软件源编排的登记、失败清理与组合核对。"""

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ghrah_toolchain.cli import main
from ghrah_toolchain.commands import repo
from ghrah_toolchain.errors import ToolchainError

TARGET = "linux-x86_64-gnu"


@pytest.fixture
def builder(tmp_path, monkeypatch):
    monkeypatch.setenv("GHRAH_HOME", str(tmp_path / "instances"))
    monkeypatch.setenv("MEI_HOME", str(tmp_path / "client"))
    monkeypatch.setenv("GHRAH_REPO_BUILDER", str(tmp_path))
    monkeypatch.setattr(repo, "execution_target", lambda: TARGET)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/repo_create.py").touch()
    return ["repo", "create", "linux", "--at", str(tmp_path / "linux"), "--json"]


def test_register_after_validation(builder, monkeypatch, tmp_path, capsys):
    def run(command, **kwargs):
        assert command[-2:] == ["--include", "text-editor"]
        root = Path(command[command.index("--out") + 1])
        root.mkdir()
        (root / "index.json").touch()

    def verify(root, repository, target, include):
        assert (root / "index.json").exists()
        assert repository == "ghrah-org/ghrah" and target == TARGET
        assert include == ["text-editor"]
        assert not Path(args[4]).exists()
        return {"profile_sha256": "b" * 64, "verified": {"packages": {"ghrah": {}}}}

    monkeypatch.setattr(repo.subprocess, "run", run)
    monkeypatch.setattr(repo, "_verify", verify)
    args = builder + ["--include", "text-editor"]
    assert main(args) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["active"] == "linux"
    assert data["package_count"] == 1
    assert (tmp_path / "linux/index.json").exists()
    args[2], args[4] = "other", str(tmp_path / "other")
    assert main(args) == 0
    registry = repo.sources.configure("list")
    assert registry["active"] == "linux"
    assert set(registry["sources"]) == {"other", "linux"}
    args[4] = str(tmp_path / "new")
    assert main(args) != 0
    assert not (tmp_path / "new").exists()


@pytest.mark.parametrize("failure", ["exit", "report", "occupied"])
def test_failed_build_never_registers(builder, monkeypatch, tmp_path, failure, capsys):
    def run(command, **kwargs):
        root = Path(command[command.index("--out") + 1])
        root.mkdir()
        if failure == "exit":
            raise subprocess.CalledProcessError(1, command)
        (root / "build-report.json").write_text("{}")

    monkeypatch.setattr(repo.subprocess, "run", run)
    dest = tmp_path / "linux"
    if failure == "occupied":
        dest.write_text("保留")
    assert main(builder) != 0
    assert json.loads(capsys.readouterr().out)["scope"] == "repo"
    assert not repo.sources.configure("list")["sources"]
    assert not list(tmp_path.glob(".repo-create-*"))
    if failure == "occupied":
        assert dest.read_text() == "保留"
    else:
        assert not dest.exists()


def test_reject_mixed_profile(tmp_path, monkeypatch):
    packages = {
        name: {"sha256": str(i) * 64, "revision": 1, "version": "1.0.0"}
        for i, name in enumerate(["ghrah", "web", "mei", "ghrah-toolchain", "text-editor"])
    }

    def load(path, *, expected):
        admin = path.name == "admin"
        rows = [
            {"id": name, "yanked": False, **row}
            for name, row in packages.items()
            if (name in {"mei", "ghrah-toolchain"}) == admin
        ]
        return SimpleNamespace(entries=rows, verify=lambda: None)

    monkeypatch.setattr(repo.Index, "load", load)
    monkeypatch.setattr(repo, "check_target", lambda *args: None)
    folder = tmp_path / "releases" / packages["ghrah"]["sha256"]
    folder.mkdir(parents=True)
    profile = {"id": "ghrah", **packages["ghrah"]}
    member = {"id": "web", **packages["web"]}
    plan = {"assembly": {"profile": profile, "lock": {"members": [member]}}}
    verified = {"packages": packages, "optional": {"text-editor": {}}}
    report = {
        "schema": 1,
        "kind": "ghrah-repo-create",
        "target": TARGET,
        "repository": "ghrah-org/ghrah",
        "profile_sha256": profile["sha256"],
        "index_sha256": "a" * 64,
        "admin_sha256": "b" * 64,
        "verified": verified,
    }

    def save():
        content = json.dumps(plan).encode()
        (folder / "runtime-plan.json").write_bytes(content)
        verified["plan_sha256"] = hashlib.sha256(content).hexdigest()
        (tmp_path / "build-report.json").write_text(json.dumps(report))

    save()
    args = (tmp_path, report["repository"], TARGET)
    assert repo._verify(*args, ["text-editor"]) == report
    with pytest.raises(ToolchainError, match="包组"):
        repo._verify(*args, [])
    member["sha256"] = "f" * 64
    save()
    with pytest.raises(ToolchainError, match="运行组合"):
        repo._verify(*args, ["text-editor"])


def test_registration_error_preserves_completed_source(builder, tmp_path, monkeypatch, capsys):
    def run(command, **kwargs):
        root = Path(command[command.index("--out") + 1])
        root.mkdir()
        (root / "index.json").touch()

    def configure(action, *args, **kwargs):
        if action == "list":
            return {"sources": {}}
        raise ToolchainError("登记冲突")

    monkeypatch.setattr(repo.subprocess, "run", run)
    monkeypatch.setattr(repo.sources, "configure", configure)
    monkeypatch.setattr(repo, "_verify", lambda *args: {"profile_sha256": "a" * 64})
    assert main(builder) != 0
    message = json.loads(capsys.readouterr().out)["diagnostics"][0]
    assert "mei source add-directory" in message and str(tmp_path / "linux") in message
    assert (tmp_path / "linux/index.json").is_file()


def test_native_requires_input_pin_and_host(builder, tmp_path, monkeypatch):
    args = builder + ["--from-native", str(tmp_path), "--wheels", str(tmp_path)]
    monkeypatch.setattr(repo, "execution_target", lambda: repo.WINDOWS)
    assert main(args) != 0
    monkeypatch.setattr(repo, "execution_target", lambda: TARGET)
    assert main(args + ["--input-sha256", "0" * 64]) != 0
    assert not (tmp_path / "linux").exists()


def test_native_rejects_substituted_manifest(builder, tmp_path, monkeypatch):
    monkeypatch.setattr(repo, "execution_target", lambda: repo.WINDOWS)

    def run(command, **kwargs):
        assert command[command.index("--from-native") + 1] == str(tmp_path.resolve())
        assert command[command.index("--input-sha256") + 1] == "a" * 64
        assert "--from-github" not in command
        Path(command[command.index("--out") + 1]).mkdir()

    monkeypatch.setattr(repo.subprocess, "run", run)
    monkeypatch.setattr(repo, "_verify", lambda *a: {"input_sha256": "b" * 64})
    assert (
        main(
            builder
            + [
                "--from-native",
                str(tmp_path),
                "--input-sha256",
                "a" * 64,
                "--wheels",
                str(tmp_path),
            ]
        )
        != 0
    )
    assert not repo.sources.configure("list")["sources"]
    assert not (tmp_path / "linux").exists()
