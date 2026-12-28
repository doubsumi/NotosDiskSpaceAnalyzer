from pathlib import Path
import os
import json

import pytest

from src.core.filesystem import FileSystem
from src.core.scanner import CancellationToken
from src.services.snapshot_format import InvalidBaseline
from src.services.snapshot_service import Cancelled, SnapshotService


@pytest.fixture
def snapshot(tmp_path):
    root = tmp_path / "volume"
    root.mkdir()
    volumes = [dict(root=str(root), id="disk", fs="NTFS", error="")]
    service = SnapshotService(root / "Snapshots", lambda: volumes)
    yield service, root, volumes
    for baseline in service.baselines():
        service.delete(baseline)


def scan(service, baseline=None):
    return service.scan(CancellationToken(), lambda *_: None, baseline)


def create(service):
    result = scan(service)
    service.commit(result)
    return service.baselines()[0]


def test_multiple_baselines_and_diff(snapshot):
    service, root, volumes = snapshot
    (root / "子目录").mkdir()
    old = root / "子目录" / "原名"
    old.write_bytes(b"a")
    (root / "keep").write_bytes(b"a")
    (root / "folder").mkdir()
    (root / "folder" / "child").touch()
    first = create(service)
    old.rename(old.with_name("新名"))
    (root / "keep").write_bytes(b"longer")
    (root / "folder" / "child").unlink()
    (root / "folder").rmdir()
    (root / "folder").touch()
    second = create(service)
    assert len(service.baselines()) == 2
    result = scan(service, first)
    try:
        counts = result.changes.counts
        assert counts["新增"] == 1
        assert counts["删除"] == 2
        assert counts["类型变化"] == 1
        assert counts["修改"] >= 1
        assert result.volumes[0]["count"] == 4
    finally:
        result.close()
    result = scan(service, second)
    try:
        assert not result.changes.counts
    finally:
        result.close()


def test_offline_and_permission_errors(snapshot):
    service, root, volumes = snapshot
    (root / "blocked").mkdir()
    (root / "blocked" / "file").touch()
    os.utime(root / "blocked", (1700000000, 1700000000))
    baseline = create(service)

    class Limited(FileSystem):
        def scandir(self, path):
            if Path(path).name == "blocked":
                raise PermissionError
            return super().scandir(path)

    service.filesystem = Limited()
    result = scan(service, baseline)
    try:
        assert result.partial
        assert result.changes.counts["删除"] == 0
        assert not result.changes.counts
        assert not result.changes.page("", "", "", "", 0)
        assert "未读" not in result.summary()
        path = result.changes.export_json(root.parent / "Downloads", baseline, result, CancellationToken())
        report = json.loads(path.read_text(encoding="utf-8"))
        assert not report["changes"]
        assert set(report["counts"]) == {"新增", "删除", "修改", "类型变化"}
        assert set(report["volumes"][0]) == {"root", "items"}
        assert "partial" not in report
    finally:
        result.close()
    volumes.clear()
    result = scan(service, baseline)
    try:
        assert result.partial and result.changes.counts["删除"] == 0
        assert not result.compared_volumes
    finally:
        result.close()


def test_modified_baseline_and_cancellation(snapshot):
    service, root, _ = snapshot
    baseline = create(service)
    token = CancellationToken()
    with pytest.raises(Cancelled):
        service.scan(token, lambda *_: token.cancel())
    assert not list(service.folder.glob("*.tmp"))
    baseline.path.chmod(0o600)
    data = bytearray(baseline.path.read_bytes())
    data[16] ^= 1
    baseline.path.write_bytes(data)
    baseline.path.chmod(0o400)
    with pytest.raises(InvalidBaseline):
        scan(service, service.baselines()[0])
    assert service.baselines()[0].modified
    assert not list(service.folder.glob("*.diff"))


def test_unreadable_baseline_and_replacement(snapshot):
    service, root, _ = snapshot
    (root / "blocked").mkdir()
    (root / "blocked" / "hidden").touch()
    original = service.filesystem

    class Limited(FileSystem):
        def scandir(self, path):
            if Path(path).name == "blocked":
                raise PermissionError
            return super().scandir(path)

    service.filesystem = Limited()
    first = create(service)
    service.filesystem = original
    result = scan(service, first)
    try:
        assert result.partial
        assert result.changes.counts["新增"] == 0
        assert not result.changes.counts
    finally:
        result.close()
    candidate = scan(service)
    service.commit(candidate, first)
    assert not first.path.exists()
    assert len(service.baselines()) == 1


def test_hardlinks_and_metadata(snapshot):
    service, root, _ = snapshot
    source = root / "file"
    source.write_bytes(b"abc")
    os.link(source, root / "alias")
    baseline = create(service)
    stamp = source.stat().st_mtime_ns
    (root / "alias").unlink()
    os.utime(source, ns=(stamp, stamp - 1_000_000_000))
    result = scan(service, baseline)
    try:
        assert result.changes.counts["修改"] == 1
        assert len(result.changes.page("", "删除", "alias", str(root), 0)) == 1
    finally:
        result.close()


def test_failed_replacement_preserves_original(snapshot, monkeypatch):
    service, root, _ = snapshot
    original = create(service)
    candidate = scan(service)
    original_data = original.path.read_bytes()

    def deny_delete(record):
        raise PermissionError

    monkeypatch.setattr(service, "delete", deny_delete)
    try:
        with pytest.raises(PermissionError):
            service.commit(candidate, original)
        assert original.path.read_bytes() == original_data
        assert service.baselines() == [original]
    finally:
        monkeypatch.undo()
        candidate.close()


def test_attribute_change_and_relocated_volume(snapshot):
    service, root, volumes = snapshot
    file = root / "file"
    file.touch()
    baseline = create(service)
    moved = root.with_name("renamed")
    root.rename(moved)
    volumes[0]["root"] = str(moved)
    try:
        # 模拟同一卷从另一挂载点访问，基线目录位于独立位置。
        moved.joinpath("Snapshots").rename(root.parent / "Snapshots")
        service.folder = root.parent / "Snapshots"
        with pytest.raises(InvalidBaseline):
            scan(service, service.baselines()[0])
        service.folder.rename(moved / "Snapshots")
    finally:
        moved.rename(root)
        volumes[0]["root"] = str(root)
        service.folder = root / "Snapshots"
    if os.name == "nt":
        file.chmod(0o400)
        result = scan(service, baseline)
        try:
            assert result.changes.counts["修改"] == 1
        finally:
            file.chmod(0o600)
            result.close()


def test_volume_identity_survives_mount_change(snapshot):
    service, root, volumes = snapshot
    service.folder = root.parent / "Snapshots"
    (root / "folder").mkdir()
    (root / "folder" / "file").touch()
    os.utime(root / "folder", (1700000000, 1700000000))
    baseline = create(service)
    moved = root.with_name("other_mount")
    root.rename(moved)
    volumes[0]["root"] = str(moved)
    result = scan(service, baseline)
    try:
        assert not result.changes.counts
    finally:
        result.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows 主面板")
def test_snapshot_controls_and_result_dialog(snapshot, monkeypatch):
    from PyQt5.QtWidgets import QApplication, QDialog, QLabel
    from src.gui.main_window import MainWindow
    from src.gui.snapshot_dialogs import ResultDialog, BaselineDialog

    app = QApplication.instance() or QApplication([])
    service, root, _ = snapshot
    monkeypatch.setattr("src.gui.snapshot_controller.SnapshotService", lambda: service)
    window = MainWindow()
    assert not window.windowIcon().isNull()
    assert not window.title_bar.app_icon.pixmap().isNull()
    controller = window.snapshots
    nav = window.navigation_bar
    monkeypatch.setattr(QDialog, "exec_", lambda self: 1 if self.windowTitle() != "基线已保存" else 2)
    try:
        assert nav.compare_button.isHidden()
        assert nav.record_button.isHidden()
        assert nav.snapshot_switch.text() == "开启元数据快照"
        assert not nav.snapshot_switch.isChecked()
        nav.snapshot_switch.click()
        assert controller.worker is None
        assert not service.baselines()
        assert not nav.record_button.isHidden()
        assert not nav.compare_button.isHidden()
        assert not nav.compare_button.isEnabled()
        assert nav.baselines_button.isHidden()
        assert nav.snapshot_switch.text() == "关闭元数据快照"
        assert not nav.record_button.isCheckable()
        assert "border-radius: 14px" in nav.record_button.styleSheet()
        assert nav.snapshot_switch.height() == nav.record_button.height()
        nav.record_button.click()
        assert nav.record_button.text() == "记录元数据"
        assert not nav.snapshot_switch.isEnabled()
        assert nav.record_button.height() == nav.refresh_button.height() == nav.theme_switch.height()
        assert not nav.record_button.isEnabled()
        assert controller.worker.wait(5000)
        app.processEvents()
        assert nav.compare_button.isEnabled()
        assert nav.baselines_button.isHidden()
        for number in range(105):
            (root / str(number)).touch()

        def view(dialog):
            assert dialog.tree.columnCount() == 5
            assert dialog.kind.findText("无法确认") == -1
            assert not dialog.windowIcon().isNull()
            dialog.tree.header().resizeSection(0, 360)
            assert dialog.tree.columnWidth(0) == 360
            item = dialog.tree.topLevelItem(0)
            parent_path = item.data(0, ResultDialog.PATH_ROLE)
            assert parent_path
            dialog.expand(item)
            assert item.childCount() == 101
            assert item.child(0).data(0, ResultDialog.PATH_ROLE).startswith(parent_path)
            dialog.more(item.child(100), 0)
            assert item.childCount() == 6
            dialog.search.setText("104")
            dialog.refresh()
            assert dialog.tree.topLevelItem(0).text(1) == "1"
            downloads = root.parent / "Downloads"
            monkeypatch.setattr("src.gui.snapshot_dialogs.QStandardPaths.writableLocation",
                                lambda _: str(downloads))
            monkeypatch.setattr("src.gui.snapshot_dialogs.notify", lambda *_: None)
            dialog.save_button.click()
            assert dialog.export_worker.wait(5000)
            app.processEvents()
            report = json.loads(next(downloads.glob("*.json")).read_text(encoding="utf-8"))
            assert report["comparison"] == "baseline_to_scan"
            assert len(report["changes"]) == 105
            assert report["changes"][0]["after"]["size_bytes"] == 0
            assert dialog.save_button.isEnabled()
            return 0

        monkeypatch.setattr(ResultDialog, "exec_", view)
        nav.compare_button.click()
        assert controller.worker.wait(5000)
        app.processEvents()
        assert controller.history
        assert not list(service.folder.glob("*.diff"))
        create(service)
        controller.sync()
        assert not nav.baselines_button.isHidden()
        dialog = BaselineDialog(window, list(controller.records), controller.history, controller.delete)
        assert dialog.table.rowCount() == 2
        assert not dialog.windowIcon().isNull()
        assert any("Shift" in label.text() for label in dialog.findChildren(QLabel))
        dialog.table.selectAll()
        dialog.pair_button.click()
        assert dialog.pair == list(reversed(controller.records))
        dialog.table.selectRow(0)
        dialog.delete()
        assert len(service.baselines()) == 1
        nav.snapshot_switch.click()
        assert nav.record_button.isHidden()
        assert nav.compare_button.isHidden()
        assert nav.snapshot_switch.text() == "开启元数据快照"
        assert len(service.baselines()) == 1
        assert nav.record_button.text() == "记录元数据"
    finally:
        window.close()


def test_compare_saved_baselines_without_scanning(snapshot):
    service, root, volumes = snapshot
    (root / "old").touch()
    (root / "folder").mkdir()
    (root / "folder" / "a").touch()
    before = create(service)
    (root / "old").unlink()
    (root / "folder" / "a").write_bytes(b"new")
    (root / "new").mkdir()
    (root / "new" / "b").touch()
    after = create(service)
    service.volumes = lambda: pytest.fail("双基线对比不应读取磁盘清单")
    result = service.scan(CancellationToken(), lambda *_: None, before, newer=after)
    try:
        assert result.changes.counts["新增"] == 2
        assert result.changes.counts["删除"] == 1
        assert result.changes.counts["修改"] >= 1
        assert result.changes.page("", "修改", "a", str(root / "folder"), 0)[0][0] == "a"
        folder = root.parent / "Downloads"
        path = result.changes.export_json(folder, before, result, CancellationToken())
        report = json.loads(path.read_text(encoding="utf-8"))
        assert report["comparison"] == "baseline_to_baseline"
        assert report["after"]["baseline"] == after.label
        changed = next(row for row in report["changes"] if row["path"] == str(root / "folder" / "a"))
        assert changed["before"]["size_bytes"] == 0
        assert changed["after"]["size_bytes"] == 3
        assert "大小" in changed["changed_fields"]
        token = CancellationToken()
        token.cancel()
        assert result.changes.export_json(folder, before, result, token) is None
        assert list(folder.iterdir()) == [path]
    finally:
        result.close()
    assert not list(service.folder.glob("*.diff"))


def test_compare_saved_incomplete_directory(snapshot):
    service, root, _ = snapshot
    (root / "blocked").mkdir()
    (root / "blocked" / "file").touch()
    os.utime(root / "blocked", (1700000000, 1700000000))
    before = create(service)

    class Limited(FileSystem):
        def scandir(self, path):
            if Path(path).name == "blocked":
                raise PermissionError
            return super().scandir(path)

    service.filesystem = Limited()
    after = create(service)
    result = service.scan(CancellationToken(), lambda *_: None, before, newer=after)
    try:
        assert result.partial
        assert result.changes.counts["删除"] == 0
        assert not result.changes.counts
        path = result.changes.export_json(root.parent / "Downloads", before, result, CancellationToken())
        report = json.loads(path.read_text(encoding="utf-8"))
        assert not report["changes"]
        assert "无法确认" not in report["counts"]
        assert "unread" not in report["volumes"][0]
    finally:
        result.close()


def test_baseline_uses_compressed_chunks(snapshot):
    import struct
    import zlib
    from src.services.snapshot_format import BLOCK, CHUNK, MAGIC_V2

    service, root, _ = snapshot
    for i in range(2000):
        (root / f"file_{i:04d}.txt").write_text("x")

    baseline = create(service)
    data = baseline.path.read_bytes()
    assert data[:8] == MAGIC_V2

    raw_len, stored_len, crc = CHUNK.unpack_from(data, 8)
    assert raw_len > BLOCK.size
    assert stored_len < raw_len
    start = 8 + CHUNK.size
    raw = zlib.decompress(data[start:start + stored_len])
    assert len(raw) == raw_len
    assert zlib.crc32(raw) == crc


def test_help_dialog_shows_description_on_whats_this(monkeypatch):
    from PyQt5.QtCore import QEvent
    from PyQt5.QtWidgets import QApplication
    from src.gui import snapshot_dialogs as dialogs

    app = QApplication.instance() or QApplication([])
    calls = []
    monkeypatch.setattr(dialogs, "prompt", lambda *args, **kwargs: calls.append((args, kwargs)))
    dialog = dialogs.HelpDialog(None, "简短说明")
    try:
        assert dialog.event(QEvent(QEvent.EnterWhatsThisMode))
        app.processEvents()
        assert calls
        assert any(call[0][1] == "帮助" and call[0][2] == "简短说明" for call in calls)
    finally:
        dialog.deleteLater()
        app.processEvents()


def test_rounded_menu_is_translucent():
    from PyQt5.QtCore import Qt
    from PyQt5.QtWidgets import QApplication
    from src.gui.snapshot_dialogs import rounded_menu

    app = QApplication.instance() or QApplication([])
    menu = rounded_menu(None)
    try:
        assert menu.testAttribute(Qt.WA_TranslucentBackground)
        assert menu.windowFlags() & Qt.FramelessWindowHint
        assert menu.windowFlags() & Qt.NoDropShadowWindowHint
    finally:
        menu.deleteLater()
        app.processEvents()


def test_reveal_in_explorer_falls_back_to_parent(tmp_path, monkeypatch):
    if os.name != "nt":
        pytest.skip("资源管理器功能仅支持 Windows")
    from src.gui import snapshot_dialogs as dialogs

    calls = []
    monkeypatch.setattr(dialogs.subprocess, "run", lambda *args, **kwargs: calls.append(args))
    folder = tmp_path / "folder"
    folder.mkdir()
    dialogs.reveal_in_explorer(folder / "missing.txt")
    assert calls and str(folder) in calls[0][0]


def test_legacy_v1_baseline_remains_readable(tmp_path):
    """v2 只改变存储编码；旧版 v1 基线仍可正常读取对比。"""
    import hashlib
    import json
    import struct
    import zlib
    from src.core.scan_models import ItemType
    from src.services import snapshot_format as fmt

    root = str(tmp_path / "volume")
    items_root = [
        ("a.txt", fmt.Metadata(ItemType.FILE, 10, 111, 0x20)),
        ("sub", fmt.Metadata(ItemType.DIRECTORY, None, 222, 0x10, directory=2)),
    ]
    items_sub = [("b.txt", fmt.Metadata(ItemType.FILE, 20, 333, 0x20))]
    blocks = []
    for number, parent, items in ((1, 0, items_root), (2, 1, items_sub)):
        data = fmt.encode_directory(number, parent, True, items)
        blocks.append(fmt.BLOCK.pack(len(data), zlib.crc32(data)) + data)

    created = "2026-12-29T00:00:00+08:00"
    stream = bytearray(fmt.MAGIC_V1)
    stream.extend(b"".join(blocks))
    volume_start = len(fmt.MAGIC_V1)
    volume_end = len(stream)
    header = dict(
        created=created, policy=fmt.POLICY, exclusion=str(tmp_path), count=1,
        volumes=[dict(root=root, id="disk", fs="NTFS", error="", status="completed",
                      started=created, ended=created, start=volume_start, end=volume_end,
                      count=3, directories=2, errors=[])],
    )
    header_bytes = json.dumps(header, ensure_ascii=True, separators=(",", ":")).encode()
    offset = len(stream)
    stream.extend(header_bytes)
    stream.extend(struct.pack("<Q", offset))
    digest = hashlib.sha256(stream).digest()
    stream.extend(digest + fmt.END)

    path = tmp_path / "legacy.ndsa"
    path.write_bytes(stream)
    with path.open("rb") as handle:
        parsed, parsed_digest, _ = fmt.read_header(handle)
        assert parsed["created"] == created
        assert parsed_digest == digest
        index = fmt.VolumeIndex(handle, parsed["volumes"][0], lambda: None)
        complete, items = index.get(1)
        assert complete and set(items) == {"a.txt", "sub"}
        assert index.get(2)[1]["b.txt"].size == 20
