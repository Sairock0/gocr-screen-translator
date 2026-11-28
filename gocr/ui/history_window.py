"""Translation history window: the last translations, searchable, with copy buttons."""
from __future__ import annotations

import time

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPushButton,
                               QVBoxLayout, QWidget)

from gocr import APP_TITLE
from gocr.i18n import tr
from gocr.ui import theme as th
from gocr.ui.widgets import IconButton


class _TitleBar(QWidget):
    def __init__(self, window):
        super().__init__(window)
        self.setObjectName("TitleBar")
        self._win = window

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and self._win.windowHandle() is not None:
            self._win.windowHandle().startSystemMove()


class HistoryWindow(QWidget):
    def __init__(self, history, theme: str = "dark"):
        super().__init__(None, Qt.FramelessWindowHint | Qt.Window)
        self.history = history
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowTitle(f"{APP_TITLE} — {tr('hist.title')}")
        self.resize(560, 620)
        self.setMinimumSize(420, 320)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        root = QFrame()
        root.setObjectName("Root")
        outer.addWidget(root)
        lay = QVBoxLayout(root)
        lay.setContentsMargins(14, 0, 14, 14)
        lay.setSpacing(10)

        bar = _TitleBar(self)
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(4, 12, 0, 4)
        title = QLabel(tr("hist.title"))
        title.setObjectName("AppName")
        bl.addWidget(title)
        bl.addStretch(1)
        close = IconButton("close", "CloseBtn")
        close.setToolTip(tr("win.close"))
        close.clicked.connect(self.hide)
        bl.addWidget(close)
        lay.addWidget(bar)

        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("hist.search"))
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.refresh)
        lay.addWidget(self.search)

        self.list = QListWidget()
        self.list.setWordWrap(True)
        self.list.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.list.itemDoubleClicked.connect(lambda _i: self.copy("dst"))
        lay.addWidget(self.list, 1)

        self.empty = QLabel(tr("hist.empty"))
        self.empty.setObjectName("Muted")
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        lay.addWidget(self.empty)

        btns = QHBoxLayout()
        b1 = QPushButton(tr("hist.copy_translation"))
        b1.setObjectName("Primary")
        b1.clicked.connect(lambda: self.copy("dst"))
        b2 = QPushButton(tr("hist.copy_original"))
        b2.clicked.connect(lambda: self.copy("src"))
        self.note = QLabel()
        self.note.setObjectName("Muted")
        b3 = QPushButton(tr("hist.clear"))
        b3.clicked.connect(self._clear)
        btns.addWidget(b1)
        btns.addWidget(b2)
        btns.addWidget(self.note, 1)
        btns.addWidget(b3)
        lay.addLayout(btns)

        history.changed.connect(self._changed)
        self.apply_theme(theme)
        self.refresh()

    def apply_theme(self, name: str):
        self.setStyleSheet(th.stylesheet(name))

    def _changed(self):
        if self.isVisible():
            self.refresh()

    def refresh(self):
        query = self.search.text().strip().lower()
        self.list.clear()
        shown = 0
        for entry in reversed(self.history.entries):
            if query and query not in entry["src"].lower() and query not in entry["dst"].lower():
                continue
            when = time.strftime("%H:%M", time.localtime(entry.get("t", 0)))
            item = QListWidgetItem(f"{entry['dst']}\n{when} · {entry['src']}")
            item.setData(Qt.UserRole, entry)
            item.setToolTip(entry["src"])
            self.list.addItem(item)
            shown += 1
        self.empty.setVisible(shown == 0)
        self.list.setVisible(shown > 0)
        if shown:
            self.list.setCurrentRow(0)

    def copy(self, key: str):
        item = self.list.currentItem()
        if item is None:
            return
        QGuiApplication.clipboard().setText(item.data(Qt.UserRole)[key])
        self.note.setText(tr("hist.copied"))

    def _clear(self):
        if self.note.text() == tr("hist.clear_confirm"):
            self.history.clear()
            self.note.setText("")
            self.refresh()
        else:
            self.note.setText(tr("hist.clear_confirm"))   # second click clears

    def show_and_raise(self):
        self.refresh()
        self.note.setText("")
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.hide()
            return
        super().keyPressEvent(e)
