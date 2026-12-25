# SPDX-License-Identifier: Apache-2.0
"""固定测试向量。只读取本目录内已知摘要的小样本，不充当外部归档读取器。"""

import hashlib
import io
import json
import tarfile
from compression import zstd
from pathlib import Path

from mei.package_contract import PackageRecord

ROOT = Path(__file__).parent / "fixtures" / "packaging"
WEB = "ghrah-observer"
BACKEND = "ghrah-observer-backend"


def read(name: str) -> bytes:
    return (ROOT / name).read_bytes()


def archive(key: str) -> bytes:
    name = key + ".ghpkg"
    raw = read(name)
    assert hashlib.sha256(raw).hexdigest() == json.loads(read("digests.json"))[name]
    return raw


def sections(raw: bytes) -> tuple[dict, dict]:
    assert raw[:8] == b"!<arch>\n"
    offset = 8
    groups = []
    for name in ("ghpkg-binary", "control.tar.zst", "data.tar.zst"):
        header = raw[offset : offset + 60]
        assert header[:16].rstrip() == name.encode() + b"/"
        size = int(header[48:58])
        offset += 60
        block = raw[offset : offset + size]
        offset += size + (size % 2)
        if name == "ghpkg-binary":
            assert block == b"1.0\n"
            continue
        group = {}
        with tarfile.open(fileobj=io.BytesIO(zstd.decompress(block)), mode="r:") as tar:
            for member in tar:
                assert member.isfile() and member.name not in group
                content = tar.extractfile(member).read()
                if name == "control.tar.zst":
                    assert member.mode == 0o644
                    group[member.name] = content
                else:
                    group[member.name] = (content, member.mode)
        groups.append(group)
    assert offset == len(raw)
    return tuple(groups)


def records() -> list[PackageRecord]:
    return [PackageRecord(archive(name), sections) for name in (WEB, BACKEND)]
