"""History and 'My words' window.

History: the last translations, searchable. Selecting a word (or several) of the original
text and pressing Save adds it to 'My words' with its own translation and the sentence.
My words: the saved list, with editable translations, read aloud, send to the glossary and
export for Anki or Excel.
"""
from __future__ import annotations

import time

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QAbstractItemView, QFileDialog, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QPlainTextEdit, QPushButton, QTableWidget,
                               QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget)

from gocr import APP_TITLE, speech
from gocr.i18n import tr
from gocr.ui import theme as th
from gocr.ui.widgets import IconButton


def _lang_of(text: str) -> str:
    try:
        from gocr.offline_mt import detect_language
        return detect_language(text)
    except Exception:  # noqa: BLE001 - only used to pick a voice
        return "en"


class _TitleBar(QWidget):
    def __init__(self, window):
        super().__init__(window)
        self.setObjectName("TitleBar")
        self._win = window

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and self._win.windowHandle() is not None:
            self._win.windowHandle().startSystemMove()


class HistoryWindow(QWidget):
    save_word = Signal(str, str, str)     # word, sentence, sentence translation
    to_glossary = Signal(str, str)        # word, translation

    def __init__(self, history, vocab, theme: str = "dark"):
        super().__init__(None, Qt.FramelessWindowHint | Qt.Window)
        self.history = history
        self.vocab = vocab
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowTitle(f"{APP_TITLE} — {tr('hist.title')}")
        self.resize(600, 680)
        self.setMinimumSize(460, 420)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        root = QFrame()
        root.setObjectName("Root")
        outer.addWidget(root)
        lay = QVBoxLayout(root)
        lay.setContentsMargins(14, 0, 14, 14)
        lay.setSpacing(8)

        bar = _TitleBar(self)
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(4, 12, 0, 0)
        title = QLabel(tr("hist.window"))
        title.setObjectName("AppName")
        bl.addWidget(title)
        bl.addStretch(1)
        close = IconButton("close", "CloseBtn")
        close.setToolTip(tr("win.close"))
        close.clicked.connect(self.hide)
        bl.addWidget(close)
        lay.addWidget(bar)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(False)
        self.tabs.addTab(self._history_tab(), tr("hist.tab_history"))
        self.tabs.addTab(self._words_tab(), tr("words.tab"))
        lay.addWidget(self.tabs, 1)

        self.note = QLabel()
        self.note.setObjectName("Muted")
        self.note.setWordWrap(True)
        lay.addWidget(self.note)

        history.changed.connect(self._history_changed)
        vocab.changed.connect(self._words_changed)
        self.apply_theme(theme)
        self.refresh()
        self.refresh_words()

    # ------------------------------------------------------------------ history tab
    def _history_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 10, 0, 0)
        lay.setSpacing(8)
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("hist.search"))
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.refresh)
        top = QHBoxLayout()
        top.addWidget(self.search, 1)
        clear = QPushButton(tr("hist.clear"))
        clear.setToolTip(tr("hist.clear_hint"))
        clear.clicked.connect(self._clear)
        top.addWidget(clear)
        lay.addLayout(top)

        self.list = QListWidget()
        self.list.setWordWrap(True)
        self.list.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.list.currentItemChanged.connect(lambda *_: self._show_entry())
        lay.addWidget(self.list, 1)
        self.empty = QLabel(tr("hist.empty"))
        self.empty.setObjectName("Muted")
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        lay.addWidget(self.empty, 1)

        hint = QLabel(tr("hist.select_hint"))
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        lay.addWidget(hint)
        self.original = QPlainTextEdit()
        self.original.setReadOnly(True)
        self.original.setFixedHeight(76)
        self.original.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.original.selectionChanged.connect(self._selection_changed)
        lay.addWidget(self.original)
        self.translation = QLabel()
        self.translation.setWordWrap(True)
        self.translation.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(self.translation)

        row = QHBoxLayout()
        self.save_btn = QPushButton(tr("hist.save_word"))
        self.save_btn.setObjectName("Primary")
        self.save_btn.setEnabled(False)
        self.save_btn.clicked.connect(self._save_selection)
        listen = QPushButton(tr("speech.listen"))
        listen.setToolTip(tr("speech.listen_hint"))
        listen.clicked.connect(self._listen_original)
        copy_t = QPushButton(tr("hist.copy_translation"))
        copy_t.clicked.connect(lambda: self._copy_entry("dst"))
        copy_o = QPushButton(tr("hist.copy_original"))
        copy_o.clicked.connect(lambda: self._copy_entry("src"))
        row.addWidget(self.save_btn)
        row.addWidget(listen)
        row.addStretch(1)
        row.addWidget(copy_t)
        row.addWidget(copy_o)
        lay.addLayout(row)
        return w

    def _history_changed(self):
        if self.isVisible():
            self.refresh()

    def refresh(self):
        query = self.search.text().strip().lower()
        current = self._entry()
        self.list.blockSignals(True)
        self.list.clear()
        shown, select = 0, 0
        for entry in reversed(self.history.entries):
            if query and query not in entry["src"].lower() and query not in entry["dst"].lower():
                continue
            when = time.strftime("%H:%M", time.localtime(entry.get("t", 0)))
            item = QListWidgetItem(f"{entry['dst']}\n{when} · {entry['src']}")
            item.setData(Qt.UserRole, entry)
            self.list.addItem(item)
            if current is not None and entry is current:
                select = shown
            shown += 1
        self.list.blockSignals(False)
        self.empty.setVisible(shown == 0)
        self.list.setVisible(shown > 0)
        if shown:
            self.list.setCurrentRow(select)
        self._show_entry()

    def _entry(self) -> dict | None:
        item = self.list.currentItem() if hasattr(self, "list") else None
        return item.data(Qt.UserRole) if item is not None else None

    def _show_entry(self):
        entry = self._entry()
        self.original.setPlainText(entry["src"] if entry else "")
        self.translation.setText(entry["dst"] if entry else "")
        self._selection_changed()

    def _selected_text(self) -> str:
        return " ".join(self.original.textCursor().selectedText().split()).strip(" .,;:!?¡¿\"'()[]")

    def _selection_changed(self):
        self.save_btn.setEnabled(bool(self._selected_text()))

    def _save_selection(self):
        entry, word = self._entry(), self._selected_text()
        if entry and word:
            self.note.setText(tr("words.saving", word=word))
            self.save_word.emit(word, entry["src"], entry["dst"])

    def _listen_original(self):
        entry = self._entry()
        if not entry:
            return
        text = self._selected_text() or entry["src"]
        self._speak(text)

    def _copy_entry(self, key: str):
        entry = self._entry()
        if entry:
            QGuiApplication.clipboard().setText(entry[key])
            self.note.setText(tr("hist.copied"))

    def _clear(self):
        if self.note.text() == tr("hist.clear_confirm"):
            self.history.clear()
            self.note.setText("")
            self.refresh()
        else:
            self.note.setText(tr("hist.clear_confirm"))   # second click clears

    # ------------------------------------------------------------------ words tab
    def _words_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 10, 0, 0)
        lay.setSpacing(8)
        self.words_search = QLineEdit()
        self.words_search.setPlaceholderText(tr("words.search"))
        self.words_search.setClearButtonEnabled(True)
        self.words_search.textChanged.connect(self.refresh_words)
        lay.addWidget(self.words_search)

        self.words = QTableWidget(0, 3)
        self.words.setHorizontalHeaderLabels([tr("words.col_word"), tr("words.col_tr"), tr("words.col_sentence")])
        self.words.verticalHeader().setVisible(False)
        hh = self.words.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.Stretch)
        self.words.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.words.setWordWrap(True)
        self.words.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        self.words.itemChanged.connect(self._word_edited)
        lay.addWidget(self.words, 1)
        self.words_empty = QLabel(tr("words.empty"))
        self.words_empty.setObjectName("Muted")
        self.words_empty.setAlignment(Qt.AlignCenter)
        self.words_empty.setWordWrap(True)
        lay.addWidget(self.words_empty, 1)

        row = QHBoxLayout()
        listen = QPushButton(tr("speech.listen"))
        listen.clicked.connect(lambda: self._speak(self._word_entry()["word"]) if self._word_entry() else None)
        gloss = QPushButton(tr("words.to_glossary"))
        gloss.setToolTip(tr("words.to_glossary_hint"))
        gloss.clicked.connect(self._word_to_glossary)
        remove = QPushButton(tr("words.remove"))
        remove.clicked.connect(self._remove_word)
        export = QPushButton(tr("words.export"))
        export.setObjectName("Primary")
        export.clicked.connect(self._export)
        row.addWidget(listen)
        row.addWidget(gloss)
        row.addWidget(remove)
        row.addStretch(1)
        row.addWidget(export)
        lay.addLayout(row)
        return w

    def _words_changed(self):
        self.tabs.setTabText(1, tr("words.tab_count", n=len(self.vocab.entries)) if self.vocab.entries
                             else tr("words.tab"))
        if self.isVisible():
            self.refresh_words()

    def refresh_words(self):
        query = self.words_search.text().strip().lower()
        self.words.blockSignals(True)
        self.words.setRowCount(0)
        for e in reversed(self.vocab.entries):
            if query and not any(query in (e.get(k) or "").lower() for k in ("word", "tr", "context")):
                continue
            r = self.words.rowCount()
            self.words.insertRow(r)
            word = QTableWidgetItem(e["word"])
            word.setFlags(word.flags() & ~Qt.ItemIsEditable)
            word.setData(Qt.UserRole, e["word"])
            trans = QTableWidgetItem(e["tr"])
            trans.setToolTip(tr("words.edit_hint"))
            sentence = QTableWidgetItem(e.get("context", ""))
            sentence.setFlags(sentence.flags() & ~Qt.ItemIsEditable)
            sentence.setToolTip(e.get("context_tr", ""))
            for c, item in enumerate((word, trans, sentence)):
                self.words.setItem(r, c, item)
        self.words.resizeRowsToContents()
        self.words.blockSignals(False)
        has = self.words.rowCount() > 0
        self.words.setVisible(has)
        self.words_empty.setVisible(not has)
        self.tabs.setTabText(1, tr("words.tab_count", n=len(self.vocab.entries)) if self.vocab.entries
                             else tr("words.tab"))

    def _word_entry(self) -> dict | None:
        r = self.words.currentRow()
        item = self.words.item(r, 0) if r >= 0 else None
        return self.vocab.find(item.data(Qt.UserRole)) if item is not None else None

    def _word_edited(self, item):
        if item.column() == 1:
            word = self.words.item(item.row(), 0).data(Qt.UserRole)
            self.vocab.set_translation(word, item.text().strip())

    def _word_to_glossary(self):
        e = self._word_entry()
        if e:
            self.to_glossary.emit(e["word"], e["tr"])
            self.note.setText(tr("words.added_glossary", word=e["word"]))

    def _remove_word(self):
        e = self._word_entry()
        if e:
            self.vocab.remove(e["word"])

    def _export(self):
        if not self.vocab.entries:
            self.note.setText(tr("words.export_empty"))
            return
        path, chosen = QFileDialog.getSaveFileName(
            self, tr("words.export"), "GOCR-words", f"{tr('words.export_anki')} (*.txt);;{tr('words.export_excel')} (*.csv)")
        if not path:
            return
        if "csv" in chosen and not path.lower().endswith(".csv"):
            path += ".csv"
        elif "txt" in chosen and not path.lower().endswith((".txt", ".csv")):
            path += ".txt"
        try:
            n = self.vocab.export(path)
            self.note.setText(tr("words.exported", n=n, path=path))
        except OSError as exc:
            self.note.setText(tr("words.export_failed", error=exc))

    # ------------------------------------------------------------------ shared
    def _speak(self, text: str):
        lang = _lang_of(text)
        if not speech.speak(text, lang):
            self.note.setText(tr("speech.unavailable"))
        elif not speech.has_voice_for(lang):
            self.note.setText(tr("speech.no_voice"))
        else:
            self.note.setText("")

    def word_saved(self, entry: dict):
        self.note.setText(tr("words.saved", word=entry["word"], tr=entry["tr"]))

    def apply_theme(self, name: str):
        self.setStyleSheet(th.stylesheet(name))

    def show_and_raise(self, tab: int = 0):
        self.refresh()
        self.refresh_words()
        self.tabs.setCurrentIndex(tab)
        self.note.setText("")
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.hide()
            return
        super().keyPressEvent(e)
