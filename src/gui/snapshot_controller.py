"""主面板快照任务。候选基线只在当前任务成功结束后提交。"""
import os
import sqlite3
from PyQt5.QtCore import QObject
from PyQt5.QtWidgets import QDialog

from src.gui.scan_worker import ScanWorker
from src.gui.snapshot_dialogs import BaselineDialog, ResultDialog, choose, confirm, notify, prompt
from src.services.snapshot_service import SnapshotService, Cancelled


class SnapshotController(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.nav = window.navigation_bar
        self.service = SnapshotService()
        self.worker = None
        self.history = {}
        self.nav.snapshot_switch.toggled.connect(self.sync)
        self.nav.record_button.clicked.connect(self.record)
        self.nav.compare_button.clicked.connect(self.compare)
        self.nav.baselines_button.clicked.connect(self.manage)
        self.sync()

    def sync(self):
        nav = self.nav
        visible = os.name == "nt" and self.window.navigation_service.current_path is None
        enabled = nav.snapshot_switch.isChecked()
        self.records = self.service.baselines() if visible else []
        nav.snapshot_switch.setVisible(visible)
        nav.record_button.setVisible(visible and enabled)
        nav.compare_button.setVisible(visible and enabled)
        nav.baselines_button.setVisible(visible and enabled and len(self.records) > 1)
        idle = not self.worker and not self.window.is_analyzing
        nav.snapshot_switch.setEnabled(idle)
        nav.compare_button.setEnabled(idle and any(not r.modified for r in self.records))
        nav.record_button.setEnabled(idle)
        nav.baselines_button.setEnabled(idle)
        nav.snapshot_switch.setToolTip("\n".join(
            f"{r.created}  {r.path}" + ("（已被修改）" if r.modified else "")
            for r in self.records) or "开启后可记录元数据和对比快照")
        if self.records and not self.window.is_analyzing:
            record = self.records[0]
            state = "（已被修改）" if record.modified else ""
            self.window.statusBar().showMessage(f"最近基线 {record.created}  {record.path}{state}")

    def record(self):
        if self.worker or self.window.is_analyzing or not self.nav.snapshot_switch.isChecked():
            return
        self.sync()
        replace = None
        if self.records:
            action = prompt(
                self.window, "记录元数据", "已有基线，是否新建一份？",
                ("新建基线", "替换基线", "取消"),
                help_text="新建基线会保留旧基线；替换基准则用新结果覆盖所选基线。"
                          "基线记录路径、类型、逻辑大小、修改时间和属性，不记录文件内容。")
            if action == 2:
                replace = choose(
                    self.window, self.records, "选择要替换的基线",
                    help_text="选择一份将被新基线替换的旧基线；替换完成后旧基线会从列表中移除。")
                if not replace:
                    return
            elif action != 1:
                return
        message = ("将重新扫描所有本地固定卷，包含隐藏项目。\n"
                   "按三盘约 200～300 万项估算，需 20～30 秒，压缩后约占用 30～50 MB 空间。\n"
                   f"保存位置：{self.service.folder}")
        if replace:
            message += f"\n将替换 {replace.created} 的基线\n{replace.path}"
        if not confirm(
                self.window, "记录元数据", message,
                help_text="将扫描本地固定卷的文件路径、类型、逻辑大小、修改时间和属性，"
                          "压缩后约为原文本数据的 30%；扫描期间请不要关闭程序。"):
            return
        self.start(replace=replace)

    def compare(self):
        record = choose(
            self.window, [r for r in self.records if not r.modified], "对比快照",
            help_text="选择一份基线，程序会重新扫描当前状态并与该基线对比，"
                      "差异按目录汇总显示；未读目录和权限不足不会误报为删除。")
        if record:
            self.start(record)

    def manage(self):
        dialog = BaselineDialog(self.window, list(self.records), self.history, self.delete)
        accepted = dialog.exec_() == QDialog.Accepted
        self.sync()
        if accepted:
            if dialog.pair:
                self.start(dialog.pair[0], newer=dialog.pair[1])
            elif dialog.view:
                self.show_result(dialog.selection, self.history[dialog.selection.path])
            else:
                self.start(dialog.selection)
        dialog.deleteLater()

    def delete(self, record):
        self.service.delete(record)
        self.forget(record.path)

    def forget(self, path):
        result = self.history.pop(path, None)
        if result:
            result.close()

    def start(self, baseline=None, replace=None, newer=None):
        if self.worker or self.window.is_analyzing:
            return
        self.baseline = baseline
        self.replace = replace
        self.result = None
        self.error = ""

        def job(token, progress, preview):
            try:
                self.result = self.service.scan(token, progress, baseline, newer=newer)
            except Cancelled:
                pass
            except Exception as exc:
                self.error = str(exc)

        self.worker = ScanWorker(job, self)
        self.worker.progress_updated.connect(self.window.on_progress_updated)
        self.worker.finished.connect(self.finished)
        self.window.on_analysis_started()
        if hasattr(self.window, "scan_backend_combo"):
            self.window.scan_backend_combo.setEnabled(False)
        self.sync()
        self.worker.start()

    def finished(self):
        worker = self.worker
        if worker is None:
            return
        self.worker = None
        worker.deleteLater()
        window = self.window
        window.is_analyzing = False
        window._progress_timer.stop()
        window._pending_progress = None
        window.progress_bar.hide()
        window.progress_bar.setRange(0, 100)
        if hasattr(window, "scan_backend_combo"):
            window.scan_backend_combo.setEnabled(True)
        self.nav.set_stop_button_visible(False)
        result = self.result
        self.result = None
        try:
            if worker.cancel_token.is_cancelled() or not result:
                if self.error and not worker.cancel_token.is_cancelled():
                    notify(window, "快照失败", self.error,
                           help_text="请检查磁盘权限、剩余空间和基线文件状态后重试。")
                window.statusBar().showMessage("快照已取消" if not self.error else "快照失败")
            elif self.baseline:
                if not result.newer:
                    self.forget(self.baseline.path)
                self.show_result(self.baseline, result)
            else:
                self.save(result)
        except (OSError, ValueError, sqlite3.Error) as exc:
            notify(window, "快照失败", str(exc))
        finally:
            if result and self.history.get(self.baseline.path if self.baseline else None) is not result:
                result.close()
            self.sync()

    def save(self, result):
        if result.partial and not confirm(
                self.window, "部分完成", result.summary() + "\n是否保存这份不完整的基线？",
                help_text="部分目录因权限或占用未能读取；保存后对比时会将这些目录标为无法确认，"
                          "不会据此误报删除。"):
            return False
        self.service.commit(result, self.replace)
        if self.replace:
            self.forget(self.replace.path)
        notify(self.window, "基线已保存",
               f"{result.destination}\n{result.destination.stat().st_size:,} B\n{result.summary()}",
               result.destination.parent,
               help_text="基线已写入保存位置；可在「基线管理」中查看、对比或删除，"
                         "也可以通过「对比快照」重新扫描并与它比较。")
        return True

    def show_result(self, record, result):
        try:
            result.changes.restore()
            dialog = ResultDialog(self.window, record, result)
            dialog.exec_()
            dialog.deleteLater()
        finally:
            if not result.newer and result.changes.path.exists() and result.changes.archive_result():
                self.history[record.path] = result

    def shutdown(self):
        if self.worker:
            self.worker.cancel()
            self.worker.wait()
            self.worker = None
            if self.result:
                self.result.close()
        for result in self.history.values():
            result.close()
        self.history.clear()
