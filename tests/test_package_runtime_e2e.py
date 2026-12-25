# SPDX-License-Identifier: Apache-2.0
"""用独立安装的 mei 与 ghrah 验证七包、拆分主题、失败回退和离线复装。"""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import tomllib
import urllib.request
from pathlib import Path

import pytest
import tomlkit
from mei import installation
from mei.application.offline import apply, preview
from mei.index import build_index
from mei.package_runtime import fingerprint

PROFILE = "subject-project"
WEB = "ghrah-observer"
THEME = "ghrah-theme"
REQUESTS = [WEB, "ghrah-service-manager", "ghrah-subject", "subject-project-web"]
PLAN = "runtime-plan.json"
BIN = Path(sys.executable).parent
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("GHRAH_PACKAGE_SOURCE"), reason="需要显式的七包构建输入"),
]


def _write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _run(*args, fail=False):
    result = subprocess.run(list(map(str, args)), capture_output=True, text=True, timeout=120)
    assert (result.returncode != 0) == fail, (args, result.stdout[-1500:], result.stderr[-1500:])
    if fail:
        assert "Traceback" not in result.stderr
        return result.stderr + result.stdout
    return result.stdout


def _gh(*args, fail=False):
    result = _run(BIN / "ghrah", "distro", *args, "--json", fail=fail)
    return result if fail else json.loads(result)["data"]


def _build(work, evidence):
    source = Path(os.environ["GHRAH_PACKAGE_SOURCE"]).resolve()
    project = work / "source"
    recipes = project / "ghrah"
    recipes.mkdir(parents=True)
    packages = [
        "ghrah-service-manager",
        "ghrah-kernel",
        "ghrah-observer-backend",
        "ghrah-core",
        "ghrah-subject",
    ]
    args = [option for name in packages for option in ("--package", name)]
    pins = _run(
        "uv",
        "export",
        "--project",
        source,
        "--offline",
        "--locked",
        "--no-dev",
        "--no-emit-workspace",
        "--no-hashes",
        "--no-header",
        "--no-annotate",
        *args,
    )
    (work / "pins").write_text(pins)
    layout = tomllib.loads((source / "examples/subject-project-v2/packages.toml").read_text())
    archives = []
    for filename in ("subject-project", "recipe"):
        recipe = recipes / f"{filename}.toml"
        shutil.copyfile(source / "ghrah" / recipe.name, recipe)
        data = tomllib.loads(recipe.read_text())
        for name in data["sources"]["main"]["include"]:
            dest = project / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if name.endswith("/"):
                shutil.copytree(
                    source / name,
                    dest,
                    dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__"),
                )
            else:
                shutil.copyfile(source / name, dest)
        archives += _recipe(recipe, work / filename, evidence)
    assert len(archives) == 7
    packages = data["packages"]
    web = packages[WEB]
    web["revision"] += 1
    web["requires"].append({"id": THEME, "version": "=" + web["version"]})
    packages[THEME] = dict(
        web, revision=1, summary="独立主题", requires=[], files=[web["files"].pop()]
    )
    recipe.write_text(tomlkit.dumps(data))
    split = _recipe(recipe, work / "split", evidence)
    build_index(work / "index", archives)
    build_index(
        work / "upgrade",
        archives + [p for p in split if not p.name.startswith("ghrah-observer-backend-")],
    )
    shutil.rmtree(project)
    return layout, archives


def _recipe(recipe, out, evidence):
    result = _run(BIN / "mei", "recipe", "build", recipe, "--development", "--out", out, "--json")
    (evidence / f"{out.name}-build.json").write_text(result)
    return sorted((out / "archives").glob("*.ghpkg"))


def _change(root, op, index, names, action="add"):
    args = dict(root=root, root_id="desktop", index=index)
    result = preview(action, names, **args)
    assert result["compatible"], result
    return apply(action, names, **args, operation=op, plan=json.dumps(result["plan"]).encode())


def _assemble(root, work, layout, dest, fail=False):
    (work / "layout").write_text(tomlkit.dumps(layout))
    return _gh(
        "assemble",
        PROFILE,
        "--root",
        root,
        "--layout",
        work / "layout",
        "--requirements",
        work / "pins",
        "--out",
        dest,
        fail=fail,
    )


def _http(port, path, data=None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, headers={"Content-Type": "application/json"}
    )
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
        req, timeout=4
    ) as response:
        assert response.status == 200
        return response.read()


def _smoke(current, label, evidence):
    plan = json.loads((current / PLAN).read_bytes())
    port = plan["services"]["observer"]["settings"]["port"]
    assert not (current / "components").exists()
    assert not list(current.rglob("component.toml"))
    assert not list(current.rglob("*.egg-link"))
    assert not list(current.rglob("_editable*.pth"))
    assert not list(current.rglob("core-management.toml"))
    assert plan["schema"] == 3 and "components" not in plan
    _write(evidence / f"{label}-plan.json", plan)
    package = current / "packages"
    theme = THEME if THEME in plan["packages"] else WEB
    shell = package / WEB / "web/shell"
    project = package / "subject-project-web/web/project/project.js"
    _run(
        current / "env/.venv/bin/python",
        "-I",
        "-c",
        "from ghrah.bootstrap import load_manifest; assert load_manifest()['id']=='core-abilities';"
        "from ghrah_observer_backend.bootstrap.validation import declarations;"
        "assert declarations()",
    )
    start = _gh("start", "probe")
    try:
        for _ in range(150):
            try:
                listing = json.loads(_http(port, "/observer/directory?schema=1"))
                if any(n["id"] == "project.management" for n in listing["nodes"]):
                    break
            except OSError:
                pass
            time.sleep(0.2)
        else:
            pytest.fail(Path(start["log"]).read_text()[-1800:])
        (node,) = [n for n in listing["nodes"] if n["id"] == "project.management"]
        assert node["component"] == "subject" and node["module"].startswith("/components/subject/")
        paths = {
            "/": shell / "index.html",
            "/desktop": shell / "index.html",
            "/shell/theme.css": package / theme / "web/theme/theme.css",
            node["module"]: project,
            "/components/subject/project.js": project,
            **{"/shell/" + p: shell / p for p in ("app.js", "vue.js", "style.css")},
        }
        hashes = {}
        for path, file in paths.items():
            content = _http(port, path)
            assert content and content == file.read_bytes()
            hashes[path] = hashlib.sha256(content).hexdigest()
        result = json.loads(_http(port, "/api/subject/project/project-list", b"{}"))
        assert result == {"items": [], "next_cursor": None}
        _write(
            evidence / f"{label}-http.json", dict(directory=listing, sha256=hashes, projects=result)
        )
        assert _gh("status", "probe")["state"] == "running"
    finally:
        _run(BIN / "ghrah", "distro", "stop", "probe")
    with pytest.raises(OSError):
        _http(port, "/")
    events = [
        json.loads(line)
        for line in Path(start["log"]).read_text().splitlines()
        if line.startswith("{")
    ]
    _write(evidence / f"{label}-events.json", events)
    assert set(events[0]["services"]) == {"names", "observer", "subject"}
    assert events[0]["services"]["subject"]["observer_publication"]["phase"] == "published"
    assert events[-1]["event"] == "stopped"
    assert events[-1]["service_count"] == events[-1]["kernel_exit_code"] == 0
    return listing["epoch"]


def _reject_changes(root, work, layout, release, current):
    original = current.resolve()
    failures = {}
    for name, attr, value in [
        ("swap", "export", "style"),
        ("private", "export", "wheel"),
        ("missing", "members", ["absent.js"]),
    ]:
        changed = json.loads(json.dumps(layout))
        changed["resources"]["shell"][attr] = value
        failures[name] = _assemble(root, work, changed, work / name, fail=True)
        assert not (work / name).exists()
    for filename in (
        "distribution-lock.json",
        "distribution-inputs.json",
        "runtime-requirements.txt",
    ):
        sidecar = release / filename
        saved = sidecar.read_bytes()
        sidecar.write_bytes(saved + b" ")
        failures[filename] = _gh("update", "probe", "--release", release, fail=True)
        sidecar.write_bytes(saved)
    raw = (release / PLAN).read_bytes()
    plan = json.loads(raw)
    plan["access"][0]["actions"].append("forbidden")
    plan["source_commit"] = fingerprint({k: v for k, v in plan.items() if k != "source_commit"})
    _write(release / PLAN, plan)
    failures["grant"] = _gh("update", "probe", "--release", release, fail=True)
    (release / PLAN).write_bytes(raw)
    manager = release / plan["system"]["manager"]
    manager.rename(work / "hidden")
    # 改变装配来源以确保安装器需要创建新代。
    plan = json.loads(raw)
    plan["assembly"]["revision"] += 1
    plan["source_commit"] = fingerprint({k: v for k, v in plan.items() if k != "source_commit"})
    _write(release / PLAN, plan)
    failures["bootstrap"] = _gh("update", "probe", "--release", release, fail=True)
    (work / "hidden").rename(manager)
    (release / PLAN).write_bytes(raw)
    assert "access" in failures["grant"] and "缺失" in failures["bootstrap"]
    assert current.resolve() == original
    return failures


def _port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_package_runtime(tmp_path, monkeypatch):
    evidence = Path(os.environ.get("GHRAH_PACKAGE_EVIDENCE", tmp_path / "evidence"))
    evidence.mkdir(parents=True, exist_ok=True)
    work = tmp_path / "build"
    root, home = tmp_path / "device", tmp_path / "instances"
    monkeypatch.chdir(tmp_path)
    for key in ("PYTHONPATH", "VIRTUAL_ENV", "GHRAH_MONOREPO_ROOT", "MEI_INDEX", "MEI_ROOT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("GHRAH_HOME", str(home))
    monkeypatch.setenv("MEI_HOME", str(tmp_path / "mei"))
    layout, archives = _build(work, evidence)
    layout["settings"] = {"observer": {"port": _port()}}
    monkeypatch.delenv("GHRAH_PACKAGE_SOURCE")
    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(key, str(tmp_path / key))
    first = _change(root, "first", work / "index", REQUESTS)
    release = work / "release"
    result = _assemble(root, work, layout, release)
    assert result["revision"] == 1 and len(result["packages"]) == 7 and result["profile"] is None
    assert first["snapshot"]["packages"] == result["packages"]
    _write(evidence / "first.json", first)
    for file in ("distribution-lock.json", "distribution-inputs.json", "runtime-requirements.txt"):
        shutil.copyfile(release / file, evidence / file)
    packed = _gh("pack", "--release", release, "--out", work / "profile")
    assert list(packed["packages"]) == [PROFILE] and len(packed["members"]) == 7
    cache = tmp_path / "cache"
    build_index(cache, archives + list((work / "profile").glob("*.ghpkg")))
    direct = _gh("install", "probe", "--release", release)
    current = home / "probe/current"
    previous = current.resolve()
    assert previous.name == direct["generation"]
    failures = _reject_changes(root, work, layout, release, current)
    assert previous == current.resolve()
    shutil.move(work / "upgrade", tmp_path / "upgrade")
    shutil.copyfile(work / "pins", tmp_path / "pins")
    shutil.rmtree(work)
    # 不让运行代消费构建树、外部候选或配置过的软件源。
    epoch = _smoke(current, "initial", evidence)
    assert _smoke(current, "restart", evidence) != epoch
    work.mkdir()
    shutil.move(tmp_path / "pins", work / "pins")
    with installation.open_snapshot(root, 1) as held:
        split = _change(root, "split", tmp_path / "upgrade", [WEB], "update")
        _write(evidence / "split.json", split)
        assert split["revision"] == 2 and len(split["snapshot"]["packages"]) == 8
        layout["members"].append(THEME)
        failures["stale"] = _assemble(root, work, layout, work / "stale", fail=True)
        assert "style" in failures["stale"]
        layout["resources"]["style"]["package"] = THEME
        assert held.resource(WEB, "style", "web-assets")["theme.css"]
        with installation.open_snapshot(root, 1) as previous_snapshot:
            assert previous_snapshot.document() == held.document()
    assert not installation.recover(root)["cleanup_pending"]
    with socket.socket() as blocked:
        blocked.bind(("127.0.0.1", 0))
        blocked.listen()
        broken = json.loads(json.dumps(layout))
        broken["settings"]["observer"]["port"] = blocked.getsockname()[1]
        _assemble(root, work, broken, work / "broken")
        _gh("update", "probe", "--release", work / "broken")
        assert current.resolve() != previous
        attempt = _gh("start", "probe")
        for _ in range(300):
            if current.resolve() == previous:
                break
            time.sleep(0.1)
        failures["startup"] = Path(attempt["log"]).read_text()
        _write(evidence / "failures.json", failures)
        assert current.resolve() == previous, failures["startup"][-1500:]
    with installation.open_snapshot(root) as snapshot:
        assert snapshot.document() == split["snapshot"]
    _smoke(current, "rollback", evidence)
    _assemble(root, work, layout, work / "updated")
    upgraded = _gh("update", "probe", "--release", work / "updated")
    assert current.resolve().name == upgraded["generation"] != previous.name
    shutil.rmtree(work)
    _smoke(current, "updated", evidence)

    replay = tmp_path / "replay"
    restored = _change(replay, "offline", cache, [PROFILE])
    assert len(restored["snapshot"]["packages"]) == 8
    shutil.rmtree(cache)
    selected = _gh("assemble", PROFILE, "--root", replay, "--out", tmp_path / "restored")
    assert selected["packages"] == result["packages"] and selected["profile"]["id"] == PROFILE
    _write(evidence / "offline.json", selected)
    with installation.open_snapshot(replay) as held:
        _change(replay, "detach", None, [PROFILE], "remove")
        # 再提交一次才越过安装库默认保留的上一修订。
        _change(replay, "withdraw", None, [WEB], "remove")
        assert held.distribution(PROFILE)[0] == (evidence / "distribution-lock.json").read_bytes()
        assert installation.recover(replay)["cleanup_pending"]
    assert not installation.recover(replay)["cleanup_pending"]
    _gh("install", "offline", "--release", tmp_path / "restored")
    assert (
        json.loads((home / "offline/current" / PLAN).read_bytes())["assembly"]["lock"]["members"]
        == result["packages"]
    )
