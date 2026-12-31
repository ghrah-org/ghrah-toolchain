# SPDX-License-Identifier: Apache-2.0
"""用已登记的 mei 渠道和独立签名的开发清单导入精确基线。"""

import hashlib
import json
import ntpath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from mei import channel_cache, sources
from mei.channel import validity, verify_release
from mei.errors import MeiError
from mei.index import Index
from mei.native_artifact import execution_target
from mei.source_transport import fetch

from ghrah_toolchain.dev_init import initialize
from ghrah_toolchain.errors import LayoutError

_HASH = re.compile("[0-9a-f]{64}")
_DOCS = {
    "index.json",
    "distribution-lock.json",
    "distribution-inputs.json",
    "runtime-plan.json",
    "packages.toml",
    "runtime-requirements.txt",
    "origin.json",
}


def _need(ok, why):
    if not ok:
        raise LayoutError(why)


def _sha(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _release(source, work):
    work.mkdir()
    for name in ("release.json", "release.json.sig"):
        fetch(source, name, work / name, 16384)
    return verify_release(work, source)


def verify_manifest(source, release, folder, profile):
    """只接受同一发布者为当前声明签署且明确列出的组合。"""
    raw = (folder / "manifest.json").read_bytes()
    allowed = folder / "signers"
    allowed.write_text(f"{source['publisher']} {source['key']}\n", encoding="ascii")
    result = subprocess.run(
        [
            "ssh-keygen",
            "-Y",
            "verify",
            "-f",
            allowed,
            "-I",
            source["publisher"],
            "-n",
            "ghrah-dev-source-v1",
            "-s",
            folder / "manifest.json.sig",
        ],
        input=raw,
        capture_output=True,
        timeout=15,
        check=False,
    )
    _need(result.returncode == 0, "开发清单签名验证失败")
    doc = json.loads(raw)
    profiles = doc.pop("profiles")
    expected = {k: v for k, v in release.items() if k not in {"key_sha256", "sha256"}}
    _need(
        doc == {**expected, "kind": "ghrah-dev-source", "release_sha256": release["sha256"]},
        "开发清单与当前渠道串代",
    )
    validity(release)
    _need(profile in profiles, "当前开发清单未提供指定组合")
    item = profiles[profile]
    keys = item["archives"]
    _need(
        isinstance(keys, list)
        and profile in keys
        and all(isinstance(k, str) and _HASH.fullmatch(k) for k in keys)
        and len(set(keys)) == len(keys),
        "开发组合归档清单无效",
    )
    return item


def _unpack(file, dest, kind):
    dest.mkdir()
    remaining = 256 * 1024**2
    with tarfile.open(file, mode="r:gz") as archive:
        for number, entry in enumerate(archive):
            name = entry.name
            parts = name.split("/")
            remaining -= entry.size
            _need(
                entry.isreg()
                and not entry.sparse
                and entry.size >= 0
                and remaining >= 0
                and number < 10000
                and ":" not in name
                and not ntpath.isreserved(name)
                and all(s not in {"", ".", ".."} and "\\" not in s for s in parts),
                "开发材料路径、类型或大小无效",
            )
            if kind == "metadata":
                _need(name in _DOCS, "未知组合文件")
            elif kind == "wheels":
                _need(len(parts) == 1 and name.endswith(".whl"), "无效离线依赖")
            else:
                _need(
                    name == "store/v11/index.db"
                    or name.startswith(
                        (
                            "store/v11/files/",
                            "v12/metadata/",
                            "v12/metadata-full/",
                            "meta/v12/metadata/",
                            "meta/v12/metadata-full/",
                        )
                    ),
                    "未知 pnpm 缓存",
                )
            path = dest / name
            path.parent.mkdir(exist_ok=True, parents=True)
            with archive.extractfile(entry) as src, path.open("xb") as out:
                shutil.copyfileobj(src, out)
            path.chmod(0o755 if entry.mode & 0o111 else 0o644)
    if kind == "metadata":
        _need({p.name for p in dest.iterdir()} == _DOCS, "组合文件缺失")


def _materials(source, prefix, work, item):
    for kind in ("metadata", "wheels", "pnpm"):
        info = item[kind]
        key = info["sha256"]
        size = info["size"]
        _need(
            _HASH.fullmatch(key) and type(size) is int and 0 < size <= 128 * 1024**2,
            "开发材料声明无效",
        )
        archive = work / (kind + ".tar.gz")
        _need(
            fetch(source, prefix + key, archive, size) == size and _sha(archive) == key,
            "开发材料摘要不符",
        )
        _unpack(archive, work / kind, kind)


def _project(work, profile, item, channel, target):
    docs = work / "metadata"
    local = Index.load(docs, expected=item["index"])
    _need(
        _sha(docs / "runtime-plan.json") == item["plan"]
        and _sha(docs / "distribution-lock.json") == item["lock"],
        "计划或成员锁摘要不符",
    )
    plan = json.loads((docs / "runtime-plan.json").read_bytes())["assembly"]
    lock = json.loads((docs / "distribution-lock.json").read_bytes())
    _need(
        len(lock["members"]) + 1 == len(item["archives"])
        and plan["profile"]["sha256"] == profile
        and plan["lock"] == lock
        and {profile, *(m["sha256"] for m in lock["members"])} == set(item["archives"]),
        "本地计划与精确组合不符",
    )
    available = {p["sha256"]: p for p in channel.entries if not p["yanked"]}
    _need(
        sorted(p["sha256"] for p in local.entries) == sorted(item["archives"])
        and all(available.get(p["sha256"]) == p for p in local.entries),
        "组合包含已撤回或不同的成员",
    )
    root = work / "project"
    pool = root / "pool"
    pool.mkdir(parents=True)
    for key in item["archives"]:
        name = key + ".ghpkg"
        shutil.copyfile(channel.root / "pool" / name, pool / name)
    history = root / "history" / local.digest
    history.mkdir(parents=True)
    for dest in (root, history):
        shutil.copyfile(docs / "index.json", dest / "index.json")
    record = {
        "action": "import",
        "changes": {"added": sorted(item["archives"]), "yanked": []},
        "previous": None,
        "index_sha256": local.digest,
        "profile": profile,
        "files": {name: _sha(docs / name) for name in _DOCS},
    }
    (history / "record.json").write_text(json.dumps(record, sort_keys=True, indent=2) + "\n")
    (root / ".ghrah-local-source").write_bytes(
        f"ghrah-local-source/1 {target} unstable\n".encode("ascii")
    )
    (root / "releases").mkdir()
    docs.rename(root / "releases" / profile)
    Index.load(root, expected=local.digest).verify()
    return root


def fetch_profile(name, profile, work):
    """先取开发清单，使用 mei 精确同步原包，安装前复核当前声明。"""
    _need(
        isinstance(profile, str) and _HASH.fullmatch(profile),
        "--from-source 需要完整的 --profile-sha256",
    )
    target = execution_target()
    source = sources.configure("list")["sources"].get(name)
    _need(
        source
        and source.get("kind") == "remote"
        and target in {"linux-x86_64-gnu", "windows-x86_64"}
        and source["target"] == target
        and source["channel"] == "unstable",
        f"需要已登记的 {target} unstable 签名远程源",
    )
    release = _release(source, work / "before")
    prefix = "dev/" + release["sha256"] + "/"
    for file in ("manifest.json", "manifest.json.sig"):
        fetch(source, prefix + file, work / file, 1024**2)
    item = verify_manifest(source, release, work, profile)
    synced = sources.configure("sync", name, archives=tuple(item["archives"]))["sources"][name]
    _need(
        synced["release"] == release and synced["path"] == source["path"],
        "同步中渠道发生变化，请重试",
    )
    channel = channel_cache.cached(sources._home(), synced)
    _materials(source, prefix, work, item)
    project = _project(work, profile, item, channel, target)
    _need(_release(synced, work / "after") == release, "导入前渠道发生变化，请重试")
    return project, item


def initialize_remote(location, name, profile, builder):
    """开发资料仅进入临时目录，沿用原有开发环境锁与安装事务。"""
    if builder is None:
        builder = Path(sys.prefix) / "share/ghrah/builder"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            project, item = fetch_profile(name, profile, work)
            env = initialize(
                location,
                source=project,
                wheels=work / "wheels",
                builder=builder,
                pnpm=work / "pnpm",
            )
            return env, {
                "source": name,
                "profile_sha256": profile,
                "settings_commit": item["settings"],
            }
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        MeiError,
        tarfile.TarError,
        subprocess.SubprocessError,
    ) as exc:
        raise LayoutError(f"开发源初始化失败: {exc}") from exc
