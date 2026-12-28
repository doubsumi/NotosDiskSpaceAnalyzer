"""快照任务独立于浏览缓存。后台生成候选文件，主线程确认后提交。"""
from __future__ import annotations

import os
import struct
import stat
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from src.core.filesystem import FileSystem
from src.core.scanner import DirectoryScanner
from src.core.scan_models import ItemType, ScanContext, ScanStatus
from .snapshot_diff import Changes, Compare
from .snapshot_format import InvalidBaseline, Metadata, VolumeIndex, Writer, read_header, verify


class Cancelled(Exception):
    pass


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def fixed_volumes():
    import pywintypes
    import win32api
    import win32con
    import win32file

    seen = set()
    for root in filter(None, win32api.GetLogicalDriveStrings().split("\0")):
        try:
            drive_type = win32file.GetDriveType(root)
            if drive_type in (win32con.DRIVE_REMOTE, win32con.DRIVE_REMOVABLE,
                              win32con.DRIVE_CDROM, win32con.DRIVE_RAMDISK):
                continue
            if drive_type != win32con.DRIVE_FIXED:
                raise OSError("无法识别盘符")
            guid = win32file.GetVolumeNameForVolumeMountPoint(root)
            _, serial, _, _, filesystem = win32api.GetVolumeInformation(root)
            identity = f"{guid.lower()}:{serial & 0xffffffff:08x}"
            if identity not in seen:
                seen.add(identity)
                yield dict(root=root, id=identity, fs=filesystem, error="")
        except (OSError, pywintypes.error) as exc:
            yield dict(root=root, id="", fs="", error=str(exc))


def private_directory(folder):
    folder.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        folder.chmod(0o700)
        return
    import ntsecuritycon
    import win32api
    import win32con
    import win32security as security

    if folder.stat(follow_symlinks=False).st_file_attributes & 0x400:
        raise OSError("快照目录不能是重解析点")
    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    user = security.GetTokenInformation(token, security.TokenUser)[0]
    acl = security.ACL()
    inherit = win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE
    acl.AddAccessAllowedAceEx(security.ACL_REVISION, inherit, ntsecuritycon.FILE_ALL_ACCESS, user)
    security.SetNamedSecurityInfo(
        str(folder), security.SE_FILE_OBJECT,
        security.DACL_SECURITY_INFORMATION | security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, acl, None)


@dataclass(frozen=True)
class Baseline:
    path: Path
    created: str
    size: int
    modified: bool
    stamp: int

    @property
    def label(self):
        name = self.path.stem.rsplit("_", 2)[0]
        return name + ("（已被修改）" if self.modified else "")


def inspect(path):
    info = path.stat(follow_symlinks=False)
    created = datetime.fromtimestamp(info.st_mtime).isoformat(timespec="seconds")
    modified = bool(info.st_mode & stat.S_IWRITE)
    try:
        if getattr(info, "st_file_attributes", 0) & 0x400:
            raise InvalidBaseline("基线为重解析点")
        with path.open("rb") as stream:
            header, digest, _ = read_header(stream)
        created = header["created"]
        modified |= not path.stem.endswith(f"_{info.st_mtime_ns}_{digest.hex()[:16]}")
    except (OSError, ValueError, KeyError, TypeError, OverflowError, struct.error):
        modified = True
    return Baseline(path, created, info.st_size, modified, info.st_mtime_ns)


def remove_file(path):
    if not path.exists():
        return
    if getattr(path.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400:
        raise OSError("拒绝操作重解析点")
    path.chmod(stat.S_IWRITE)
    try:
        path.unlink()
    except OSError:
        path.chmod(stat.S_IREAD)
        raise


@dataclass
class Result:
    created: str
    volumes: list
    seconds: float
    changes: Changes | None = None
    temporary: Path | None = None
    destination: Path | None = None
    newer: Baseline | None = None

    @property
    def partial(self):
        return any(v["status"] != "completed" for v in self.volumes)

    @property
    def compared_volumes(self):
        return [volume for volume in self.volumes if volume["status"] != "error"]

    def summary(self):
        label = "新基线" if self.newer else "扫描时间"
        lines = [f"{label} {self.created}    用时 {self.seconds:.2f} 秒"]
        if self.changes is not None:
            lines.extend(f'{v["root"]}  {v["count"]:,} 项' for v in self.compared_volumes)
            return "\n".join(lines)
        for v in self.volumes:
            state = {"completed": "完成", "partial": "部分完成", "error": "无法确认"}[v["status"]]
            lines.append(f'{v["root"]} {state}  {v["count"]:,} 项  '
                         f'未读 {len(v["errors"])}  {v["error"]}')
        return "\n".join(lines)

    def close(self):
        if self.temporary:
            remove_file(self.temporary)
            self.temporary = None
        if self.changes:
            self.changes.close()
            self.changes = None


class VolumeScan:
    def __init__(self, volume, exclusion, writer, compare, check, progress):
        self.volume = volume
        self.root = volume["root"]
        self.exclude = os.path.normcase(exclusion)
        self.exclude_parent = os.path.dirname(self.exclude)
        self.writer = writer
        self.compare = compare
        self.check = check
        self.progress = progress
        self.pending = {self.root: (1, 0)}
        self.failed = set()
        self.links = 0
        self.last_update = 0

    def filter_entries(self, entries):
        if not entries or os.path.normcase(os.path.dirname(entries[0].path)) != self.exclude_parent:
            return entries
        return [entry for entry in entries if os.path.normcase(entry.path) != self.exclude]

    def metadata(self, entry):
        try:
            return entry.stat(follow_symlinks=False)
        except OSError as exc:
            self.unreadable(entry.path, type(exc).__name__, False)
            return None

    def unreadable(self, path, reason, directory):
        self.volume["errors"].append((path, reason))
        if directory:
            number, parent = self.pending.pop(path)
            if self.writer:
                self.writer.directory(number, parent, False, [])
            else:
                self.compare.pending.pop(path)
        else:
            self.failed.add(os.path.basename(path))

    def consume(self, path, batch):
        number, parent = self.pending.pop(path)
        items = []
        for index, (entry, kind, info, _, _) in enumerate(batch):
            if index % 1024 == 0:
                self.check()
            meta = Metadata.from_stat(kind, info)
            if kind is ItemType.SYMLINK:
                self.links += 1
            if kind is ItemType.DIRECTORY:
                self.volume["directories"] += 1
                meta.directory = self.volume["directories"]
                self.pending[entry.path] = (meta.directory, number)
            items.append((entry.name, meta))
        if self.writer:
            self.writer.directory(number, parent, not self.failed, items)
        else:
            self.compare.directory(path, items, True, self.failed)
        self.failed.clear()
        self.volume["count"] += len(items)
        if time.monotonic() - self.last_update >= 0.15:
            phase = "记录元数据" if self.writer else "对比快照"
            self.progress(-1, f'{self.root} {phase} · {self.volume["count"]:,} 项')
            self.last_update = time.monotonic()

    def run(self, filesystem, token):
        scanner = DirectoryScanner(filesystem)
        walk = scanner._walk(self.root, ScanContext(self.root, token), snapshot=self)
        try:
            for path, batch in walk:
                self.check()
                self.consume(path, batch)
        finally:
            walk.close()
        self.check()
        if self.pending or (self.compare and self.compare.pending):
            raise OSError("扫描未完成，目录计数不一致")
        if scanner.status is ScanStatus.ERROR:
            if not self.volume["errors"] or self.volume["errors"][0][0] != self.root:
                raise OSError("扫描中断")
            self.volume["error"] = "卷根无法读取"
        stats = scanner.statistics
        if self.volume["count"] != stats.files_scanned + stats.directories_scanned + self.links:
            raise OSError("扫描条目计数不一致")
        self.volume["status"] = scanner.status.value


class SnapshotService:
    def __init__(self, folder=None, volumes=fixed_volumes, filesystem=None):
        self.folder = Path(folder or Path(os.getenv("LOCALAPPDATA", Path.home())) /
                           "NotosDiskSpaceAnalyzer" / "Snapshots").absolute()
        self.volumes = volumes
        self.filesystem = filesystem or FileSystem(probe_hard_links=False)
        self.modified = set()

    def baselines(self):
        records = []
        try:
            paths = list(self.folder.glob("*.ndsa"))
        except OSError:
            return records
        for path in paths:
            try:
                record = inspect(path)
                if path in self.modified:
                    record = Baseline(path, record.created, record.size, True, record.stamp)
                records.append(record)
            except OSError:
                continue
        return sorted(records, key=lambda record: record.path.name, reverse=True)

    def delete(self, baseline):
        if baseline.path.parent != self.folder or baseline.path.suffix != ".ndsa":
            raise ValueError("基线路径错误")
        remove_file(baseline.path)
        self.modified.discard(baseline.path)

    def commit(self, result, replace=None):
        if replace and inspect(replace.path).stamp != replace.stamp:
            raise InvalidBaseline("原基线已被修改")
        result.temporary.chmod(stat.S_IREAD)
        result.temporary.rename(result.destination)
        result.temporary = None
        if replace:
            try:
                self.delete(replace)
            except OSError:
                remove_file(result.destination)
                raise

    def scan(self, token, progress, baseline=None, *, newer=None):
        if newer and (not baseline or baseline.path == newer.path):
            raise ValueError("请选择两份不同的基线")
        def check():
            if token.is_cancelled():
                raise Cancelled()

        check()
        private_directory(self.folder)
        started = time.perf_counter()
        result = Result(newer.created if newer else now(), [], 0, newer=newer)
        try:
            if baseline:
                with tempfile.NamedTemporaryFile(dir=self.folder, suffix=".diff", delete=False) as db:
                    path = Path(db.name)
                try:
                    result.changes = Changes(path)
                except Exception:
                    path.unlink(missing_ok=True)
                    raise
                self.compare(result, baseline, token, check, progress)
                result.changes.finish()
            else:
                with tempfile.NamedTemporaryFile(dir=self.folder, suffix=".tmp", delete=False) as stream:
                    result.temporary = Path(stream.name)
                    writer = Writer(stream, result.created, str(self.folder))
                    self.walk(result, token, check, progress, writer=writer)
                    if not any(v["status"] != "error" for v in result.volumes):
                        raise OSError("所有卷均无法读取")
                    writer.finish(result.volumes)
                    stream.flush()
                    os.fsync(stream.fileno())
                progress(-1, "校验基线")
                with result.temporary.open("rb") as stream:
                    verify(stream, check)
                name = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                stamp = result.temporary.stat().st_mtime_ns
                result.destination = self.folder / f"{name}_{stamp}_{writer.digest.hexdigest()[:16]}.ndsa"
            check()
            result.seconds = time.perf_counter() - started
            return result
        except BaseException:
            result.close()
            raise

    def compare(self, result, baseline, token, check, progress):
        progress(-1, "校验基线")
        try:
            if baseline.modified or inspect(baseline.path) != baseline:
                raise InvalidBaseline("基线已被修改")
            with baseline.path.open("rb") as stream:
                header = verify(stream, check)
                if result.newer:
                    self.compare_saved(result, stream, header, check, progress)
                    if inspect(baseline.path) != baseline:
                        raise InvalidBaseline("旧基线已被修改")
                    return
                old_drive, old_path = os.path.splitdrive(header["exclusion"])
                new_drive, new_path = os.path.splitdrive(str(self.folder))
                if old_path != new_path or (old_drive != new_drive and not old_drive):
                    raise InvalidBaseline("快照排除范围不同")
                self.walk(result, token, check, progress, stream=stream, previous=header["volumes"],
                          old_drive=old_drive)
                verify(stream, check)
                if inspect(baseline.path) != baseline:
                    raise InvalidBaseline("对比期间基线已被修改")
        except (InvalidBaseline, KeyError, TypeError, ValueError, OverflowError, struct.error,
                FileNotFoundError) as exc:
            if result.newer and result.newer.path in self.modified:
                raise
            self.modified.add(baseline.path)
            raise InvalidBaseline("基线已被修改或不兼容，请重新建立") from exc

    def compare_saved(self, result, stream, header, check, progress):
        newer = result.newer
        try:
            if newer.modified or inspect(newer.path) != newer:
                raise InvalidBaseline("新基线已被修改")
            with newer.path.open("rb") as other:
                current = verify(other, check)
                old = {v["id"]: v for v in header["volumes"] if v["id"]}
                for volume in current["volumes"]:
                    check()
                    root = volume["root"]
                    prior = old.pop(volume["id"], None)
                    summary = dict(volume)
                    result.volumes.append(summary)
                    if (not prior or prior["status"] == "error" or volume["status"] == "error"
                            or prior["fs"] != volume["fs"]
                            or self.exclusion(header, prior) != self.exclusion(current, volume)):
                        summary.update(status="error", error="卷身份、覆盖范围或可用性不同")
                        continue
                    progress(-1, f"{root} 正在读取两份基线")
                    before = VolumeIndex(stream, prior, check)
                    after = VolumeIndex(other, volume, check)
                    comparison = Compare(before, root, result.changes, check)
                    if prior["status"] == "partial":
                        summary.update(status="partial", error="旧基线部分缺失")
                    comparison.compare_index(after, progress)
                    del before, after, comparison
                for prior in old.values():
                    root = prior["root"]
                    result.volumes.append(dict(root=root, status="error", error="新基线缺少此卷",
                                               count=0, errors=[]))
                verify(other, check)
                if inspect(newer.path) != newer:
                    raise InvalidBaseline("新基线已被修改")
        except (InvalidBaseline, KeyError, TypeError, ValueError, OverflowError, struct.error,
                FileNotFoundError) as exc:
            self.modified.add(newer.path)
            raise InvalidBaseline("新基线已被修改或不兼容") from exc
        verify(stream, check)

    @staticmethod
    def exclusion(header, volume):
        path = header["exclusion"]
        if os.path.splitdrive(path)[0].lower() != os.path.splitdrive(volume["root"])[0].lower():
            return None
        if os.path.normcase(os.path.commonpath([path, volume["root"]])) == os.path.normcase(volume["root"]):
            return os.path.normcase(os.path.relpath(path, volume["root"]))
        return None

    def walk(self, result, token, check, progress, writer=None, stream=None, previous=(), old_drive=""):
        old = {v["id"]: v for v in previous if v["id"]}
        for source in self.volumes():
            check()
            root = source["root"]
            if writer:
                writer.flush()
                start = writer.stream.tell()
            else:
                start = 0
            volume = dict(source, started=now(), start=start, count=0, directories=0,
                          errors=[], status="error")
            result.volumes.append(volume)
            progress(-1, f"{root} 正在准备扫描")
            compare = None
            if stream:
                prior = old.pop(source["id"], None)
                excluded_before = prior and os.path.splitdrive(prior["root"])[0].lower() == old_drive.lower()
                excluded_now = os.path.splitdrive(root)[0].lower() == self.folder.drive.lower()
                if source["error"] or not prior or prior["status"] == "error" or prior["fs"] != source["fs"]:
                    volume["error"] = source["error"] or "新卷、身份变化或基线不可用"
                elif excluded_before != excluded_now:
                    volume["error"] = "快照目录所在卷已变化"
                else:
                    progress(-1, f"{root} 建立目录索引")
                    index = VolumeIndex(stream, prior, check)
                    compare = Compare(index, root, result.changes, check)
            if not volume["error"]:
                volume["directories"] = 1
                scan = VolumeScan(volume, str(self.folder), writer, compare, check, progress)
                scan.run(self.filesystem, token)
                del scan, compare
                if stream:
                    del index
                    if prior["status"] == "partial" and volume["status"] == "completed":
                        volume["status"] = "partial"
                        volume["error"] = "基线部分缺失"
            if writer:
                writer.flush()
                end = writer.stream.tell()
            else:
                end = 0
            volume.update(end=end, ended=now())
        for prior in old.values():
            root = prior["root"]
            result.volumes.append(dict(root=root, status="error", error="卷离线或身份变化",
                                       count=0, errors=[]))
