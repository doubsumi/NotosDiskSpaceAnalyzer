"""下拉框使用统一的弹出列表和随主题变化的箭头。"""
from PyQt5.QtCore import QPointF, Qt
from PyQt5.QtGui import QPainter, QPalette, QPen
from PyQt5.QtWidgets import QComboBox, QListView, QStyledItemDelegate


class ComboBox(QComboBox):
    def __init__(self, parent=None):
        super().__init__(parent)
        view = QListView(self)
        view.setItemDelegate(QStyledItemDelegate(view))
        view.setMouseTracking(True)
        view.setUniformItemSizes(True)
        self.setView(view)
        self.setMaxVisibleItems(10)
        self.setCursor(Qt.PointingHandCursor)

    def showPopup(self):
        # Qt 的弹出列表位于独立窗口，不能依赖父窗口的调色板继承。
        super().showPopup()
        view = self.view()
        surface = self.palette().color(QPalette.Button).name()
        text = self.palette().color(QPalette.ButtonText).name()
        view.setStyleSheet(f"QListView {{ background: {surface}; color: {text}; }}")

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        pen = QPen(self.palette().color(QPalette.ButtonText), 1.6)
        pen.setCapStyle(Qt.RoundCap)
        painter.setPen(pen)
        x, y = self.width() - 16, self.height() / 2
        center = QPointF(x, y + 2)
        painter.drawLine(QPointF(x - 4, y - 2), center)
        painter.drawLine(center, QPointF(x + 4, y - 2))
