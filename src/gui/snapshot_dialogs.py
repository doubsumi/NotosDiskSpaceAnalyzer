"""基线选择、管理和分页展示。"""
import os
import sqlite3
import subprocess
from pathlib import Path
from PyQt5.QtCore import Qt, QUrl, QStandardPaths, QEvent, QTimer
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu,
    QPushButton, QTableWidget, QTableWidgetItem, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWhatsThis,
)

from src.services.snapshot_diff import KINDS
from src.gui.utils.icon_loader import IconLoader
from src.gui.scan_worker import ScanWorker
from src.gui.components.combo_box import ComboBox
from config.style import StyleManager


def style_dialog(dialog, parent):
    dialog.setWindowIcon(IconLoader.application_icon())
    dark = getattr(parent, "is_dark_mode", False)
    dialog.is_dark_mode = dark
    background, surface, text, border, muted = (
        ("#1b2029", "#252c37", "#eef2f8", "#3d4857", "#b4c0cf") if dark else
        ("#f5f7fa", "#ffffff", "#1e293b", "#dce3ec", "#52647c"))
    dialog.setStyleSheet(f"""
        QDialog {{ background: {background}; }}
        QWidget {{ color: {text}; font: 13px 'Microsoft YaHei'; }}
        QLabel {{ background: transparent; }}
        QLabel#heading {{ font-size: 17px; font-weight: bold; }}
        QLabel#summary {{ background: {surface}; padding: 12px; border-radius: 8px; }}
        QTreeWidget, QTableWidget, QPushButton {{
            background: {surface}; border: 1px solid {border}; border-radius: 6px;
        }}
        QTableWidget, QTreeWidget {{ selection-background-color: #2468bd; selection-color: white; }}
        QHeaderView::section {{ background: {background}; color: {muted}; padding: 8px;
            border: none; border-bottom: 1px solid {border}; }}
        QTreeWidget::item, QTableWidget::item {{ padding: 6px; }}
        QPushButton {{ padding: 0 12px; }}
        QPushButton:hover {{ border-color: #347bd4; }}
        QPushButton#primary {{ color: white; background: #2468bd; border-color: #2468bd; }}
        QPushButton#primary:hover {{ background: #165099; }}
        QPushButton:disabled, QPushButton#primary:disabled {{
            background: {background}; color: {muted}; border-color: {border}; }}
    """ + StyleManager.controls(dark))
    for button in dialog.findChildren(QPushButton):
        button.setFixedHeight(32)
        button.setMinimumWidth(84)
    dialog.layout().setContentsMargins(20, 18, 20, 18)
    dialog.layout().setSpacing(12)


DEFAULT_HELP = "点击按钮继续当前操作；按「取消」或关闭可返回。"


class HelpDialog(QDialog):
    """标题栏“?”按钮触发时显示简短说明的对话框基类。"""

    def __init__(self, parent=None, help_text=""):
        super().__init__(parent)
        self._help_text = help_text
        self._help_pending = False

    def set_help_text(self, text):
        self._help_text = text

    def event(self, event):
        if event.type() == QEvent.EnterWhatsThisMode:
            QWhatsThis.leaveWhatsThisMode()
            if self._help_text and not self._help_pending:
                self._help_pending = True
                QTimer.singleShot(0, self._show_help)
            return True
        return super().event(event)

    def _show_help(self):
        try:
            if self._help_text:
                prompt(self, "帮助", self._help_text, ("知道了",), help_text="")
        finally:
            self._help_pending = False


def prompt(parent, title, text, actions, choices=None, help_text=None):
    if help_text is None:
        help_text = DEFAULT_HELP
    dialog = HelpDialog(parent, help_text)
    if not help_text:
        dialog.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
    dialog.setWindowTitle(title)
    dialog.setMinimumWidth(450)
    layout = QVBoxLayout(dialog)
    heading = QLabel(title)
    heading.setObjectName("heading")
    layout.addWidget(heading)
    message = QLabel(text)
    message.setTextFormat(Qt.PlainText)
    message.setWordWrap(True)
    message.setTextInteractionFlags(Qt.TextSelectableByMouse)
    layout.addWidget(message)
    if choices:
        combo = ComboBox()
        combo.addItems(choices)
        combo.setFixedHeight(34)
        layout.addWidget(combo)
    controls = QHBoxLayout()
    controls.addStretch()
    layout.addLayout(controls)
    for index, action in enumerate(actions):
        button = QPushButton(action)
        if index == 0:
            button.setObjectName("primary")
        button.clicked.connect(lambda checked, i=index: dialog.done(i + 1))
        controls.addWidget(button)
    style_dialog(dialog, parent)
    selected = dialog.exec_()
    result = (combo.currentIndex() if selected == 1 else -1) if choices else selected
    dialog.deleteLater()
    return result


def confirm(parent, title, text, help_text=None):
    return prompt(parent, title, text, ("确认", "取消"), help_text=help_text) == 1


def notify(parent, title, text, folder=None, help_text=None):
    actions = ("打开所在文件夹", "关闭") if folder else ("知道了",)
    if prompt(parent, title, text, actions, help_text=help_text) == 1 and folder:
        open_folder(folder)


def open_folder(folder):
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))


def rounded_menu(parent):
    """去掉菜单原生窗口的直角边框和阴影，使 QMenu 的圆角样式完整生效。"""
    menu = QMenu(parent)
    menu.setWindowFlags(menu.windowFlags() | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
    menu.setAttribute(Qt.WA_TranslucentBackground)
    return menu


def reveal_in_explorer(path):
    """在资源管理器中选中目标；目标不存在时退回到最近的已有父目录。"""
    try:
        target = Path(path)
        if not target.exists():
            target = target.parent
            while not target.exists() and target != target.parent:
                target = target.parent
        if os.name == "nt" and target.exists():
            subprocess.run(f'explorer /select,"{target}"', shell=True)
        else:
            open_folder(target if target.is_dir() else target.parent)
    except (OSError, subprocess.SubprocessError):
        pass


def choose(parent, records, title, help_text=None):
    if len(records) == 1:
        return records[0]
    if not records:
        return None
    labels = [record.label for record in records]
    index = prompt(parent, title, "选择基线", ("确定", "取消"), labels, help_text=help_text)
    return records[index] if index >= 0 else None


BASELINE_HELP = (
    "按住 Shift（或 Ctrl）选中 2 份基线，点击「对比两份基线」可按创建时间从旧到新对比。"
    "也可以查看基线、打开所在位置或删除；已被修改的基线不能用于对比。"
)


class BaselineDialog(HelpDialog):
    def __init__(self, parent, records, history, delete):
        super().__init__(parent, BASELINE_HELP)
        self.resize(1010, 450)
        self.setWindowTitle("基线管理")
        self.records = records
        self.history = history
        self.delete_record = delete
        self.selection = None
        self.pair = None
        self.view = False
        layout = QVBoxLayout(self)
        heading = QLabel("基线管理")
        heading.setObjectName("heading")
        layout.addWidget(heading)
        layout.addWidget(QLabel("按住 Shift（或 Ctrl）选中两份基线，按创建时间从旧到新对比。"))
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["基线名称", "创建时间", "目录位置", "占用空间"])
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.setShowGrid(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        layout.addWidget(self.table)
        actions = QHBoxLayout()
        layout.addLayout(actions)
        for text, callback in (
            ("查看基线", self.show_result), ("对比两份基线", self.compare_pair),
            ("打开所在位置", self.open_location), ("删除基线", self.delete),
            ("关闭", self.reject),
        ):
            button = QPushButton(text)
            button.clicked.connect(callback)
            actions.addWidget(button)
            if callback == self.compare_pair:
                self.pair_button = button
                button.setObjectName("primary")
            elif callback != self.reject:
                button.setObjectName("single")
        style_dialog(self, parent)
        self.populate()
        self.table.itemSelectionChanged.connect(self.update_actions)
        self.update_actions()

    def update_actions(self):
        rows = self.table.selectionModel().selectedRows()
        self.pair_button.setEnabled(len(rows) == 2 and
                                    all(not self.records[r.row()].modified for r in rows))
        for button in self.findChildren(QPushButton, "single"):
            button.setEnabled(len(rows) == 1)

    def compare_pair(self):
        if self.pair_button.isEnabled():
            records = [self.records[r.row()] for r in self.table.selectionModel().selectedRows()]
            self.pair = sorted(records, key=lambda record: record.path.name)
            self.accept()

    def populate(self):
        self.table.setRowCount(len(self.records))
        for row, record in enumerate(self.records):
            values = (record.label, record.created, str(record.path.parent), f"{record.size:,} B")
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.table.setItem(row, column, item)
        self.table.resizeColumnsToContents()
        self.table.selectRow(0)

    def selected(self):
        rows = self.table.selectionModel().selectedRows()
        return self.records[rows[0].row()] if len(rows) == 1 else None

    def open_location(self):
        if self.selected():
            open_folder(self.selected().path.parent)

    def show_result(self):
        record = self.selected()
        if not record:
            return
        if record.path in self.history and not record.modified:
            self.view = True
            self.selection = record
            self.accept()
        elif not record.modified and confirm(
                self, "查看基线", "暂无可重看的对比结果。是否现在扫描并对比？"):
            self.compare()
        elif record.modified:
            notify(self, "查看基线", "基线已被修改，请重新建立。")

    def compare(self):
        record = self.selected()
        if record and not record.modified:
            self.selection = record
            self.accept()
        elif record:
            notify(self, "对比快照", "基线已被修改，请重新建立。")

    def delete(self):
        record = self.selected()
        if not record or not confirm(self, "删除基线", f"确定删除这份基线？\n{record.path}"):
            return
        try:
            self.delete_record(record)
        except OSError as exc:
            notify(self, "删除失败", str(exc))
            return
        self.table.clearSelection()
        self.records.remove(record)
        self.populate()
        if len(self.records) < 2:
            self.reject()


RESULT_HELP = (
    "顶部为对比汇总；可按卷、变化类型和路径筛选。点击目录行展开明细，"
    "右键目录或项目可在资源管理器中显示；「保存对比数据」导出包含完整路径的 JSON。"
)
RESULT_PAIR_HELP = (
    RESULT_HELP + " 重新对比请在「基线管理」中按住 Shift 选中 2 份基线后点击「对比两份基线」。"
)


class ResultDialog(HelpDialog):
    PAGE = 100
    PATH_ROLE = Qt.UserRole + 1

    def __init__(self, parent, baseline, result):
        super().__init__(parent, RESULT_PAIR_HELP if result.newer else RESULT_HELP)
        self.changes = result.changes
        self.baseline = baseline
        self.result_data = result
        self.export_worker = None
        self.resize(1050, 680)
        self.setWindowTitle("基线对比" if result.newer else "快照对比")
        layout = QVBoxLayout(self)
        heading = QLabel(self.windowTitle())
        heading.setObjectName("heading")
        layout.addWidget(heading)
        counts = self.changes.counts
        totals = "    ".join(f"{kind} {counts[kind]:,}" for kind in KINDS)
        if not any(counts.values()):
            totals += "    无已确认的变化"
        title = "旧基线" if result.newer else "基线时间"
        summary = QLabel(f"{title} {baseline.created}\n{result.summary()}\n{totals}")
        if result.newer:
            summary.setToolTip(f"{baseline.label} → {result.newer.label}")
        summary.setObjectName("summary")
        summary.setTextFormat(Qt.PlainText)
        layout.addWidget(summary)
        filters = QHBoxLayout()
        self.volume = ComboBox()
        self.volume.addItems(["全部卷"] + [v["root"] for v in result.compared_volumes])
        self.kind = ComboBox()
        self.kind.addItems(["全部变化", *KINDS])
        self.search = QLineEdit()
        self.search.setPlaceholderText("筛选路径，按回车查询")
        for widget in (self.volume, self.kind, self.search):
            widget.setFixedHeight(32)
            filters.addWidget(widget)
        layout.addLayout(filters)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["目录 / 项目", *KINDS])
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.resizeSection(0, 540)
        for column in range(1, len(KINDS) + 1):
            header.resizeSection(column, 92)
        self.tree.setHorizontalScrollMode(QTreeWidget.ScrollPerPixel)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.show_context_menu)
        layout.addWidget(self.tree)
        controls = QHBoxLayout()
        self.save_button = QPushButton("保存对比数据")
        self.save_button.setObjectName("primary")
        self.save_button.setToolTip("将全部对比记录保存到下载目录，包含完整路径")
        self.save_button.clicked.connect(self.export)
        controls.addWidget(self.save_button)
        controls.addStretch()
        self.previous = QPushButton("上一页")
        self.next = QPushButton("下一页")
        self.page_number = QLabel()
        for widget in (self.previous, self.page_number, self.next):
            controls.addWidget(widget)
        layout.addLayout(controls)
        self.previous.clicked.connect(lambda: self.refresh(self.offset - self.PAGE))
        self.next.clicked.connect(lambda: self.refresh(self.offset + self.PAGE))
        self.volume.currentIndexChanged.connect(lambda: self.refresh())
        self.kind.currentIndexChanged.connect(lambda: self.refresh())
        self.search.returnPressed.connect(self.refresh)
        self.tree.itemExpanded.connect(self.expand)
        self.tree.itemClicked.connect(self.more)
        style_dialog(self, parent)
        self.refresh()

    def export(self):
        folder = QStandardPaths.writableLocation(QStandardPaths.DownloadLocation)
        if not folder:
            notify(self, "保存失败", "无法定位下载目录。")
            return
        self.save_button.setEnabled(False)
        self.save_button.setText("正在保存…")
        self.export_worker = ScanWorker(
            lambda token, *_: self.changes.export_json(folder, self.baseline, self.result_data, token), self)
        self.export_worker.analysis_finished.connect(self.export_finished)
        self.export_worker.error_occurred.connect(self.export_failed)
        self.export_worker.finished.connect(self.export_worker.deleteLater)
        self.export_worker.start()

    def export_finished(self, path):
        if self.export_worker is None:
            return
        self.export_worker.wait()
        self.save_button.setEnabled(True)
        self.save_button.setText("保存对比数据")
        self.export_worker = None
        if path:
            notify(self, "对比数据已保存", str(path), path.parent)

    def export_failed(self, message):
        if self.export_worker is None:
            return
        self.export_finished(None)
        notify(self, "保存失败", message)

    def done(self, code):
        if self.export_worker:
            worker = self.export_worker
            self.export_worker = None
            worker.cancel()
            worker.wait()
        super().done(code)

    def rows(self, parent, offset):
        return self.changes.page(
            self.volume.currentText() if self.volume.currentIndex() else "",
            self.kind.currentText() if self.kind.currentIndex() else "",
            self.query, parent, offset, self.PAGE)

    def refresh(self, offset=0):
        self.offset = offset
        self.query = self.search.text()
        self.tree.clear()
        rows = self.rows("", offset)
        for row in rows[:self.PAGE]:
            item = QTreeWidgetItem(self.tree, [str(value) for value in row])
            item.setData(0, self.PATH_ROLE, str(row[0]))
            item.setToolTip(0, row[0])
            item.setChildIndicatorPolicy(QTreeWidgetItem.ShowIndicator)
        self.previous.setEnabled(offset > 0)
        self.next.setEnabled(len(rows) > self.PAGE)
        self.page_number.setText(f"第 {offset // self.PAGE + 1} 页")

    def show_context_menu(self, position):
        item = self.tree.itemAt(position)
        if item is None:
            return
        path = item.data(0, self.PATH_ROLE)
        if not path:
            return
        self.tree.setCurrentItem(item)
        menu = rounded_menu(self)
        action = menu.addAction("在资源管理器中显示")
        action.triggered.connect(lambda checked=False, p=path: reveal_in_explorer(p))
        menu.exec_(self.tree.viewport().mapToGlobal(position))

    def expand(self, item):
        if not item.parent():
            self.details(item, 0)

    def more(self, item, column):
        if item.parent() and item.data(0, Qt.UserRole) is not None:
            self.details(item.parent(), item.data(0, Qt.UserRole))

    def details(self, item, offset):
        item.takeChildren()
        parent_path = item.data(0, self.PATH_ROLE) or item.text(0)
        rows = self.rows(parent_path, offset)
        if offset:
            previous = QTreeWidgetItem(item, ["点击查看上一页明细"])
            previous.setData(0, Qt.UserRole, offset - self.PAGE)
        for name, kind, fields, before, after in rows[:self.PAGE]:
            detail = f"{name or '目录'}  ·  {kind}  {fields}\n{before} → {after}"
            child = QTreeWidgetItem(item, [detail])
            child.setData(0, self.PATH_ROLE,
                           os.path.join(parent_path, name) if name else parent_path)
            child.setToolTip(0, detail)
        if len(rows) > self.PAGE:
            more = QTreeWidgetItem(item, ["点击查看下一页明细"])
            more.setData(0, Qt.UserRole, offset + self.PAGE)
