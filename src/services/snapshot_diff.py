"""按父目录比较，只有确认父目录完整时才推断缺失项。"""
from collections import Counter
import json
import os
import sqlite3
import tempfile
import zlib
from contextlib import closing
from datetime import datetime
from pathlib import Path

from src.core.scan_models import ItemType

ADDED, DELETED, MODIFIED, TYPE = "新增", "删除", "修改", "类型变化"
KINDS = (ADDED, DELETED, MODIFIED, TYPE)
LABELS = {ItemType.FILE: "文件", ItemType.DIRECTORY: "目录", ItemType.SYMLINK: "链接/重解析点"}


def describe(meta):
    if meta is None:
        return "—"
    fields = [LABELS[meta.kind]]
    if meta.size is not None:
        fields.append(f"{meta.size} B")
    if meta.modified is not None:
        fields.append(f"mtime {meta.modified} ns")
    if meta.attributes is not None:
        fields.append(f"属性 {meta.attributes:#x}")
    return " · ".join(fields)


def metadata_json(meta):
    if meta is None:
        return None
    return json.dumps({
        "type": meta.kind.value,
        "size_bytes": meta.size,
        "modified_unix_ns": str(meta.modified) if meta.modified is not None else None,
        "attributes": meta.attributes,
    }, separators=(",", ":"))


class Changes:
    """仅保存差异，使用 SQLite 临时库分页查询。每次查询独立连接。"""

    def __init__(self, path):
        self.path = path
        self.counts = Counter()
        self.archive = None
        self.connection = sqlite3.connect(path)
        try:
            self.connection.execute(
                "CREATE TABLE changes (volume, parent, name, kind, fields, before, after, old_json, new_json)")
        except sqlite3.Error:
            self.connection.close()
            raise

    def add(self, volume, parent, name, kind, fields="", before=None, after=None):
        self.counts[kind] += 1
        values = (volume, parent, name, kind, fields, describe(before), describe(after))
        display = tuple(v.encode("utf-8", "backslashreplace").decode() for v in values)
        self.connection.execute("INSERT INTO changes VALUES (?,?,?,?,?,?,?,?,?)",
                                (*display, metadata_json(before), metadata_json(after)))

    def export_json(self, folder, baseline, result, token):
        """按原始顺序导出全部差异，写入成功后才发布正式文件。"""
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        target = folder / f"NDSA_diff_{stamp}.json"
        report = {
            "schema_version": 1,
            "comparison": "baseline_to_baseline" if result.newer else "baseline_to_scan",
            "before": {"baseline": baseline.label, "time": baseline.created},
            "after": {"baseline": result.newer.label if result.newer else None, "time": result.created},
            "counts": {kind: self.counts[kind] for kind in KINDS},
            "volumes": [{"root": v["root"], "items": v["count"]} for v in result.compared_volumes],
        }
        temporary = None
        try:
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db, \
                    tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder,
                                                suffix=".tmp", delete=False) as out:
                temporary = Path(out.name)
                header = json.dumps(report, ensure_ascii=False, indent=2)
                out.write(header[:-1] + ',\n  "changes": [')
                rows = db.execute(
                    "SELECT volume, parent, name, kind, fields, old_json, new_json FROM changes ORDER BY rowid")
                for index, (volume, parent, name, kind, fields, old, new) in enumerate(rows):
                    if index % 256 == 0 and token.is_cancelled():
                        return None
                    entry = {
                        "volume": volume, "path": os.path.join(parent, name) if name else parent,
                        "kind": kind, "changed_fields": fields.split("、") if fields else [],
                        "before": json.loads(old) if old else None,
                        "after": json.loads(new) if new else None,
                    }
                    out.write((",\n" if index else "\n") + json.dumps(entry, ensure_ascii=False))
                out.write("\n  ]\n}\n")
            if token.is_cancelled():
                return None
            temporary.rename(target)
            temporary = None
            return target
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def finish(self):
        self.connection.execute("CREATE INDEX by_parent ON changes(parent)")
        self.connection.commit()
        self.connection.close()
        self.connection = None

    def archive_result(self):
        """小型结果可在会话内重看，大型结果按需重新对比。"""
        if self.path.stat().st_size <= 8 * 1024 * 1024:
            self.archive = zlib.compress(self.path.read_bytes(), 1)
        self.path.unlink()
        return self.archive is not None

    def restore(self):
        if self.archive is not None:
            with self.path.open("xb") as stream:
                stream.write(zlib.decompress(self.archive))

    def page(self, volume, kind, search, parent, offset, limit=100):
        conditions = []
        values = []
        for column, value in (("volume", volume), ("kind", kind), ("parent", parent)):
            if value:
                conditions.append(column + " = ?")
                values.append(value)
        if search:
            conditions.append("instr(rtrim(parent, char(92)) || char(92) || name, ?) > 0")
            values.append(search)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        if parent:
            fields = "name, kind, fields, before, after"
            group = " ORDER BY rowid"
        else:
            fields = "parent, " + ", ".join("sum(kind = ?)" for _ in KINDS)
            values = list(KINDS) + values
            group = " GROUP BY parent ORDER BY parent"
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("SELECT " + fields + " FROM changes" + where + group +
                              " LIMIT ? OFFSET ?", values + [limit + 1, offset]).fetchall()

    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None
        self.path.unlink(missing_ok=True)
        self.archive = None


class Compare:
    def __init__(self, index, root, changes, check):
        self.index = index
        self.root = root
        self.changes = changes
        self.check = check
        self.pending = {root: 1}

    def report(self, path, name, *args):
        self.changes.add(self.root, path, name, *args)

    def missing(self, parent, name, previous):
        self.report(parent, name, DELETED, "", previous)
        stack = [(os.path.join(parent, name), previous.directory)] if previous.directory else []
        while stack:
            self.check()
            path, number = stack.pop()
            _, children = self.index.get(number)
            for child, meta in children.items():
                self.report(path, child, DELETED, "", meta)
                if meta.directory:
                    stack.append((os.path.join(path, child), meta.directory))

    def compare_item(self, path, name, old, new):
        if old.kind != new.kind:
            self.report(path, name, TYPE, "类型", old, new)
            if old.directory:
                self.missing_children(os.path.join(path, name), old.directory)
            return
        changed = []
        for field, label in (("size", "大小"), ("modified", "修改时间"), ("attributes", "属性")):
            if field == "size" and old.kind is not ItemType.FILE:
                continue
            left, right = getattr(old, field), getattr(new, field)
            if left is not None and right is not None and left != right:
                changed.append(label)
        if changed:
            self.report(path, name, MODIFIED, "、".join(changed), old, new)

    def missing_children(self, path, number):
        _, children = self.index.get(number)
        for name, old in children.items():
            self.missing(path, name, old)

    def directory(self, path, items, complete, failed):
        number = self.pending.pop(path)
        if number is None:
            return
        old_complete, old_items = self.index.get(number) if number else (True, {})
        for name, new in items:
            old = old_items.pop(name, None)
            if old:
                self.compare_item(path, name, old, new)
            elif old_complete:
                self.report(path, name, ADDED, "", None, new)
            if new.kind is ItemType.DIRECTORY:
                self.pending[os.path.join(path, name)] = old.directory if old else (
                    0 if old_complete else None)
        if complete:
            for name, old in old_items.items():
                if name not in failed:
                    self.missing(path, name, old)

    def compare_index(self, newer, progress):
        """按新基线的目录顺序读取，旧基线按父目录编号查找。"""
        paths = {1: self.root}
        for number in range(1, len(newer.offsets)):
            self.check()
            path = paths.pop(number)
            complete, items = newer.get(number)
            for name, meta in items.items():
                if meta.directory:
                    paths[meta.directory] = os.path.join(path, name)
            self.directory(path, items.items(), complete, set())
            if number % 256 == 0:
                progress(-1, f"{self.root} 对比基线 · {number:,} 个目录")
