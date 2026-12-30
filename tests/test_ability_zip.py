# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
# SPDX-License-Identifier: Apache-2.0
"""能力包交付命令对源码、ZIP 与独立静态检查的约束。"""

import hashlib
import os
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest
import yaml
from ghrah_ability_format.archive import ArchiveLimits
from ghrah_ability_format.authoring import inspect_archive

from ghrah_toolchain.cli import main
from ghrah_toolchain.commands import ability_zip

OP = "operations/convert.py"
BODY = "skills/unit-guide/SKILL.md"
REF = "skills/unit-guide/references/example.md"


def _run(*args) -> int:
    return main(["ability", *map(str, args)])


def _pack(root: Path, zip_path: Path) -> int:
    return _run("pack", root, "--output", zip_path)


def _state(root: Path) -> dict:
    return {
        p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
        for p in (root, *root.rglob("*"))
    }


def _add(path: Path, content: bytes = b"data") -> None:
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(content)


def _raw(root: Path, archive: Path, prefix: str = "") -> None:
    with ZipFile(archive, "w") as z:
        for path in root.rglob("*"):
            if path.is_file():
                z.writestr(prefix + path.relative_to(root).as_posix(), path.read_bytes())


@pytest.fixture
def mixed(tmp_path):
    root = tmp_path / "demo.units"
    assert _run("init", root, "--template", "mixed") == 0
    return root


@pytest.mark.parametrize("template", ["skill", "mixed", "mcp"])
def test_template_delivery(tmp_path, template, capsys, monkeypatch):
    home = tmp_path / "unused"
    monkeypatch.setenv("GHRAH_HOME", str(home))
    name = "mcp.demo" if template == "mcp" else "demo.units"
    root = tmp_path / name
    root.mkdir()
    options = [] if template == "skill" else ["--template", template]
    assert _run("init", root, *options) == 0
    assert _run("build", root, "--check") == 0
    before = _state(root)
    assert _run("build", root) == 0
    first = tmp_path / "out" / "first.zip"
    second = tmp_path / "second.zip"
    capsys.readouterr()
    assert _pack(root, first) == 0
    packed = capsys.readouterr()
    assert _run("verify", first) == 0
    verified = capsys.readouterr()
    assert _pack(root, second) == 0
    assert first.read_bytes() == second.read_bytes()
    assert _state(root) == before
    assert not home.exists()
    expected = inspect_archive(first)
    for result in (packed, verified):
        assert name + "@1.0.0" in result.out
        assert "zip_digest=sha256:" + hashlib.sha256(first.read_bytes()).hexdigest() in result.out
        assert "未安装或执行" in result.out
        if template == "mcp":
            assert expected.server == "demo" and "package_digest" not in result.out
            assert "未执行工具发现" in result.err
        else:
            assert "package_digest=" + expected.package_digest in result.out
            assert BODY in result.out
    with ZipFile(first) as z:
        names = z.namelist()
        assert names == sorted(expected.files)
        assert all(i.date_time == (1980, 1, 1, 0, 0, 0) for i in z.infolist())
        assert all(i.external_attr >> 16 == 0o100644 for i in z.infolist())
        if template == "skill":
            assert REF in names
        elif template == "mixed":
            assert OP in names
        else:
            assert names == ["ability.yaml"]


@pytest.mark.parametrize(
    "name", ["ghrah.test", "mcp.demo", "Bad Name", "demo.u.x", "demo.con", "a" * 129]
)
def test_init_bad_identity(tmp_path, name, capsys):
    root = tmp_path / name
    assert _run("init", root) == 1
    assert "demo.units" in capsys.readouterr().err
    assert not root.exists()


def test_init_no_overwrite(mixed):
    before = _state(mixed)
    assert _run("init", mixed) == 1
    assert _state(mixed) == before


def test_bare_skill_and_wrapper(tmp_path, capsys):
    root = tmp_path / "guide"
    _add(root / "SKILL.md", b"---\r\nname: guide\r\ndescription: units\r\n---\r\ntext\r\n")
    _add(root / "references/example.md", b"1m = 100cm\r\n")
    before = _state(root)
    archive = tmp_path / "demo.guide.zip"
    assert _pack(root, archive) == _run("verify", archive) == 0
    out = capsys.readouterr()
    assert "导入文件名" in out.err and "demo.guide@0.1.0" in out.out
    with ZipFile(archive) as z:
        assert z.namelist() == ["SKILL.md", "references/example.md"]
        assert b"\r" not in z.read("SKILL.md")
    assert _state(root) == before
    _raw(root, archive, "wrapped/")
    assert _run("verify", archive) == 0


def test_normalize_and_skip_local_files(mixed, tmp_path):
    first, second = tmp_path / "one.zip", tmp_path / "two.zip"
    _add(mixed / "operations/_util.py", b"raise RuntimeError()\nimport pint\n")
    assert _pack(mixed, first) == 0
    for path in mixed.rglob("*"):
        if path.is_file():
            path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes().replace(b"\n", b"\r\n"))
            path.chmod(0o755)
    for name in [
        ".git/config",
        ".venv/bin/python",
        "build/f",
        "dist/a.zip",
        "operations/__pycache__/op.pyc",
    ]:
        _add(mixed / name)
    before = _state(mixed)
    assert _pack(mixed, second) == 0
    assert _state(mixed) == before
    assert first.read_bytes() == second.read_bytes()
    with ZipFile(first) as z:
        assert len(z.namelist()) == 4 and "operations/_util.py" in z.namelist()


def test_manifest_formatting_uses_import_digest(mixed, tmp_path):
    path = mixed / "ability.yaml"
    path.write_bytes(b"# preserved\n" + path.read_bytes())
    archive = tmp_path / "one.zip"
    result = ability_zip.pack(mixed, archive)
    assert result.package_digest == inspect_archive(archive).package_digest
    with ZipFile(archive) as z:
        assert z.read("ability.yaml") == path.read_bytes()


@pytest.mark.parametrize("change", ["stale", "missing", "extra", "wrong_digest", "no_manifest"])
def test_both_ends_detect_drift(mixed, tmp_path, change):
    reference = mixed / REF
    _add(reference, b"one")
    assert _run("build", mixed) == 0
    op = mixed / OP
    if change == "stale":
        op.write_bytes(op.read_bytes().replace(b"metres: int", b"metres: str"))
    elif change == "missing":
        op.unlink()
    elif change == "extra":
        _add(mixed / "operations/more.py", op.read_bytes())
    elif change == "wrong_digest":
        reference.write_bytes(b"two")
    else:
        (mixed / "ability.yaml").unlink()
    archive = tmp_path / "demo.zip"
    before = _state(mixed)
    assert _pack(mixed, archive) == 1
    assert not archive.exists() and _state(mixed) == before
    _raw(mixed, archive)
    if change == "stale":
        assert inspect_archive(archive).package_digest
    old = _state(tmp_path)
    assert _run("verify", archive) == 1
    assert _state(tmp_path) == old


@pytest.mark.parametrize(
    "name",
    [
        "local.py",
        "x.txt",
        ".env.local",
        "1.0.0.lock.yaml",
        "skills/unit-guide/assets/id_rsa",
        "skills/unit-guide/references/credentials.json",
    ],
)
def test_reject_extra_file(mixed, tmp_path, name, capsys):
    _add(mixed / name)
    archive = tmp_path / "demo.zip"
    assert _pack(mixed, archive) == 1
    assert name in capsys.readouterr().err and not archive.exists()
    _raw(mixed, archive)
    assert _run("verify", archive) == 1
    assert name in capsys.readouterr().err


@pytest.mark.parametrize("unsafe", ["url", "token", "snapshot"])
def test_mcp_is_declaration_only(tmp_path, unsafe):
    root = tmp_path / "mcp.demo"
    assert _run("init", root, "--template", "mcp") == 0
    path = root / "ability.yaml"
    doc = yaml.safe_load(path.read_bytes())
    if unsafe == "snapshot":
        doc["members"] = []
    elif unsafe == "url":
        doc["mcp"]["server"] = "https://example.invalid"
    else:
        doc["mcp"]["token"] = "do-not-ship"
    path.write_bytes(yaml.safe_dump(doc).encode())
    archive = tmp_path / "mcp.zip"
    assert _run("build", root) == _pack(root, archive) == 1
    _raw(root, archive)
    assert _run("verify", archive) == 1


@pytest.mark.parametrize(
    "name",
    [
        "../escape",
        "../ignored/",
        "/absolute",
        "C:/drive",
        "ABILITY.yaml",
        "link",
        "link/",
        "ability.yaml",
        "con.txt",
    ],
)
def test_zip_boundaries(mixed, tmp_path, name):
    archive = tmp_path / "broken.zip"
    _raw(mixed, archive)
    with ZipFile(archive, "a") as z:
        entry = ZipInfo(name)
        if name.startswith("link"):
            entry.external_attr = 0o120777 << 16
        if name == "ability.yaml":
            with pytest.warns(UserWarning):
                z.writestr(entry, "overwrite")
        else:
            z.writestr(entry, "" if name.endswith("/") else "target")
    assert _run("verify", archive) == 1
    assert not (tmp_path / "escape").exists()


def test_zip_damage_and_limits(mixed, tmp_path, monkeypatch):
    archive = tmp_path / "units.zip"
    _add(archive, b"not a zip")
    assert _run("verify", archive) == 1
    _raw(mixed, archive)
    limits = ArchiveLimits(max_entries=2)
    monkeypatch.setattr(ability_zip, "DEFAULT_LIMITS", limits)
    assert _run("verify", archive) == _pack(mixed, tmp_path / "failed.zip") == 1
    monkeypatch.setattr(ability_zip, "DEFAULT_LIMITS", ArchiveLimits(max_file_bytes=16))
    assert _run("verify", archive) == _pack(mixed, tmp_path / "failed.zip") == 1
    monkeypatch.setattr(ability_zip, "DEFAULT_LIMITS", ArchiveLimits())
    with ZipFile(archive, "w", ZIP_DEFLATED) as z:
        z.writestr("ability.yaml", b"A" * (1 << 20))
    with pytest.raises(ValueError, match="压缩比"):
        ability_zip.verify(archive)
    _raw(mixed, archive)
    monkeypatch.setattr(ability_zip, "MAX_UPLOAD_BYTES", archive.stat().st_size - 1)
    assert _run("verify", archive) == _pack(mixed, tmp_path / "failed.zip") == 1
    assert not (tmp_path / "failed.zip").exists()


def test_no_source_or_output_overwrite(mixed, tmp_path):
    archive = tmp_path / "existing.zip"
    _add(archive)
    before = _state(tmp_path)
    assert _pack(mixed, archive) == _pack(mixed, mixed / "sub/out.zip") == 1
    assert _state(tmp_path) == before
    try:
        (mixed / "other").symlink_to(archive)
    except OSError:
        pytest.skip("平台不允许符号链接")
    assert _pack(mixed, tmp_path / "out.zip") == 1
    assert archive.read_bytes() == b"data"


def test_snapshot_is_only_input_after_check(mixed, tmp_path, monkeypatch):
    original = (mixed / OP).read_bytes()
    check = ability_zip.check_source

    def change(root):
        result = check(root)
        (mixed / OP).write_bytes(b"changed")
        return result

    monkeypatch.setattr(ability_zip, "check_source", change)
    path = tmp_path / "demo.zip"
    assert _pack(mixed, path) == 0
    with ZipFile(path) as z:
        assert z.read(OP) == original


def test_reread_before_publish(mixed, tmp_path, monkeypatch):
    write = ability_zip._write

    def corrupted(root, names, archive):
        expected = write(root, names, archive)
        (root / OP).write_bytes((root / OP).read_bytes() + b"\n# other\n")
        _raw(root, archive)
        return expected

    monkeypatch.setattr(ability_zip, "_write", corrupted)
    assert _pack(mixed, tmp_path / "demo.zip") == 1
    assert list(tmp_path.iterdir()) == [mixed]


def test_publication_race(mixed, tmp_path, monkeypatch):
    publish = os.link

    def competing_output(source, dest):
        dest.write_bytes(b"someone else")
        publish(source, dest)

    monkeypatch.setattr(os, "link", competing_output)
    path = tmp_path / "demo.zip"
    assert _pack(mixed, path) == 1
    assert path.read_bytes() == b"someone else"
    assert set(tmp_path.iterdir()) == {mixed, path}


@pytest.mark.parametrize(
    "args", [["init"], ["pack", "abc"], ["verify"], ["init", "d", "--template", "other"]]
)
def test_usage_errors(args):
    with pytest.raises(SystemExit) as exc:
        _run(*args)
    assert exc.value.code == 2
