"""紧凑的桌面控件与通用导出。"""
import csv
import json
from pathlib import Path
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QColor
from PySide6.QtWidgets import (QApplication, QWidget, QHBoxLayout, QVBoxLayout, QPushButton, QLineEdit,
    QComboBox, QTableWidget, QTableWidgetItem, QAbstractItemView, QLabel, QFileDialog, QMessageBox)

STYLE = """
* {color:#d7dae0; background:#181a1f; font: 10pt 'Microsoft YaHei UI'; selection-background-color:#244e82;}
QMainWindow, QMenuBar, QTabWidget::pane, QMenu, QToolTip, QGroupBox {background:#21242b;}
QMenuBar {padding:3px; border-bottom:1px solid #343842;}
QMenuBar::item, QMenu::item {padding:5px 12px; background:transparent;}
QMenuBar::item:selected,QMenu::item:selected {background:#244e82;}
QLabel, QCheckBox, QRadioButton {background:transparent;}
QLabel#brand {color:#e3efff; font: bold 16pt 'Segoe UI'; padding:5px 2px;}
QLabel#muted {color:#94a5bb;}
QLabel#status {background:#202a35; color:#94caff; padding:10px; border-radius:5px;}
QPushButton,QComboBox,QLineEdit,QSpinBox,QToolButton {background:#272c35; border:1px solid #393f4b; border-radius:4px; padding:5px 8px; min-height:18px;}
QPushButton:hover,QComboBox:hover,QToolButton:hover {background:#303a4b;border-color:#5a7ba6;}
QPushButton:checked {background:#193c68;color:#cce4ff;border-color:#38699e;}
QPushButton#primary {background:#246acc; border-color:#3579db; color:white; font-weight:600;}
QPushButton#primary:hover {background:#337ce0;}
QPushButton#nav {text-align:left; padding:9px 14px;}
QPushButton#fold {text-align:left; color:#a2b5cf; background:#20242b; border:none;}
QPushButton#bit {padding:2px;min-width:13px;font:10pt Consolas;}
QPushButton:disabled {color:#69788c;}
QLineEdit {background:#15181e; selection-color:white;}
QLineEdit:focus, QComboBox:focus, QPushButton:focus {border-color:#4599ff;}
QTableWidget,QTreeWidget,QPlainTextEdit {background:#181a1f; alternate-background-color:#1d2027; gridline-color:#2a303b; border:1px solid #343842; font:10pt Consolas,'Microsoft YaHei UI';}
QHeaderView::section {background:#252b34;border:0px;border-right:1px solid #383f4a; color:#acbdd3; padding:6px;}
QTabWidget::pane {border:1px solid #343842;top:-1px;}
QTabBar::tab {background:#21242b;padding:8px 12px;border-bottom:2px solid transparent;color:#a3b0c2;}
QTabBar::tab:selected {background:#242e3c;color:#e4f1ff;border-bottom-color:#4697ff;}
QSplitter::handle {background:#343842;}
QSplitter::handle:hover {background:#3984db;}
QScrollBar:vertical {width:13px;} QScrollBar:horizontal {height:13px;}
QScrollBar::handle {background:#475366; min-width:20px; min-height:20px;border-radius:4px;}
QScrollBar::add-line, QScrollBar::sub-line {width:0;height:0;}
QToolTip {padding:4px; border:1px solid #415371;}
"""


def box(*children, vertical=False, margin=0):
    result=QWidget()
    layout=(QVBoxLayout if vertical else QHBoxLayout)(result)
    layout.setContentsMargins(margin,margin,margin,margin)
    layout.setSpacing(6)
    for child in children:
        if child is None:
            layout.addStretch()
        elif isinstance(child,tuple):
            layout.addWidget(*child)
        else:
            layout.addWidget(QLabel(child) if isinstance(child,str) else child)
    return result


def button(text, callback=None, role='', tip=''):
    b=QPushButton(text)
    b.setObjectName(role)
    b.setToolTip(tip or text)
    b.setAutoDefault(False)
    if callback:
        b.clicked.connect(lambda:callback())
    return b


def edit(text='', hint='', width=0):
    e=QLineEdit(str(text))
    e.setPlaceholderText(hint)
    e.setToolTip(hint)
    if width:
        e.setFixedWidth(width)
    return e


def combo(items=(), width=0):
    c=QComboBox()
    c.addItems([str(x) for x in items])
    c.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    c.setMinimumContentsLength(4)
    if width:
        c.setFixedWidth(width)
    return c


def label(text='', role='muted'):
    l=QLabel(text)
    l.setObjectName(role)
    l.setTextFormat(Qt.PlainText)
    l.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return l


class Table(QTableWidget):
    def __init__(self, headings, widths=(), editable=False):
        super().__init__(0,len(headings))
        self.setHorizontalHeaderLabels(headings)
        self.setAlternatingRowColors(True)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(27)
        self.horizontalHeader().setStretchLastSection(True)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        if not editable:
            self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        for i,w in enumerate(widths):
            self.setColumnWidth(i,w)
        self.setMinimumSize(120,65)

    def put(self, i, values, color=None):
        if i >= self.rowCount():
            self.setRowCount(i+1)
        for j,v in enumerate(values):
            val=str(v) if v is not None else '—'
            item=self.item(i,j)
            if not item:
                item=QTableWidgetItem()
                self.setItem(i,j,item)
            item.setText(val)
            item.setToolTip(val)
            item.setForeground(QColor(color or '#d7dae0'))

    def selected(self):
        return sorted({x.row() for x in self.selectedIndexes()})

    def keyPressEvent(self,event):
        if event.matches(QKeySequence.Copy):
            QApplication.clipboard().setText('\n'.join('\t'.join(self.item(i,j).text() if self.item(i,j) else ''
                for j in range(self.columnCount())) for i in self.selected()))
        else:
            super().keyPressEvent(event)


def export_rows(parent, rows, binary=None):
    if not rows:
        raise ValueError('没有可导出的内容')
    suffix='bin' if binary is not None else 'csv'
    name,_=QFileDialog.getSaveFileName(parent,'导出',f'EmbedScope.{suffix}',f'{suffix} (*.{suffix})')
    if not name:
        return
    if binary is not None:
        Path(name).write_bytes(binary)
        return
    with open(name,'w',newline='',encoding='utf-8-sig') as f:
        writer=csv.DictWriter(f,fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        writer.writeheader()
        for r in rows:
            writer.writerow({k:json.dumps(v,ensure_ascii=False) if isinstance(v,(list,dict)) else
                "'"+v if isinstance(v,str) and v.startswith(('=','+','-','@')) else v for k,v in r.items()})
