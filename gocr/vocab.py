"""'My words': words and phrases the user saves to learn them, with their translation and the
sentence where they appeared (kept in %APPDATA%\\GOCR\\words.json). Can be exported for Anki
(tab-separated text) or Excel (CSV)."""
from __future__ import annotations

import csv
import json
import logging
import time
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from gocr.config import app_data_dir

log = logging.getLogger(__name__)


class Vocabulary(QObject):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.path = app_data_dir() / "words.json"
        self.entries: list[dict] = []   # {"t", "word", "tr", "context", "context_tr", "lang"}
        self.load()

    def load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.entries = [e for e in data if isinstance(e, dict) and e.get("word")]
        except FileNotFoundError:
            self.entries = []
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not read the word list: %r", exc)
            self.entries = []

    def save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.entries, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not save the word list: %r", exc)

    def find(self, word: str) -> dict | None:
        key = word.strip().lower()
        return next((e for e in self.entries if e["word"].lower() == key), None)

    def add(self, word: str, translation: str, context: str = "", context_tr: str = "", lang: str = "") -> dict:
        word = " ".join(word.split()).strip(" .,;:!?¡¿\"'()[]")
        entry = self.find(word)
        if entry is None:
            entry = {"t": time.time(), "word": word, "tr": translation, "context": context,
                     "context_tr": context_tr, "lang": lang}
            self.entries.append(entry)
        else:                                  # saved again: refresh it and move it to the top
            self.entries.remove(entry)
            entry.update(t=time.time(), tr=translation or entry["tr"], context=context or entry["context"],
                         context_tr=context_tr or entry.get("context_tr", ""))
            self.entries.append(entry)
        self.save()
        self.changed.emit()
        return entry

    def set_translation(self, word: str, translation: str) -> None:
        entry = self.find(word)
        if entry is not None and entry["tr"] != translation:
            entry["tr"] = translation
            self.save()
            self.changed.emit()

    def remove(self, word: str) -> None:
        entry = self.find(word)
        if entry is not None:
            self.entries.remove(entry)
            self.save()
            self.changed.emit()

    # ------------------------------------------------------------------ export
    def export(self, path: str | Path) -> int:
        """Writes the list for Anki (.txt: tab-separated, one card per line) or Excel (.csv)."""
        path = Path(path)
        rows = list(reversed(self.entries))
        if path.suffix.lower() == ".csv":
            # UTF-8 with BOM and "sep=;" so Excel opens it correctly in any language
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                fh.write("sep=;\n")
                w = csv.writer(fh, delimiter=";")
                w.writerow(["Word", "Translation", "Sentence", "Sentence translation", "Date"])
                for e in rows:
                    w.writerow([e["word"], e["tr"], e.get("context", ""), e.get("context_tr", ""),
                                time.strftime("%Y-%m-%d", time.localtime(e.get("t", 0)))])
        else:
            # Anki: File > Import, fields separated by tabs; HTML allowed in fields
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write("#separator:tab\n#html:true\n#columns:Front\tBack\n")
                for e in rows:
                    back = _html(e["tr"])
                    if e.get("context"):
                        back += f"<br><br><i>{_html(e['context'])}</i>"
                        if e.get("context_tr"):
                            back += f"<br><small>{_html(e['context_tr'])}</small>"
                    fh.write(f"{_tsv(_html(e['word']))}\t{_tsv(back)}\n")
        return len(rows)


def _html(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _tsv(text: str) -> str:
    return text.replace("\t", " ").replace("\r", " ").replace("\n", "<br>")
