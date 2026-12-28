class StyleManager:
    """样式管理器 - 统一背景色"""

    @staticmethod
    def controls(dark):
        """主窗口和弹窗共用的下拉列表、菜单及提示样式。"""
        surface, text, border, hover, muted = (
            ("#252c37", "#eef2f8", "#3d4857", "#303d50", "#b4c0cf") if dark else
            ("#ffffff", "#1e293b", "#dce3ec", "#edf4fc", "#52647c"))
        return f"""
            QComboBox, QLineEdit {{
                background: {surface}; color: {text}; border: 1px solid {border};
                border-radius: 6px; padding: 0 12px;
                selection-background-color: #2468bd; selection-color: white;
            }}
            QComboBox {{ padding-right: 32px; min-height: 28px; }}
            QComboBox:hover, QComboBox:focus, QComboBox:on, QLineEdit:focus {{
                border-color: #347bd4;
            }}
            QComboBox:disabled {{ color: {muted}; background: {hover}; }}
            QComboBox::drop-down {{ width: 30px; border: none; background: transparent; }}
            QComboBox::down-arrow {{ image: none; width: 0; height: 0; }}
            QComboBox QAbstractItemView, QMenu {{
                background: {surface}; color: {text}; border: 1px solid {border};
                border-radius: 6px; padding: 4px; outline: none;
                selection-background-color: #2468bd; selection-color: white;
            }}
            QComboBox QAbstractItemView::item, QMenu::item {{
                padding: 6px 10px; min-height: 20px; border-radius: 4px;
            }}
            QComboBox QAbstractItemView::item:hover, QMenu::item:selected {{
                background: {hover}; color: {text};
            }}
            QComboBox QAbstractItemView::item:selected {{
                background: #2468bd; color: white;
            }}
            QMenu::item:disabled {{ color: {muted}; }}
            QToolTip {{
                background: {surface}; color: {text}; border: 1px solid {border};
                padding: 5px 8px; font-size: 12px;
            }}
            QStatusBar {{ color: {muted}; border-top: 1px solid {border}; }}
            QStatusBar::item {{ border: none; }}
            QTableCornerButton::section, QAbstractScrollArea::corner {{
                background: {surface}; border: none;
            }}
            QScrollBar:vertical {{ width: 10px; }}
            QScrollBar:horizontal {{ height: 10px; }}
            QScrollBar {{ background: {surface}; margin: 0; border: none; }}
            QScrollBar::handle {{ background: {border}; border-radius: 5px;
                min-width: 24px; min-height: 24px; }}
            QScrollBar::handle:hover {{ background: {muted}; }}
            QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; border: none; }}
            QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
        """

    @staticmethod
    def get_main_style():
        """获取主样式表 - 统一背景色"""
        return """
            QMainWindow {
                background-color: white;
            }
            QWidget {
                font-family: "Microsoft YaHei", "Segoe UI", Arial, sans-serif;
                background-color: white;
            }
            /* 导航按钮样式已在 navigation_bar.py 中单独设置 */
            QListWidget {
                background-color: white;
                border: 1px solid #dee2e6;
                border-radius: 4px;
                font-size: 12px;
                outline: none;
            }
            QListWidget::item {
                padding: 8px 12px;
                border-bottom: 1px solid #e9ecef;
            }
            QListWidget::item:hover {
                background-color: #f8f9fa;
            }
            QListWidget::item:selected {
                background-color: #007bff;
                color: white;
                border-radius: 2px;
            }
            /* 进度条样式已在主题方法中单独设置 */
            QLabel {
                color: #212529;
                background-color: transparent;
            }
            QSplitter::handle {
                background-color: #dee2e6;
                width: 1px;
            }
            QSplitter::handle:hover {
                background-color: #adb5bd;
            }
        """
