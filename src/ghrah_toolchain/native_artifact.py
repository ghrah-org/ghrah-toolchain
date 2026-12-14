# SPDX-License-Identifier: Apache-2.0
"""从二进制头、成员表和动态链接信息核对原生制品。"""

from __future__ import annotations

import platform
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from ghrah_toolchain.errors import BuildError

_ARCH_ALIASES = {
    "amd64": "x86_64",
    "x64": "x86_64",
    "aarch64": "arm64",
    "i386": "x86",
    "i486": "x86",
    "i586": "x86",
    "i686": "x86",
    "armv7l": "arm",
    "armv8l": "arm",
}
_ELF_MACHINE = {
    3: "x86",
    8: "mips",
    20: "ppc",
    21: "ppc64",
    22: "s390x",
    40: "arm",
    62: "x86_64",
    183: "arm64",
    243: "riscv64",
    258: "loongarch64",
}
_COFF_MACHINE = {0x14C: "x86", 0x1C4: "arm", 0x8664: "x86_64", 0xAA64: "arm64"}
_MACH_CPU = {7: "x86", 12: "arm", 0x1000007: "x86_64", 0x100000C: "arm64"}
_MACH_HEADERS = {
    b"\xce\xfa\xed\xfe": ("<", False),
    b"\xcf\xfa\xed\xfe": ("<", True),
    b"\xfe\xed\xfa\xce": (">", False),
    b"\xfe\xed\xfa\xcf": (">", True),
}
_FAT_HEADERS = {
    b"\xca\xfe\xba\xbe": (">", False),
    b"\xca\xfe\xba\xbf": (">", True),
    b"\xbe\xba\xfe\xca": ("<", False),
    b"\xbf\xba\xfe\xca": ("<", True),
}
_AR_MAGIC = b"!<arch>\n"


def host_target() -> str:
    return f"{platform.system().lower()}-{platform.machine().lower()}"


def target_parts(target: str) -> tuple[str, str]:
    system, _, machine = target.partition("-")
    return system, _ARCH_ALIASES.get(machine, machine)


@dataclass(frozen=True)
class _View:
    stream: BinaryIO
    offset: int
    size: int

    def slice(self, offset: int, size: int) -> _View:
        if offset < 0 or size < 0 or offset + size > self.size:
            raise ValueError("二进制头或数据范围越界")
        return _View(self.stream, self.offset + offset, size)

    def read(self, offset: int, size: int) -> bytes:
        view = self.slice(offset, size)
        self.stream.seek(view.offset)
        data = self.stream.read(size)
        if len(data) != size:
            raise ValueError("二进制文件已截断")
        return data

    def unpack(self, fmt: str, offset: int) -> tuple:
        return struct.unpack(fmt, self.read(offset, struct.calcsize(fmt)))

    def string(self, offset: int, available: int) -> str:
        prefix, separator, _ = self.read(offset, min(available, 4096)).partition(b"\0")
        if not separator or not prefix:
            raise ValueError("缺少有效的二进制字符串")
        return prefix.decode("ascii")


@dataclass(frozen=True)
class _Binary:
    system: str
    arch: str
    kind: str
    abi: str | None = None


def _elf_abi(
    data: _View, endian: str, wide: bool, phoff: int, count: int
) -> tuple[str | None, bool]:
    interpreter = ""
    dynamic = None
    loads = []
    for index in range(count):
        if wide:
            segment, _, offset, address, _, size, _, _ = data.unpack(
                endian + "II6Q", phoff + index * 56
            )
        else:
            segment, offset, address, _, size, _, _, _ = data.unpack(
                endian + "8I", phoff + index * 32
            )
        if segment == 1:  # PT_LOAD
            data.slice(offset, size)
            loads.append((address, offset, size))
        elif segment == 2:  # PT_DYNAMIC
            dynamic = data.slice(offset, size)
        elif segment == 3:  # PT_INTERP
            interpreter = data.string(offset, size).rsplit("/", 1)[-1]
    if not loads:
        raise ValueError("ELF 缺少可加载段")

    needed = []
    tags = {}
    if dynamic is not None:
        fmt = endian + ("qQ" if wide else "iI")
        for offset in range(0, dynamic.size, struct.calcsize(fmt)):
            tag, value = dynamic.unpack(fmt, offset)
            if tag == 0:  # DT_NULL
                break
            if tag == 1:  # DT_NEEDED
                needed.append(value)
            else:
                tags[tag] = value
        else:
            raise ValueError("ELF 动态表缺少终止项")
    pie = bool(tags.get(0x6FFFFFFB, 0) & 0x08000000)  # DT_FLAGS_1 / DF_1_PIE
    if not interpreter and not needed:
        return "static", pie

    names = {interpreter} if interpreter else set()
    if needed:
        address, size = tags[5], tags[10]  # DT_STRTAB / DT_STRSZ
        for start, offset, extent in loads:
            if start <= address and address + size <= start + extent:
                strings = data.slice(offset + address - start, size)
                break
        else:
            raise ValueError("ELF 动态字符串表不在文件的可加载段内")
        names.update(strings.string(index, size - index).rsplit("/", 1)[-1] for index in needed)

    gnu = any(
        re.fullmatch(r"libc\.so\.6|ld-linux[^/]*\.so\.\d+|ld64\.so\.[12]", name) for name in names
    )
    musl = any(re.fullmatch(r"(?:ld-musl|libc\.musl)-[\w-]+\.so(?:\.1)?", name) for name in names)
    if gnu and musl:
        raise ValueError("ELF 同时声明 GNU 和 musl 动态链接依赖")
    if interpreter and not re.fullmatch(
        r"ld-linux[^/]*\.so\.\d+|ld64\.so\.[12]|ld-musl-[\w-]+\.so\.1", interpreter
    ):
        raise ValueError(f"无法确认 ELF 动态加载器 {interpreter!r} 的 Linux ABI")
    return ("gnu" if gnu else "musl" if musl else None), bool(interpreter) or pie


def _elf(data: _View) -> _Binary:
    width, encoding, version, osabi = data.read(4, 4)
    if width not in {1, 2} or encoding not in {1, 2} or version != 1 or osabi not in {0, 3, 97}:
        raise ValueError("不支持的 Linux ELF 头")
    endian = "<" if encoding == 1 else ">"
    wide = width == 2
    kind, machine, _, entry, phoff, _, _, _, phsize, count, *_ = data.unpack(
        endian + ("HHI3QI6H" if wide else "HHI3II6H"), 16
    )
    arch = _ELF_MACHINE[machine]
    if (machine in {21, 22, 62, 183, 243, 258}) != wide and machine != 8:
        raise ValueError("ELF 字长与 CPU 架构不一致")
    if machine == 8 and wide:
        arch = "mips64"
    if machine in {8, 21} and endian == "<":
        arch += "el" if machine == 8 else "le"
    if kind == 1:  # ET_REL
        return _Binary("linux", arch, "object", "static")
    if kind not in {2, 3} or phsize != (56 if wide else 32):
        raise ValueError("需要 ELF 可执行文件或共享库")
    data.slice(phoff, phsize * count)
    abi, executable_link = _elf_abi(data, endian, wide, phoff, count)
    executable = kind == 2 or executable_link or (entry != 0 and abi == "static")
    return _Binary("linux", arch, "executable" if executable else "library", abi)


def _mach(data: _View, magic: bytes) -> _Binary:
    endian, wide = _MACH_HEADERS[magic]
    cpu, _, type_id, count, command_size, _ = data.unpack(endian + "6I", 4)
    arch = _MACH_CPU[cpu]
    if bool(cpu & 0x1000000) != wide:
        raise ValueError("Mach-O 字长与 CPU 架构不一致")
    commands = data.slice(32 if wide else 28, command_size)
    offset = 0
    for _ in range(count):
        command, size = commands.unpack(endian + "2I", offset)
        block = commands.slice(offset, size)
        if size < 8:
            raise ValueError("无效的 Mach-O 加载命令")
        if command == 0x32:  # LC_BUILD_VERSION
            (target_platform,) = block.unpack(endian + "I", 8)
            if target_platform != 1:  # PLATFORM_MACOS
                raise ValueError(f"Mach-O 平台 {target_platform} 不是 macOS")
        elif command in {0x25, 0x2F, 0x30}:  # LC_VERSION_MIN_IPHONEOS / TVOS / WATCHOS
            raise ValueError("Mach-O 的最低系统版本不属于 macOS")
        offset += size
    if offset != command_size:
        raise ValueError("Mach-O 加载命令长度不一致")
    kind = {1: "object", 2: "executable", 6: "library", 8: "library"}[type_id]
    return _Binary("darwin", arch, kind)


def _pe(data: _View) -> _Binary:
    (offset,) = data.unpack("<I", 60)
    if data.read(offset, 4) != b"PE\0\0":
        raise ValueError("缺少 PE 签名")
    machine, sections, _, _, _, optional_size, flags = data.unpack("<HHIIIHH", offset + 4)
    data.slice(offset + 24, optional_size + 40 * sections)
    arch = _COFF_MACHINE[machine]
    (magic,) = data.unpack("<H", offset + 24)
    wide = arch in {"x86_64", "arm64"}
    if (
        not sections
        or not flags & 2
        or optional_size < (112 if wide else 96)
        or magic != (0x20B if wide else 0x10B)
    ):
        raise ValueError("无效 PE 可执行文件头")
    (subsystem,) = data.unpack("<H", offset + 24 + 68)
    if subsystem not in {2, 3}:  # Windows GUI / Windows CUI
        raise ValueError(f"不支持的 Windows PE 子系统 {subsystem}")
    return _Binary("windows", arch, "library" if flags & 0x2000 else "executable")


def _object(data: _View) -> _Binary:
    magic = data.read(0, 4)
    if magic == b"\x7fELF":
        binary = _elf(data)
    elif magic in _MACH_HEADERS:
        binary = _mach(data, magic)
    else:
        # COFF 对象、导入库对象和 bigobj 的 Machine 字段。
        offset = 6 if magic == b"\0\0\xff\xff" else 0
        data.slice(0, 20)
        (machine,) = data.unpack("<H", offset)
        binary = _Binary("windows", _COFF_MACHINE[machine], "object")
    if binary.kind != "object":
        raise ValueError("静态归档成员必须是目标文件")
    return binary


def _archive(data: _View) -> _Binary:
    offset = len(_AR_MAGIC)
    objects = set()
    while offset < data.size:
        header = data.read(offset, 60)
        if header[-2:] != b"`\n":
            raise ValueError("无效的 ar 成员头")
        length = int(header[48:58])
        member = data.slice(offset + 60, length)
        offset += 60 + length + (length % 2)
        name = header[:16].rstrip()
        if name.startswith(b"#1/"):  # BSD 扩展文件名
            name_size = int(name[3:])
            name = member.read(0, name_size).rstrip(b"\0")
            member = member.slice(name_size, member.size - name_size)
        if name in {b"/", b"//", b"/SYM64/"} or name.rstrip(b"/").startswith(b"__.SYMDEF"):
            continue
        objects.add(_object(member))
    if offset != data.size or len(objects) != 1:
        raise ValueError("ar 归档须包含同一平台和架构的目标文件")
    (sample,) = objects
    return _Binary(sample.system, sample.arch, "library", sample.abi)


def _fat_mach(data: _View, magic: bytes) -> tuple[_Binary, ...]:
    endian, wide = _FAT_HEADERS[magic]
    (count,) = data.unpack(endian + "I", 4)
    fmt = endian + ("IIQQII" if wide else "IIIII")
    entry_size = struct.calcsize(fmt)
    header_size = 8 + count * entry_size
    data.slice(0, header_size)
    binaries = []
    ranges = []
    for index in range(count):
        cpu, _, offset, size, *_ = data.unpack(fmt, 8 + index * entry_size)
        if offset < header_size:
            raise ValueError("Mach-O 切片与头部重叠")
        view = data.slice(offset, size)
        marker = view.read(0, 4)
        binary = _archive(view) if view.read(0, 8) == _AR_MAGIC else _mach(view, marker)
        if binary.system != "darwin" or binary.arch != _MACH_CPU[cpu]:
            raise ValueError("Mach-O 切片架构与头部不一致")
        ranges.append((offset, offset + size))
        binaries.append(binary)
    previous_end = header_size
    for start, end in sorted(ranges):
        if start < previous_end:
            raise ValueError("Mach-O 切片范围重叠")
        previous_end = end
    return tuple(binaries)


def verify_native(path: Path, target: str, kind: str, abi: str | None) -> None:
    """比较实际二进制与声明，读取文件头的过程无需运行制品。"""
    try:
        with path.open("rb") as stream:
            data = _View(stream, 0, path.stat().st_size)
            magic = data.read(0, 4)
            if magic == b"\x7fELF":
                binaries = (_elf(data),)
            elif magic[:2] == b"MZ":
                binaries = (_pe(data),)
            elif magic in _MACH_HEADERS:
                binaries = (_mach(data, magic),)
            elif magic in _FAT_HEADERS:
                binaries = _fat_mach(data, magic)
            elif data.read(0, 8) == _AR_MAGIC:
                binaries = (_archive(data),)
            else:
                raise ValueError("无法识别原生二进制格式")
        system, arch = target_parts(target)
        if not any((binary.system, binary.arch) == (system, arch) for binary in binaries):
            actual = ", ".join(f"{binary.system}-{binary.arch}" for binary in binaries)
            raise ValueError(f"声明目标 {target}，实际二进制目标为 {actual or '未知'}")
        if any(binary.kind != kind for binary in binaries):
            raise ValueError(f"二进制制品类型须为 {kind}")
        if system == "linux":
            actual_abi = binaries[0].abi
            if abi != actual_abi or actual_abi is None:
                raise ValueError(f"声明 Linux ABI {abi}，实际为 {actual_abi or '无法确认'}")
            if abi == "static" and kind == "library" and magic != _AR_MAGIC[:4]:
                raise ValueError("static 库须为含目标文件的静态归档")
    except (KeyError, ValueError) as exc:
        raise BuildError(f"无效原生制品 {path}: {exc}") from exc
