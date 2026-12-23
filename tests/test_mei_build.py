# SPDX-License-Identifier: Apache-2.0
"""验证组件命令委托及宿主专有选项的边界。"""

import json
from pathlib import Path

import pytest
import repository_fixture as support
from mei.cli import main as mei

from ghrah_toolchain.cli import main
from ghrah_toolchain.distribution_build import _component_groups

home = support.home
repo = support.repo

COMPONENT = """
kind = "component"
schema = 3
id = "probe"
version = "1.0.0"
license = "MIT"

[artifacts.data]
kind = "assets"
path = "payload"
"""


@pytest.mark.usefixtures("home")
def test_component_build_matches_mei(repo, tmp_path, monkeypatch, capsys):
    (repo / "component.toml").write_text(COMPONENT)
    (repo / "payload").write_text("committed")
    support._git(repo, "add", ".")
    support._git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "component")
    (repo / "payload").write_text("dirty")
    monkeypatch.setenv("GHRAH_MONOREPO_ROOT", str(repo))
    args = ["build", "--ref", "commit:HEAD", "--component-manifest", "component.toml"]
    results = []
    for cli, folder in [(mei, "direct"), (main, "wrapped")]:
        out = tmp_path / folder
        assert cli([*args, "--out", str(out)]) == 0
        captured = capsys.readouterr()
        assert not captured.err
        assert captured.out == f"组件构建完成: probe 1.0.0 → {out}\n"
        results.append({p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()})
    assert results[0] == results[1]
    assert results[0][Path("artifacts/data/payload")] == b"committed"
    archive = tmp_path / "probe.ghpkg"
    assert main(["component", "pack", str(out), "--out", str(archive), "--json"]) == 0
    package = json.loads(capsys.readouterr().out)["data"]
    assert package["manifest"]["license"] == "MIT"
    for command in (
        ["inspect", str(archive)],
        ["verify", str(archive), "--sha256", package["sha256"]],
    ):
        assert main(["component", *command, "--json"]) == 0
        wrapped = capsys.readouterr().out
        assert mei([*command, "--json"]) == 0
        assert wrapped == capsys.readouterr().out
    out = tmp_path / "invalid"
    assert main([*args, "--out", str(out), "--no-cache"]) == 1
    assert "仅用于发行版构建" in capsys.readouterr().err
    assert not out.exists()


def test_component_groups_require_selection_and_a_declared_group(tmp_path):
    assert _component_groups(tmp_path, {"mei": {}}) == []
    (tmp_path / "pyproject.toml").write_text(
        '[dependency-groups]\ndev = ["pytest"]\ncomponent-mei = ["packaging"]\n'
    )
    assert _component_groups(tmp_path, {"core": {}}) == []
    assert _component_groups(tmp_path, {"core": {}, "mei": {}}) == ["--group", "component-mei"]


@pytest.mark.usefixtures("home")
def test_output_preference_applies_only_to_host(tmp_path, capsys):
    assert main(["self", "config", "set", "self.output", "json"]) == 0
    capsys.readouterr()
    args = ["check", "--component-manifest", str(tmp_path / "absent.toml")]
    assert main(args) == 3
    assert json.loads(capsys.readouterr().out)["scope"] == "component"
    assert mei(args) == 3
    assert "absent.toml" in capsys.readouterr().err


@pytest.mark.usefixtures("home")
@pytest.mark.parametrize("action", ["new", "init"])
def test_component_project_commands(action, tmp_path, capsys, monkeypatch):
    from mei import project

    target = tmp_path / "demo"
    if action == "init":
        target.mkdir()
        (target / "package.json").write_text('{"name":"demo"}')
    else:

        def create(cmd, *, cwd):
            assert cmd[:2] == ["uv", "init"]
            (cwd / "pyproject.toml").write_text('[project]\nname="demo"')

        monkeypatch.setattr(project, "run_command", create)
    assert main(["component", action, str(target), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["data"]["id"] == "demo"
    assert main(["check", "--component-manifest", result["data"]["manifest"]]) == 0
