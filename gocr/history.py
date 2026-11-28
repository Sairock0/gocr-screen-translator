"""History of the last translations (kept in %APPDATA%\\GOCR\\history.json)."""
from __future__ import annotations

import json
import logging
import time

from PySide6.QtCore import QObject, QTimer, Signal

from gocr.config import app_data_dir

log = logging.getLogger(__name__)

MAX_ENTRIES = 300


class History(QObject):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.path = app_data_dir() / "history.json"
        self.entries: list[dict] = []     # newest last: {"t": epoch, "src": str, "dst": str}
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(2000)
        self._save_timer.timeout.connect(self.save)
        self.load()

    def load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.entries = [e for e in data if isinstance(e, dict) and e.get("src") and e.get("dst")][-MAX_ENTRIES:]
        except FileNotFoundError:
            self.entries = []
        except Exception as exc:  # noqa: BLE001 - a broken file must not stop the app
            log.warning("Could not read the history: %r", exc)
            self.entries = []

    def save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.entries, ensure_ascii=False, indent=0), encoding="utf-8")
            tmp.replace(self.path)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not save the history: %r", exc)

    def add(self, original: str, translation: str) -> None:
        original, translation = " ".join(original.split()), " ".join(translation.split())
        if not original or not translation:
            return
        # live mode shows the same text again and again: keep it once (moved to the top)
        for i in range(len(self.entries) - 1, max(-1, len(self.entries) - 30), -1):
            if self.entries[i]["src"] == original:
                entry = self.entries.pop(i)
                entry.update(t=time.time(), dst=translation)
                self.entries.append(entry)
                break
        else:
            self.entries.append({"t": time.time(), "src": original, "dst": translation})
            del self.entries[:-MAX_ENTRIES]
        self._save_timer.start()
        self.changed.emit()

    def add_blocks(self, blocks) -> None:
        for b in blocks:
            if getattr(b, "translation", "") and b.translation.strip() != b.text.strip():
                self.add(b.text, b.translation)

    def clear(self) -> None:
        self.entries = []
        self.save()
        self.changed.emit()
