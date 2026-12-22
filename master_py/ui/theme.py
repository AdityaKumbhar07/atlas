"""Cohesive Windows 11 Fluent Dark / Light stylesheets for standard Qt 6 widgets."""

from __future__ import annotations

from PySide6.QtWidgets import QApplication, QWidget
from qfluentwidgets import Theme, isDarkTheme, setTheme

DARK_QSS = """
#contentHost {
    background-color: #202020;
    color: #EAEAEA;
    font-family: "Segoe UI Variable", "Segoe UI", sans-serif;
    font-size: 13px;
}
#contentHost QScrollArea, #contentHost QScrollArea > QWidget > QWidget {
    background: #202020;
    border: none;
}
#contentHost QTreeView, #contentHost QTableView, #contentHost QTableWidget, #contentHost QListWidget {
    background-color: #232323;
    alternate-background-color: #282828;
    color: #EAEAEA;
    border: 1px solid #383838;
    border-radius: 6px;
    gridline-color: #323232;
    selection-background-color: #2D6CDF;
    selection-color: #FFFFFF;
}
#contentHost QTreeView::item, #contentHost QListWidget::item {
    padding: 4px 6px;
    border-radius: 4px;
}
#contentHost QTreeView::item:hover, #contentHost QListWidget::item:hover {
    background-color: #2F2F2F;
}
#contentHost QTreeView::item:selected, #contentHost QListWidget::item:selected,
#contentHost QTreeView::item:selected:!active, #contentHost QListWidget::item:selected:!active,
#contentHost QTableView::item:selected, #contentHost QTableWidget::item:selected {
    background-color: #2D6CDF;
    color: #FFFFFF;
}
#contentHost QTreeView, #contentHost QTableView, #contentHost QTableWidget, #contentHost QListWidget {
    outline: 0;
}
#contentHost QHeaderView::section {
    background-color: #2B2B2B;
    color: #D8D8D8;
    border: none;
    border-right: 1px solid #3A3A3A;
    border-bottom: 1px solid #3A3A3A;
    padding: 5px 8px;
    font-weight: 600;
}
#contentHost QLineEdit, #contentHost QComboBox {
    background-color: #2B2B2B;
    color: #F0F0F0;
    border: 1px solid #444444;
    border-radius: 6px;
    padding: 4px 8px;
}
#contentHost QLineEdit:focus, #contentHost QComboBox:focus {
    border-color: #4C8BF5;
}
#contentHost QPushButton {
    background-color: #323232;
    color: #EAEAEA;
    border: 1px solid #454545;
    border-radius: 6px;
    padding: 4px 10px;
}
#contentHost QPushButton:hover {
    background-color: #3E3E3E;
}
#contentHost QPushButton:checked {
    background-color: #2D6CDF;
    border-color: #4C8BF5;
    color: #FFFFFF;
    font-weight: 600;
}
#contentHost QPushButton:disabled {
    background-color: #262626;
    color: #777777;
    border-color: #333333;
}
#contentHost QSplitter::handle {
    background-color: #2F2F2F;
    width: 3px;
    height: 3px;
}
#contentHost QComboBox QAbstractItemView {
    background-color: #2B2B2B;
    color: #EAEAEA;
    selection-background-color: #2D6CDF;
}
#contentHost QCheckBox {
    color: #EAEAEA;
    spacing: 7px;
    padding: 2px 0px;
}
#contentHost QCheckBox::indicator {
    width: 15px;
    height: 15px;
    border-radius: 4px;
    border: 1.5px solid #6E6E6E;
    background-color: #2A2A2A;
}
#contentHost QCheckBox::indicator:hover {
    border-color: #4C8BF5;
}
#contentHost QCheckBox::indicator:checked {
    background-color: #2D6CDF;
    border-color: #4C8BF5;
}
#contentHost QCheckBox::indicator:disabled {
    border-color: #3E3E3E;
    background-color: #222222;
}
#contentHost QCheckBox:disabled {
    color: #666666;
}
#contentHost QToolButton {
    color: #EAEAEA;
    background: transparent;
}
#contentHost QScrollArea#activePillsScroll,
#contentHost QWidget#activePillsHost {
    background: transparent;
    border: none;
}
#contentHost QScrollBar:vertical {
    background: transparent;
    width: 8px;
    margin: 2px;
}
#contentHost QScrollBar::handle:vertical {
    background: #4A4A4A;
    border-radius: 4px;
    min-height: 24px;
}
#contentHost QScrollBar::handle:vertical:hover {
    background: #666666;
}
#contentHost QScrollBar::add-line:vertical,
#contentHost QScrollBar::sub-line:vertical {
    height: 0px;
}
#contentHost QScrollBar:horizontal {
    background: transparent;
    height: 8px;
    margin: 2px;
}
#contentHost QScrollBar::handle:horizontal {
    background: #4A4A4A;
    border-radius: 4px;
    min-width: 24px;
}
#contentHost QScrollBar::add-line:horizontal,
#contentHost QScrollBar::sub-line:horizontal {
    width: 0px;
}
"""

LIGHT_QSS = """
#contentHost {
    background-color: #F6F6F6;
    color: #1A1A1A;
    font-family: "Segoe UI Variable", "Segoe UI", sans-serif;
    font-size: 13px;
}
#contentHost QScrollArea, #contentHost QScrollArea > QWidget > QWidget {
    background: #F6F6F6;
    border: none;
}
#contentHost QTreeView, #contentHost QTableView, #contentHost QTableWidget, #contentHost QListWidget {
    background-color: #FFFFFF;
    alternate-background-color: #F7F9FC;
    color: #1A1A1A;
    border: 1px solid #DCDCDC;
    border-radius: 6px;
    gridline-color: #E8E8E8;
    selection-background-color: #2D6CDF;
    selection-color: #FFFFFF;
}
#contentHost QTreeView::item, #contentHost QListWidget::item {
    padding: 4px 6px;
    border-radius: 4px;
}
#contentHost QTreeView::item:hover, #contentHost QListWidget::item:hover {
    background-color: #ECECEC;
}
#contentHost QTreeView::item:selected, #contentHost QListWidget::item:selected,
#contentHost QTreeView::item:selected:!active, #contentHost QListWidget::item:selected:!active,
#contentHost QTableView::item:selected, #contentHost QTableWidget::item:selected {
    background-color: #2D6CDF;
    color: #FFFFFF;
}
#contentHost QTreeView, #contentHost QTableView, #contentHost QTableWidget, #contentHost QListWidget {
    outline: 0;
}
#contentHost QHeaderView::section {
    background-color: #F0F0F0;
    color: #222222;
    border: none;
    border-right: 1px solid #DDDDDD;
    border-bottom: 1px solid #DDDDDD;
    padding: 5px 8px;
    font-weight: 600;
}
#contentHost QLineEdit, #contentHost QComboBox {
    background-color: #FFFFFF;
    color: #1A1A1A;
    border: 1px solid #CCCCCC;
    border-radius: 6px;
    padding: 4px 8px;
}
#contentHost QPushButton {
    background-color: #FFFFFF;
    color: #1A1A1A;
    border: 1px solid #CCCCCC;
    border-radius: 6px;
    padding: 4px 10px;
}
#contentHost QPushButton:hover {
    background-color: #EFEFEF;
}
#contentHost QPushButton:checked {
    background-color: #2D6CDF;
    border-color: #2D6CDF;
    color: #FFFFFF;
    font-weight: 600;
}
#contentHost QSplitter::handle {
    background-color: #E0E0E0;
    width: 3px;
    height: 3px;
}
#contentHost QCheckBox {
    color: #1A1A1A;
    spacing: 7px;
    padding: 2px 0px;
}
#contentHost QCheckBox::indicator {
    width: 15px;
    height: 15px;
    border-radius: 4px;
    border: 1.5px solid #888888;
    background-color: #FFFFFF;
}
#contentHost QCheckBox::indicator:hover {
    border-color: #2D6CDF;
}
#contentHost QCheckBox::indicator:checked {
    background-color: #2D6CDF;
    border-color: #2D6CDF;
}
#contentHost QCheckBox::indicator:disabled {
    border-color: #D0D0D0;
    background-color: #F0F0F0;
}
#contentHost QCheckBox:disabled {
    color: #9A9A9A;
}
#contentHost QToolButton {
    color: #1A1A1A;
    background: transparent;
}
#contentHost QScrollArea#activePillsScroll,
#contentHost QWidget#activePillsHost {
    background: transparent;
    border: none;
}
#contentHost QScrollBar:vertical {
    background: transparent;
    width: 8px;
    margin: 2px;
}
#contentHost QScrollBar::handle:vertical {
    background: #C4C4C4;
    border-radius: 4px;
    min-height: 24px;
}
#contentHost QScrollBar::add-line:vertical,
#contentHost QScrollBar::sub-line:vertical {
    height: 0px;
}
"""


DIALOG_DARK_QSS = """
QDialog {
    background-color: #202020;
    color: #EAEAEA;
    font-family: "Segoe UI Variable", "Segoe UI", sans-serif;
    font-size: 13px;
}
QDialog QLabel {
    color: #EAEAEA;
    background: transparent;
}
QDialog QLineEdit, QDialog QComboBox {
    background-color: #2B2B2B;
    color: #F0F0F0;
    border: 1px solid #444444;
    border-radius: 6px;
    padding: 4px 8px;
}
QDialog QPushButton {
    background-color: #323232;
    color: #EAEAEA;
    border: 1px solid #454545;
    border-radius: 6px;
    padding: 5px 12px;
}
QDialog QPushButton:hover {
    background-color: #3E3E3E;
}
QDialog QComboBox QAbstractItemView {
    background-color: #2B2B2B;
    color: #EAEAEA;
    selection-background-color: #2D6CDF;
}
"""

DIALOG_LIGHT_QSS = """
QDialog {
    background-color: #F6F6F6;
    color: #1A1A1A;
    font-family: "Segoe UI Variable", "Segoe UI", sans-serif;
    font-size: 13px;
}
QDialog QLabel {
    color: #1A1A1A;
    background: transparent;
}
QDialog QLineEdit, QDialog QComboBox {
    background-color: #FFFFFF;
    color: #1A1A1A;
    border: 1px solid #CCCCCC;
    border-radius: 6px;
    padding: 4px 8px;
}
QDialog QPushButton {
    background-color: #FFFFFF;
    color: #1A1A1A;
    border: 1px solid #CCCCCC;
    border-radius: 6px;
    padding: 5px 12px;
}
"""


def apply_atlas_theme(window: QWidget, *, dark: bool | None = None) -> None:
    """Apply matching Fluent + scoped Qt stylesheet without overriding FluentWindow chrome."""
    use_dark = isDarkTheme() if dark is None else dark
    setTheme(Theme.DARK if use_dark else Theme.LIGHT)
    host = getattr(window, "_content_host", None)
    if host is not None:
        host.setStyleSheet(DARK_QSS if use_dark else LIGHT_QSS)
    else:
        window.setStyleSheet(DARK_QSS if use_dark else LIGHT_QSS)


def apply_dialog_theme(dialog: QWidget) -> None:
    """Apply matching dark or light stylesheet directly to a popup QDialog."""
    dialog.setStyleSheet(DIALOG_DARK_QSS if isDarkTheme() else DIALOG_LIGHT_QSS)
