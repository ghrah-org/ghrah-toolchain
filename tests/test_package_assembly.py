# SPDX-License-Identifier: Apache-2.0
"""消费发布的静态样本，禁止从兄弟仓或工作目录发现交付文件。"""

import json

import pytest
from mei.errors import MeiError
from mei.package_contract import PackageRecord
from mei.package_snapshot import InstalledSnapshot, verify_index
from packaging_samples import BACKEND, WEB, archive, read, records, sections

from ghrah_toolchain.package_assembly import select_distribution, select_inputs


def encode(value):
    return json.dumps(value).encode()


def test_installed_observer_selection(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    packages = records()
    assert len(verify_index(read("index.json"), packages)["packages"]) == 2
    with InstalledSnapshot(read("snapshot.json"), packages) as snapshot:
        selected = select_inputs(snapshot, read("lock.json"), read("inputs.json"))
        assert selected.distribution == "desktop-demo" and selected.revision == 1
        assert set(selected.members) == {BACKEND, WEB}
        assert selected.members[BACKEND]["revision"] == 3 and selected.members[WEB]["revision"] == 2
        assert list(selected.services) == ["dashboard"]
        service = selected.services["dashboard"]
        assert service["package"] == BACKEND
        assert service["definition"]["id"] == "observer"
        assert service["definition"]["entry"]["artifact"] == "wheel"
        shell = selected.resources["shell"]
        style = selected.resources["style"]
        assert shell["package"] == style["package"] == WEB
        assert set(shell["files"]) == {"index.html", "style.css", "app.js", "vue.js"}
        assert set(style["files"]) == {"theme.css", "tokens.json"}
        assert style["files"]["theme.css"] == b":root {}\n"
        assert list(tmp_path.iterdir()) == []
        with pytest.raises(MeiError, match="未公开资源"):
            select_inputs(snapshot, read("lock.json"), read("reject.json"))
    with pytest.raises(MeiError, match="关闭"):
        select_inputs(snapshot, read("lock.json"), read("inputs.json"))


def test_definition_and_lock_scope():
    other = PackageRecord(archive("other"), sections)
    snapshot_doc = json.loads(read("snapshot.json"))
    snapshot_doc["packages"].append(other.pin())
    inputs = json.loads(read("inputs.json"))
    inputs["services"]["second"] = {"package": "other-observer", "definition": "observer"}
    lock = json.loads(read("lock.json"))
    with InstalledSnapshot(encode(snapshot_doc), [*records(), other]) as snapshot:
        with pytest.raises(MeiError, match="不在发行版锁中"):
            select_inputs(snapshot, encode(lock), encode(inputs))
        lock["members"].append(other.pin())
        result = select_inputs(snapshot, encode(lock), encode(inputs))
        assert result.services["dashboard"]["package"] == BACKEND
        assert result.services["second"]["package"] == "other-observer"
        assert result.services["dashboard"]["definition"] == result.services["second"]["definition"]


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(id="other"),
        lambda d: d.update(kind="distribution", schema=4),
        lambda d: d["services"]["dashboard"].update(definition="definition"),
        lambda d: d["services"]["dashboard"].update(component=BACKEND),
        lambda d: d["services"]["dashboard"].pop("package"),
        lambda d: d["services"]["dashboard"].update(package=WEB),
        lambda d: d["resources"]["shell"].update(path="web/shell/"),
        lambda d: d["resources"]["shell"].update(export="style"),
        lambda d: d["resources"]["style"].update(format="wheel"),
        lambda d: d["resources"]["style"].update(members=["theme.css", "absent.css"]),
        lambda d: d["resources"]["style"].update(members=["../theme.css"]),
        lambda d: d["resources"]["style"].update(members=["missing.css"]),
    ],
)
def test_invalid_input(change):
    inputs = json.loads(read("inputs.json"))
    change(inputs)
    with InstalledSnapshot(read("snapshot.json"), records()) as snapshot, pytest.raises(MeiError):
        select_inputs(snapshot, read("lock.json"), encode(inputs))


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["members"].reverse(),
        lambda d: d["members"].append(d["members"][1]),
        lambda d: d["members"].pop(),
        lambda d: d["members"][0].update(version="=0.3.0-alpha.0"),
        lambda d: d["members"][0].update(revision=4),
        lambda d: d["members"][0].update(sha256="0" * 64),
        lambda d: d["members"][0].update(id=d["id"]),
    ],
)
def test_inconsistent_lock(change):
    lock = json.loads(read("lock.json"))
    change(lock)
    with InstalledSnapshot(read("snapshot.json"), records()) as snapshot, pytest.raises(MeiError):
        select_inputs(snapshot, encode(lock), read("inputs.json"))


def test_profile_selects_members_by_format():
    profile = PackageRecord(archive("profile"), sections)
    doc = json.loads(read("snapshot.json"))
    doc["packages"].insert(0, profile.pin())
    doc["requests"] = ["desktop-demo"]
    with InstalledSnapshot(encode(doc), [profile, *records()]) as snapshot:
        selection = select_distribution(snapshot, "desktop-demo")
        assert selection == select_inputs(snapshot, read("lock.json"), read("inputs.json"))
        assert set(selection.members) == {WEB, BACKEND}
        with pytest.raises(MeiError, match="未交付发行版"):
            select_distribution(snapshot, WEB)
        with pytest.raises(MeiError, match="未公开"):
            snapshot.resource("desktop-demo", "lock", "distribution-lock")
