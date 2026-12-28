"""按目录存储的只读基线。目录名和父关系由父块中的子项唯一确定。"""
from __future__ import annotations

import hashlib
import json
import struct
import zlib
from array import array
from dataclasses import dataclass

from src.core.scan_models import ItemType

MAGIC_V1 = b"NDSA\x01\x00\x00\x00"
MAGIC_V2 = b"NDSA\x02\x00\x00\x00"
MAGIC = MAGIC_V2
END = b"NDSA-END"
# 扫描策略不变：v1/v2 只是存储编码不同，旧基线仍可与新扫描对比。
POLICY = "scandir:hidden:reparse-leaf:exact-name:v1"
BLOCK = struct.Struct("<II")  # 长度、CRC32
CHUNK = struct.Struct("<III")  # 原始长度、压缩长度、CRC32(原始数据)
DIRECTORY = struct.Struct("<IIBI")  # 本目录、父目录、完整性、子项数
ITEM = struct.Struct("<HBBQqI")  # 名长、类型、有效位、尺寸、mtime_ns、属性
NUMBER = struct.Struct("<I")
FOOTER = struct.Struct("<Q32s8s")
TYPES = (ItemType.FILE, ItemType.DIRECTORY, ItemType.SYMLINK)
MAX_BLOCK = 256 * 1024 * 1024
# 多个目录块攒批后整段 deflate；64KB 实测压缩率约 29.6%，且单次解压开销很小。
CHUNK_SIZE = 64 * 1024
ZLIB_LEVEL = 6
MAX_CHUNK_RAW = MAX_BLOCK + CHUNK_SIZE
MAX_CHUNK_STORED = MAX_CHUNK_RAW + 1024 * 1024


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


def _magic_version(stream):
    position = stream.tell()
    try:
        stream.seek(0)
        magic = stream.read(len(MAGIC_V1))
    finally:
        stream.seek(position)
    if magic == MAGIC_V1:
        return 1
    if magic == MAGIC_V2:
        return 2
    raise InvalidBaseline("格式或版本错误")


def _decompress_chunk(stored, raw_len):
    """解压单个压缩段并校验长度，避免损坏数据触发无界解压。"""
    try:
        decompressor = zlib.decompressobj()
        raw = decompressor.decompress(stored, raw_len + 1)
    except zlib.error as exc:
        raise InvalidBaseline("压缩块损坏") from exc
    if (len(raw) != raw_len or not decompressor.eof
            or decompressor.unconsumed_tail or decompressor.unused_data):
        raise InvalidBaseline("压缩块长度不一致")
    return raw


def _decode_block(raw, pos):
    """从解压后的原始数据中读取一个目录块，返回 (目录信息, 下一偏移)。"""
    if pos + BLOCK.size > len(raw):
        raise InvalidBaseline("目录块越界")
    length, crc = BLOCK.unpack_from(raw, pos)
    start = pos + BLOCK.size
    end = start + length
    if length > MAX_BLOCK or end > len(raw):
        raise InvalidBaseline("目录块越界")
    data = raw[start:end]
    if zlib.crc32(data) != crc:
        raise InvalidBaseline("目录校验失败")
    return decode_directory(data), end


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
        self._pending = bytearray()
        self.write(MAGIC_V2)

    def write(self, data):
        self.stream.write(data)
        self.digest.update(data)

    def flush(self):
        """将攒批的目录块压缩为一个 CHUNK 写入流；卷边界也调用以保证偏移对齐。"""
        if not self._pending:
            return
        raw = bytes(self._pending)
        self._pending.clear()
        stored = zlib.compress(raw, ZLIB_LEVEL)
        self.write(CHUNK.pack(len(raw), len(stored), zlib.crc32(raw)))
        self.write(stored)

    def directory(self, number, parent, complete, items):
        data = encode_directory(number, parent, complete, items)
        if len(data) > MAX_BLOCK:
            raise ValueError("单个目录超过快照块大小上限")
        block = BLOCK.pack(len(data), zlib.crc32(data)) + data
        if self._pending and len(self._pending) + len(block) > CHUNK_SIZE:
            self.flush()
        self._pending.extend(block)
        if len(self._pending) >= CHUNK_SIZE:
            self.flush()

    def finish(self, volumes):
        self.flush()
        self.header["volumes"] = volumes
        self.header["count"] = len(volumes)
        offset = self.stream.tell()
        self.write(json.dumps(self.header, ensure_ascii=True, separators=(",", ":")).encode())
        self.write(struct.pack("<Q", offset))
        self.stream.write(self.digest.digest() + END)


def read_header(stream):
    stream.seek(0)
    magic = stream.read(len(MAGIC_V1))
    if magic not in (MAGIC_V1, MAGIC_V2):
        raise InvalidBaseline("格式或版本错误")
    magic_size = len(MAGIC_V1)
    end = stream.seek(0, 2)
    if end < magic_size + FOOTER.size:
        raise InvalidBaseline("文件不完整")
    stream.seek(-FOOTER.size, 2)
    offset, digest, marker = FOOTER.unpack(stream.read(FOOTER.size))
    length = end - FOOTER.size - offset
    if marker != END or offset < magic_size or not 0 < length <= MAX_BLOCK:
        raise InvalidBaseline("结束标记或长度错误")
    stream.seek(offset)
    header = json.loads(stream.read(length))
    if not isinstance(header, dict) or not isinstance(header["created"], str):
        raise InvalidBaseline("基线头无效")
    if header["policy"] != POLICY or header["count"] != len(header["volumes"]):
        raise InvalidBaseline("扫描策略或卷数量不一致")
    position = magic_size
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
    """仅保留目录位置，按需读取单个父目录的名称和元数据。"""

    def __init__(self, stream, volume, check):
        self.stream = stream
        self.end = volume["end"]
        self.version = _magic_version(stream)
        self.offsets = array("Q", [0, 0])
        self._local = array("I", [0, 0])
        self._cache_offset = -1
        self._cache_raw = b""
        parents = {1: 0}
        count = 0
        stream.seek(volume["start"])
        while stream.tell() < self.end:
            check()
            if self.version == 1:
                offset = stream.tell()
                number, parent, _, items = read_directory(stream, self.end)
                count += self._record(number, parent, items, parents, offset, 0)
            else:
                chunk_offset = stream.tell()
                raw = self._read_chunk(chunk_offset)
                pos = 0
                while pos < len(raw):
                    local = pos
                    (number, parent, _, items), pos = _decode_block(raw, pos)
                    count += self._record(number, parent, items, parents, chunk_offset, local)
        if count != volume["count"] or parents or len(self.offsets) - 1 != volume["directories"]:
            raise InvalidBaseline("目录或条目数量不一致")

    def _record(self, number, parent, items, parents, offset, local):
        if number >= len(self.offsets) or parents.pop(number, None) != parent:
            raise InvalidBaseline("父目录关系错误")
        self.offsets[number] = offset
        self._local[number] = local
        for meta in items.values():
            if meta.directory:
                if meta.directory != len(self.offsets):
                    raise InvalidBaseline("目录编号不连续")
                self.offsets.append(0)
                self._local.append(0)
                parents[meta.directory] = number
        return len(items)

    def _read_chunk(self, offset):
        self.stream.seek(offset)
        header = self.stream.read(CHUNK.size)
        if len(header) != CHUNK.size:
            raise InvalidBaseline("压缩块不完整")
        raw_len, stored_len, crc = CHUNK.unpack(header)
        if (not 0 < raw_len <= MAX_CHUNK_RAW or not 0 < stored_len <= MAX_CHUNK_STORED
                or offset + CHUNK.size + stored_len > self.end):
            raise InvalidBaseline("压缩块越界")
        stored = self.stream.read(stored_len)
        if len(stored) != stored_len:
            raise InvalidBaseline("压缩块不完整")
        raw = _decompress_chunk(stored, raw_len)
        if zlib.crc32(raw) != crc:
            raise InvalidBaseline("压缩块校验失败")
        return raw

    def get(self, number):
        if self.version == 1:
            self.stream.seek(self.offsets[number])
            _, _, complete, items = read_directory(self.stream, self.end)
            return complete, items
        offset = self.offsets[number]
        if offset != self._cache_offset:
            self._cache_raw = self._read_chunk(offset)
            self._cache_offset = offset
        (_, _, complete, items), _ = _decode_block(self._cache_raw, self._local[number])
        return complete, items
