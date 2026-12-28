"""按目录存储的只读基线。目录名和父关系由父块中的子项唯一确定。"""
from __future__ import annotations

import hashlib
import json
import struct
import zlib
from array import array
from dataclasses import dataclass

from src.core.scan_models import ItemType

MAGIC = b"NDSA\x01\x00\x00\x00"
END = b"NDSA-END"
POLICY = "scandir:hidden:reparse-leaf:exact-name:v1"
BLOCK = struct.Struct("<II")  # 长度、CRC32
DIRECTORY = struct.Struct("<IIBI")  # 本目录、父目录、完整性、子项数
ITEM = struct.Struct("<HBBQqI")  # 名长、类型、有效位、尺寸、mtime_ns、属性
NUMBER = struct.Struct("<I")
FOOTER = struct.Struct("<Q32s8s")
TYPES = (ItemType.FILE, ItemType.DIRECTORY, ItemType.SYMLINK)
MAX_BLOCK = 256 * 1024 * 1024


class InvalidBaseline(ValueError):
    pass


@dataclass(slots=True)
class Metadata:
    kind: ItemType
    size: int | None
    modified: int | None
    attributes: int | None
    directory: int = 0

    @classmethod
    def from_stat(cls, kind, stat):
        return cls(kind, stat.st_size if kind is ItemType.FILE else None,
                   stat.st_mtime_ns, getattr(stat, "st_file_attributes", None))


def encode_directory(number, parent, complete, items):
    data = bytearray(DIRECTORY.pack(number, parent, complete, len(items)))
    for name, meta in items:
        encoded = name.encode("utf-8", "surrogatepass")
        valid = (meta.size is not None) | ((meta.modified is not None) << 1)
        valid |= (meta.attributes is not None) << 2
        data.extend(ITEM.pack(len(encoded), TYPES.index(meta.kind), valid,
                              meta.size or 0, meta.modified or 0, meta.attributes or 0))
        if meta.kind is ItemType.DIRECTORY:
            data.extend(NUMBER.pack(meta.directory))
        data.extend(encoded)
    return data


def decode_directory(data):
    number, parent, complete, count = DIRECTORY.unpack_from(data)
    if complete > 1:
        raise InvalidBaseline("目录状态无效")
    pos = DIRECTORY.size
    items = {}
    for _ in range(count):
        length, kind, valid, size, modified, attrs = ITEM.unpack_from(data, pos)
        pos += ITEM.size
        if kind >= len(TYPES) or valid > 7 or not length or (kind != 0 and valid & 1):
            raise InvalidBaseline("子项字段无效")
        directory = 0
        if kind == 1:
            directory, = NUMBER.unpack_from(data, pos)
            pos += NUMBER.size
            if not directory:
                raise InvalidBaseline("目录编号无效")
        name = data[pos:pos + length].decode("utf-8", "surrogatepass")
        pos += length
        if len(data) < pos or name in items or name in (".", "..") or any(c in name for c in "/\\\0:"):
            raise InvalidBaseline("文件名无效")
        items[name] = Metadata(TYPES[kind], size if valid & 1 else None,
                               modified if valid & 2 else None, attrs if valid & 4 else None,
                               directory)
    if pos != len(data):
        raise InvalidBaseline("目录长度不一致")
    return number, parent, bool(complete), items


class Writer:
    def __init__(self, stream, created, exclusion):
        self.stream = stream
        self.digest = hashlib.sha256()
        self.header = dict(created=created, policy=POLICY, exclusion=exclusion, volumes=[])
        self.write(MAGIC)

    def write(self, data):
        self.stream.write(data)
        self.digest.update(data)

    def directory(self, number, parent, complete, items):
        data = encode_directory(number, parent, complete, items)
        if len(data) > MAX_BLOCK:
            raise ValueError("单个目录超过快照块大小上限")
        self.write(BLOCK.pack(len(data), zlib.crc32(data)))
        self.write(data)

    def finish(self, volumes):
        self.header["volumes"] = volumes
        self.header["count"] = len(volumes)
        offset = self.stream.tell()
        self.write(json.dumps(self.header, ensure_ascii=True, separators=(",", ":")).encode())
        self.write(struct.pack("<Q", offset))
        self.stream.write(self.digest.digest() + END)


def read_header(stream):
    stream.seek(0)
    if stream.read(len(MAGIC)) != MAGIC:
        raise InvalidBaseline("格式或版本错误")
    end = stream.seek(0, 2)
    if end < len(MAGIC) + FOOTER.size:
        raise InvalidBaseline("文件不完整")
    stream.seek(-FOOTER.size, 2)
    offset, digest, marker = FOOTER.unpack(stream.read(FOOTER.size))
    length = end - FOOTER.size - offset
    if marker != END or offset < len(MAGIC) or not 0 < length <= MAX_BLOCK:
        raise InvalidBaseline("结束标记或长度错误")
    stream.seek(offset)
    header = json.loads(stream.read(length))
    if not isinstance(header, dict) or not isinstance(header["created"], str):
        raise InvalidBaseline("基线头无效")
    if header["policy"] != POLICY or header["count"] != len(header["volumes"]):
        raise InvalidBaseline("扫描策略或卷数量不一致")
    position = len(MAGIC)
    identities = set()
    for volume in header["volumes"]:
        if volume["status"] not in ("completed", "partial", "error"):
            raise InvalidBaseline("卷状态无效")
        if not isinstance(volume["root"], str) or not isinstance(volume["errors"], list):
            raise InvalidBaseline("卷信息无效")
        if volume["status"] != "error" and not volume["id"]:
            raise InvalidBaseline("缺少卷标识")
        if volume["start"] != position or not position <= volume["end"] <= offset:
            raise InvalidBaseline("卷边界不一致")
        position = volume["end"]
        if volume["id"]:
            if volume["id"] in identities:
                raise InvalidBaseline("重复卷")
            identities.add(volume["id"])
    if position != offset:
        raise InvalidBaseline("卷数据不完整")
    return header, digest, end - FOOTER.size + 8


def verify(stream, check):
    header, digest, remaining = read_header(stream)
    stream.seek(0)
    actual = hashlib.sha256()
    while remaining:
        check()
        data = stream.read(min(remaining, 1024 * 1024))
        if not data:
            raise InvalidBaseline("文件被截断")
        actual.update(data)
        remaining -= len(data)
    if actual.digest() != digest:
        raise InvalidBaseline("基线已被修改，请重新建立")
    return header


def read_directory(stream, end):
    length, crc = BLOCK.unpack(stream.read(BLOCK.size))
    if length > MAX_BLOCK or stream.tell() + length > end:
        raise InvalidBaseline("目录块越界")
    data = stream.read(length)
    if len(data) != length or zlib.crc32(data) != crc:
        raise InvalidBaseline("目录校验失败")
    return decode_directory(data)


class VolumeIndex:
    """仅保留目录偏移量，按需读取单个父目录的名称和元数据。"""

    def __init__(self, stream, volume, check):
        self.stream = stream
        self.end = volume["end"]
        self.offsets = array("Q", [0, 0])
        parents = {1: 0}
        count = 0
        stream.seek(volume["start"])
        while stream.tell() < self.end:
            check()
            offset = stream.tell()
            number, parent, _, items = read_directory(stream, self.end)
            if parents.pop(number, None) != parent:
                raise InvalidBaseline("父目录关系错误")
            self.offsets[number] = offset
            count += len(items)
            for meta in items.values():
                if meta.directory:
                    if meta.directory != len(self.offsets):
                        raise InvalidBaseline("目录编号不连续")
                    self.offsets.append(0)
                    parents[meta.directory] = number
        if count != volume["count"] or parents or len(self.offsets) - 1 != volume["directories"]:
            raise InvalidBaseline("目录或条目数量不一致")

    def get(self, number):
        self.stream.seek(self.offsets[number])
        _, _, complete, items = read_directory(self.stream, self.end)
        return complete, items
