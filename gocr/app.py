"""Entry point and main controller of GOCR."""
from __future__ import annotations

import concurrent.futures
import getpass
import logging
import sys
import time
import traceback
from logging.handlers import RotatingFileHandler

import cv2
import numpy as np
from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QActionGroup, QDesktopServices, QIcon, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from gocr import APP_NAME, APP_TITLE, VERSION, capture, i18n, pipeline, winapi
from gocr.config import AREA_MAX_H, AREA_MAX_W, AREA_MIN_H, AREA_MIN_W, Settings, app_data_dir, resource_path
from gocr.hooks import MOD_ALT, MOD_CTRL, MOD_SHIFT, HookSignals, InputHook
from gocr.i18n import tr
from gocr.history import History
from gocr.vocab import Vocabulary
from gocr.ocr import OcrError, engine_variant, get_engine
from gocr.translate import TARGET_LANGS
from gocr.ui import theme as th
from gocr.ui.area import AreaWidget
from gocr.ui.overlay import ResultOverlay
from gocr.ui.settings_window import SettingsWindow
from gocr.ui.widgets import ThemeAware, hotkey_display_name

log = logging.getLogger("gocr")
LIVE_INTERVAL = 0.45        # longest wait between full OCR passes in live mode (seconds)
LIVE_MIN_INTERVAL = 0.15    # shortest wait, when a pass (OCR + translation) is fast
LIVE_FAST_INTERVAL = 0.12   # quick check: did the area move / did the screen change?
_APP_MUTEX = None


def setup_logging() -> None:
    handler = RotatingFileHandler(app_data_dir() / "gocr.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    if sys.stderr is not None:
        root.addHandler(logging.StreamHandler())

    def excepthook(etype, value, tb):
        log.error("Unhandled exception:\n%s", "".join(traceback.format_exception(etype, value, tb)))
    sys.excepthook = excepthook


def _init_worker() -> None:
    if winapi.IS_WIN:
        from gocr.ocr.windows_ocr import init_thread
        init_thread()


class Controller(QObject):
    result_ready = Signal(int, object)
    stage = Signal(int, str)
    languages_ready = Signal(object)
    test_done = Signal(bool, str)
    live_ready = Signal(int, object, object)
    mt_progress = Signal(str, float, str)     # offline model download: pair, 0..1, error
    device_ready = Signal(object)             # RapidOCR device info (dict) or None
    update_found = Signal(object, str)        # newer version (or None), releases page
    word_ready = Signal(str, str, str, str, str)   # word, translation, sentence, sentence translation, lang

    def __init__(self, app: QApplication, settings: Settings, start_hidden: bool):
        super().__init__()
        self.app = app
        self.settings = settings
        self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="GOCR-ocr",
                                                              initializer=_init_worker)
        self.job = 0
        self.busy_rect: tuple[int, int, int, int] | None = None
        self.cur_w, self.cur_h = int(settings["area_w"]), int(settings["area_h"])
        self.cache = pipeline.TranslationCache()
        self.ocr_languages: list[tuple[str, str]] = []
        self.live = False
        self.live_inflight = False
        self.scene = None
        self.shown_blocks = []
        self.live_last = self.live_last_full = 0.0
        self.live_pass_s = getattr(self, "live_pass_s", 0.3)
        self.live_last_area = None
        self.snip_started = None
        self.press_time = 0.0
        self.press_was_live = False
        self.wheel_used = False
        self.live_warning_logged = ""
        self.timing_last_log = time.monotonic()
        self.mt_state = {"pair": "", "progress": 0.0, "error": ""}
        self.history = History()
        self.vocab = Vocabulary()
        self.history_window = None
        self.update_version: str | None = None
        self.update_url = ""

        i18n.set_language(settings["ui_lang"])
        self.icon = QIcon(str(resource_path("assets", "icon.png")))
        app.setWindowIcon(self.icon)

        # --- windows
        self.area = AreaWidget()
        self.overlay = ResultOverlay()
        self.overlay.closed.connect(self._overlay_closed)
        self.window: SettingsWindow | None = None
        self._create_window()
        app.commitDataRequest.connect(lambda *_: setattr(self.window, "allow_close", True))  # Windows shutdown

        # --- global hooks
        self.signals = HookSignals()
        self.signals.pressed.connect(self.on_pressed)
        self.signals.released.connect(self.on_released)
        self.signals.cancelled.connect(self.on_cancelled)
        self.signals.wheel.connect(self.on_wheel)
        self.signals.dismiss.connect(self.on_dismiss)
        self.signals.snip.connect(self.on_snip)
        self.signals.pin.connect(self.on_pin)
        self.hook = InputHook(self.signals)
        self.hook.hotkey = dict(settings["hotkey"])
        self.hook.pin_hotkey = dict(settings["pin_hotkey"])
        self.hook.enabled = bool(settings["hotkey_enabled"])
        self.hook.start()

        self.follow = QTimer(self)
        self.follow.setInterval(12)
        self.follow.timeout.connect(self._follow_mouse)
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(500)
        self.save_timer.timeout.connect(self.settings.save)

        self.live_timer = QTimer(self)
        self.live_timer.setInterval(60)
        self.live_timer.timeout.connect(self._live_tick)

        self.result_ready.connect(self.on_result)
        self.live_ready.connect(self.on_live_result)
        self.stage.connect(self._on_stage)
        self.languages_ready.connect(self._languages_loaded)
        self.test_done.connect(lambda ok, text: self.window.show_test_result(ok, text))
        self.mt_progress.connect(self._on_mt_progress)
        self.device_ready.connect(self._on_device_ready)
        self.update_found.connect(self._on_update_found)
        self.word_ready.connect(self._on_word_ready)
        from gocr import offline_mt
        offline_mt.downloads.listener = lambda pair, p, err: self.mt_progress.emit(pair or "", float(p), err or "")

        self._build_tray()
        self.apply_theme()
        self.apply_overlay_settings()
        self.refresh_status()
        QTimer.singleShot(1500, self.refresh_status)  # check that the hooks were installed

        # Windows OCR languages and engine warm-up (on the OCR thread)
        if winapi.IS_WIN:
            self.executor.submit(self._load_languages)
        else:
            self.window.set_ocr_languages([])
        self.prewarm()
        self.refresh_offline_status()
        QTimer.singleShot(4000, self.prefetch_models)
        QTimer.singleShot(15000, self.check_updates)

        if winapi.IS_WIN:  # the registry is the source of truth (the installer can enable it too)
            settings["start_with_windows"] = winapi.is_start_with_windows()
            self.window.load_values()

        if start_hidden:
            log.info("Started in the system tray")
        else:
            self.window.show_and_raise()

    # ------------------------------------------------------------------ settings window
    def _create_window(self):
        """(Re)creates the settings window, e.g. after the UI language changes."""
        old = self.window
        win = SettingsWindow(self.settings, QPixmap(str(resource_path("assets", "icon.png"))))
        win.setWindowIcon(self.icon)
        win.theme_toggled.connect(self.toggle_theme)
        win.hotkey_changed.connect(self.set_hotkey)
        win.hotkey_capture.connect(self._capturing)
        win.setting_changed.connect(self.on_setting)
        win.hide_requested.connect(self.hide_window)
        win.test_translation.connect(self.run_translation_test)
        win.download_models.connect(lambda: self.prefetch_models(force=True))
        win.pin_hotkey_changed.connect(self.set_pin_hotkey)
        win.open_history.connect(self.show_history)
        win.open_update.connect(self.open_update_page)
        self.window = win
        if old is not None:
            win.set_ocr_languages(self.ocr_languages)
            QTimer.singleShot(0, self.refresh_offline_status)
            QTimer.singleShot(0, lambda: self._on_device_ready(getattr(self, "device_info", None)))
            win.apply_theme(self.settings["theme"])
            win.set_update_available(self.update_version)
            win.setGeometry(old.geometry())
            visible = old.isVisible()
            old.allow_close = True
            old.close()
            old.deleteLater()
            if visible:
                win.show_and_raise()

    def _languages_loaded(self, langs):
        self.ocr_languages = langs
        self.window.set_ocr_languages(langs)

    # ------------------------------------------------------------------ tray
    def _build_tray(self):
        self.tray = QSystemTrayIcon(self.icon, self)
        self.menu = QMenu()
        self.menu.aboutToShow.connect(self._sync_tray)
        self.tray.setContextMenu(self.menu)
        self._retranslate_tray()
        self.tray.activated.connect(self._tray_activated)
        self.tray.messageClicked.connect(lambda: self.open_update_page() if self.update_version else None)
        self.tray.show()

    def _retranslate_tray(self):
        """(Re)builds the tray menu: quick switches for what changes most often."""
        m = self.menu
        m.clear()
        self.act_update = QAction(m)
        self.act_update.triggered.connect(self.open_update_page)
        m.addAction(self.act_update)
        m.addAction(tr("tray.open"), lambda: self.window.show_and_raise())
        m.addAction(tr("tray.history"), self.show_history)
        m.addAction(tr("tray.words"), lambda: self.show_history(1))
        m.addSeparator()

        self.mode_menu = m.addMenu(tr("tray.mode"))
        group = QActionGroup(self.mode_menu)
        self.mode_actions = {}
        for key, label in (("release", tr("mode.release")),
                           ("hold", f"{tr('mode.live')} · {tr('mode.hold')}"),
                           ("toggle", f"{tr('mode.live')} · {tr('mode.toggle')}")):
            act = self.mode_menu.addAction(label)
            act.setCheckable(True)
            group.addAction(act)
            act.triggered.connect(lambda _c=False, k=key: self._tray_mode(k))
            self.mode_actions[key] = act

        self.translator_menu = m.addMenu(tr("tray.translator"))
        group = QActionGroup(self.translator_menu)
        self.translator_actions = {}
        for key, label in (("offline", tr("tr.engine_offline")), ("google", tr("tr.engine_google"))):
            act = self.translator_menu.addAction(label)
            act.setCheckable(True)
            group.addAction(act)
            act.triggered.connect(lambda _c=False, k=key: self._tray_setting("translator", k))
            self.translator_actions[key] = act

        self.target_menu = m.addMenu(tr("tray.target"))
        group = QActionGroup(self.target_menu)
        self.target_actions = {}
        for code in TARGET_LANGS:
            act = self.target_menu.addAction(i18n.lang_name(code))
            act.setCheckable(True)
            group.addAction(act)
            act.triggered.connect(lambda _c=False, k=code: self._tray_setting("target_lang", k))
            self.target_actions[code] = act

        m.addSeparator()
        self.act_pause = m.addAction(tr("tray.pause"))
        self.act_pause.setCheckable(True)
        self.act_pause.toggled.connect(lambda paused: self.on_setting("hotkey_enabled", not paused, from_tray=True))
        m.addAction(tr("tray.theme"), self.toggle_theme)
        m.addSeparator()
        m.addAction(tr("tray.quit"), self.quit)
        self._sync_tray()

    def _sync_tray(self):
        s = self.settings
        mode = "release" if s["translate_mode"] == "release" else s["live_activation"]
        self.mode_actions[mode].setChecked(True)
        self.translator_actions[s["translator"]].setChecked(True)
        if s["target_lang"] in self.target_actions:
            self.target_actions[s["target_lang"]].setChecked(True)
        self.act_pause.blockSignals(True)
        self.act_pause.setChecked(not s["hotkey_enabled"])
        self.act_pause.blockSignals(False)
        self.act_update.setVisible(bool(self.update_version))
        if self.update_version:
            self.act_update.setText(tr("tray.update", version=self.update_version))

    def _tray_setting(self, key: str, value):
        self.on_setting(key, value)
        self.window.load_values()

    def _tray_mode(self, key: str):
        if key == "release":
            self.on_setting("translate_mode", "release")
        else:
            self.settings["live_activation"] = key
            self.on_setting("translate_mode", "live")
        self.window.load_values()

    def _tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            if self.window.isVisible() and not self.window.isMinimized():
                self.hide_window()
            else:
                self.window.show_and_raise()

    def hide_window(self):
        self.window.hide()
        if not self.settings["tray_hint_shown"] and QSystemTrayIcon.supportsMessages():
            self.tray.showMessage(tr("tray.hint_title"), tr("tray.hint_body", key=hotkey_display_name(self.settings["hotkey"])),
                                  self.icon, 5000)
            self.settings["tray_hint_shown"] = True
            self.save_timer.start()

    def quit(self):
        log.info("Quitting")
        self.settings.save()
        self.hook.stop()
        self.tray.hide()
        self.executor.shutdown(wait=False, cancel_futures=True)
        self.window.allow_close = True
        self.app.exit(0)

    # ------------------------------------------------------------------ status / theme
    def refresh_status(self):
        name = hotkey_display_name(self.settings["hotkey"])
        toggle = self.settings["live_activation"] == "toggle"
        if winapi.IS_WIN and self.hook.attempted and not self.hook.ok:
            text, kind = tr("status.hook_failed"), "error"
        elif not self.settings["hotkey_enabled"]:
            text, kind = tr("status.paused"), "warn"
        elif self.live:
            text, kind = tr("status.live_on_toggle" if toggle else "status.live_on_hold", key=name), "ok"
        elif self.settings["translate_mode"] == "live":
            text, kind = tr("status.live_toggle" if toggle else "status.live_hold", key=name), "ok"
        else:
            text, kind = tr("status.release", key=name), "ok"
        self.window.set_status(text, kind)
        self.tray.setToolTip(f"{APP_TITLE} — {text}")

    def apply_theme(self):
        name = self.settings["theme"]
        ThemeAware.theme_name = name
        self.window.apply_theme(name)
        self.menu.setStyleSheet(th.stylesheet(name))
        self.area.theme = name
        self.overlay.theme = name
        if self.history_window is not None:
            self.history_window.apply_theme(name)
        self.refresh_status()

    def toggle_theme(self):
        self.settings["theme"] = "light" if self.settings["theme"] == "dark" else "dark"
        self.apply_theme()
        self.save_timer.start()

    def apply_overlay_settings(self):
        s = self.settings
        self.overlay.style_mode = s["overlay_style"]
        self.overlay.opacity = float(s["overlay_opacity"])
        self.overlay.show_tooltip = bool(s["show_original_tooltip"])

    def set_ui_language(self, code: str):
        i18n.set_language(code)
        self._retranslate_tray()
        if self.history_window is not None:     # rebuilt with the new language when opened again
            self.history_window.close()
            self.history_window.deleteLater()
            self.history_window = None
        self._create_window()
        self.refresh_status()

    # ------------------------------------------------------------------ settings
    def set_hotkey(self, hk: dict):
        self.settings["hotkey"] = hk
        self.hook.hotkey = dict(hk)
        self.hook.reset()
        self.refresh_status()
        self.save_timer.start()

    def set_pin_hotkey(self, hk: dict):
        self.settings["pin_hotkey"] = hk
        self.hook.pin_hotkey = dict(hk)
        self.save_timer.start()

    def show_history(self, tab: int = 0):
        if self.history_window is None:
            from gocr.ui.history_window import HistoryWindow
            self.history_window = HistoryWindow(self.history, self.vocab, self.settings["theme"])
            self.history_window.setWindowIcon(self.icon)
            self.history_window.save_word.connect(self.save_vocab_word)
            self.history_window.to_glossary.connect(self.add_glossary_term)
        self.history_window.show_and_raise(tab)

    def save_vocab_word(self, word: str, sentence: str, sentence_tr: str):
        """Translates the selected word on its own (worker thread) and saves it in My words."""
        opts = self._opts()

        def work():
            from gocr.translate import translate_texts
            lang = ""
            try:
                from gocr.offline_mt import detect_language
                lang = detect_language(sentence)
            except Exception:  # noqa: BLE001
                pass
            try:
                src = lang if lang and opts["source_lang"] == "auto" else opts["source_lang"]
                translation = translate_texts([word], opts["target_lang"], src, engine=opts["translator"],
                                              glossary=opts["glossary"])[0]
            except Exception as exc:  # noqa: BLE001 - save it anyway; the translation can be typed later
                log.warning("Could not translate the saved word %r: %r", word, exc)
                translation = ""
            translation = translation.strip()
            if translation and word[:1].islower() and translation[:1].isupper():
                translation = translation[0].lower() + translation[1:]     # a word, not a sentence
            if translation.endswith(".") and not word.endswith("."):
                translation = translation[:-1]
            self.word_ready.emit(word, translation, sentence, sentence_tr, lang)
        self.executor.submit(work)

    def _on_word_ready(self, word, translation, sentence, sentence_tr, lang):
        entry = self.vocab.add(word, translation, sentence, sentence_tr, lang)
        if self.history_window is not None:
            self.history_window.word_saved(entry)

    def add_glossary_term(self, word: str, translation: str):
        terms = [list(t) for t in self.settings["glossary"]]
        for t in terms:
            if t[0].lower() == word.lower():
                t[1] = translation
                break
        else:
            terms.append([word, translation])
        self.on_setting("glossary", terms)
        self.window._load_glossary(terms)

    def check_updates(self, force: bool = False):
        if not self.settings["check_updates"]:
            return
        now = time.time()
        if not force and now - float(self.settings["last_update_check"] or 0) < 20 * 3600:
            return
        self.settings["last_update_check"] = now
        self.save_timer.start()
        from gocr import updates
        updates.check_async(lambda version, url: self.update_found.emit(version, url))

    def _on_update_found(self, version, url: str):
        self.update_url = url
        if not version:
            return
        self.update_version = str(version)
        self.window.set_update_available(self.update_version)
        if QSystemTrayIcon.supportsMessages():
            self.tray.showMessage(tr("upd.title", version=self.update_version), tr("upd.body"), self.icon, 8000)

    def open_update_page(self):
        from gocr import updates
        QDesktopServices.openUrl(QUrl(self.update_url or updates.RELEASES_URL))

    def _capturing(self, on: bool):
        self.hook.capturing = on

    def on_setting(self, key: str, value, from_tray: bool = False):
        self.settings[key] = value
        if key == "area_w":
            self.cur_w = int(value)
        elif key == "area_h":
            self.cur_h = int(value)
        elif key == "hotkey_enabled":
            self.hook.enabled = bool(value)
            self.hook.reset()
            if from_tray:
                self.window.load_values()
            else:
                self._sync_tray()
            self.refresh_status()
        elif key in ("translator", "target_lang", "source_lang"):
            self.refresh_offline_status()
            if key != "source_lang":
                QTimer.singleShot(300, self.prefetch_models)
        elif key in ("ocr_engine", "ocr_lang", "rapid_script", "ocr_device"):
            self.window.update_engine_ui()
            self.prewarm()
        elif key in ("translate_mode", "live_activation"):
            if self.live and self.settings["translate_mode"] != "live":
                self.stop_live(keep=False)
            self.window.update_mode_ui()
            self.refresh_status()
        elif key == "start_with_windows":
            winapi.set_start_with_windows(bool(value))
        elif key.startswith("overlay_") or key == "show_original_tooltip":
            self.apply_overlay_settings()
        elif key == "ui_lang":
            QTimer.singleShot(0, lambda: self.set_ui_language(value))
        elif key == "glossary":
            self.cache = pipeline.TranslationCache()   # translations made without the new terms
            self.shown_blocks = []
            self.scene = None
        elif key == "check_updates" and value:
            QTimer.singleShot(0, lambda: self.check_updates(force=True))
        self.save_timer.start()

    def run_translation_test(self):
        target = self.settings["target_lang"]
        engine = self.settings["translator"]

        def work():
            from gocr.translate import TranslateError, test_translation
            try:
                text, used, ms = test_translation(target, engine)
                self.test_done.emit(True, tr("tr.test_ok_engine", text=text, ms=f"{ms:.0f}",
                                             engine=tr("tr.used_offline" if used == "offline" else "tr.used_google")))
            except TranslateError as exc:
                self.test_done.emit(False, str(exc) + "\n" + tr("tr.test_log"))
            except Exception as exc:  # noqa: BLE001
                log.exception("Translation test failed")
                self.test_done.emit(False, repr(exc))
        self.executor.submit(work)

    def _load_languages(self):
        from gocr.ocr.windows_ocr import available_languages
        langs = available_languages()
        log.info("Windows OCR languages: %s", langs)
        self.languages_ready.emit(langs)

    def prewarm(self):
        engine, lang = self.settings["ocr_engine"], engine_variant(self._opts())

        def warm():
            try:
                from gocr.wordsplit import fix_spacing
                fix_spacing("warmupwords")  # loads the word list
                if self.settings["translator"] == "offline":
                    try:
                        from gocr import offline_mt
                        offline_mt.preload()   # language identifier
                        # load the usual model and translate once, so the first real one is fast
                        pairs = offline_mt.route("en", self.settings["target_lang"]) or []
                        if pairs and all(offline_mt.is_installed(p) for p in pairs):
                            offline_mt.translate_texts(["Warming up."], self.settings["target_lang"], "en")
                    except Exception:  # noqa: BLE001
                        pass
                eng = get_engine(engine, lang)
                if engine == "rapid":
                    self.device_ready.emit({"device": eng.device, **eng.timings})
            except Exception as exc:
                log.warning("Could not preload the %s engine: %s", engine, exc)
        self.executor.submit(warm)

    def _refresh_device_info(self):
        """RapidOCR may have left the graphics card (busy with the game): show it in the settings."""
        from gocr.ocr import _engine_cache
        eng = _engine_cache.get(("rapid", engine_variant(self._opts())))
        info = getattr(self, "device_info", None)
        if eng is not None and info and getattr(eng, "device", info["device"]) != info["device"]:
            self._on_device_ready({"device": eng.device, **eng.timings})

    def _on_device_ready(self, info):
        self.device_info = info
        if not info or self.window is None:
            return
        name = tr("ocr.device_gpu" if info["device"] == "gpu" else "ocr.device_cpu").lower()
        if "gpu" in info and "cpu" in info:
            text = tr("ocr.device_times", device=name, cpu=f"{info['cpu']:.0f}", gpu=f"{info['gpu']:.0f}")
        elif "gpu" in info:
            text = tr("ocr.device_using", device=name)
        else:
            from gocr.ocr.rapid_ocr import gpu_available
            text = tr("ocr.device_using", device=name) if gpu_available() else tr("ocr.device_nogpu")
        self.window.set_device_info(text)
        self.window.update_engine_ui()

    # ------------------------------------------------------------------ offline translator
    @staticmethod
    def _pair_name(pair: str) -> str:
        s, _, t = pair.partition("-")
        return f"{i18n.lang_name(s).lower()} → {i18n.lang_name(t).lower()}"

    def _needed_pairs(self) -> list[str] | None:
        """Models for the usual case: the chosen original language (English when automatic)."""
        from gocr import offline_mt
        src = self.settings["source_lang"]
        src = "en" if src == "auto" else src
        return offline_mt.route(src, self.settings["target_lang"])

    def prefetch_models(self, force: bool = False):
        if self.settings["translator"] != "offline":
            return
        from gocr import offline_mt
        pairs = self._needed_pairs()
        if pairs:
            if force:
                offline_mt.downloads.failed.clear()
            offline_mt.downloads.request(pairs)
        self.refresh_offline_status()

    def refresh_offline_status(self):
        if self.window is None:
            return
        from gocr import offline_mt
        st = self.mt_state
        if self.settings["translator"] != "offline":
            self.window.set_offline_status(tr("mt.google"), False)
            return
        pairs = self._needed_pairs()
        if offline_mt.downloads.busy() and st["pair"]:
            self.window.set_offline_status(tr("mt.downloading", pair=self._pair_name(st["pair"]),
                                              pct=int(st["progress"] * 100)), False)
        elif pairs is None:
            self.window.set_offline_status(tr("mt.unsupported", lang=i18n.lang_name(self.settings["target_lang"])), False)
        elif st["error"] and any(not offline_mt.is_installed(p) for p in pairs):
            self.window.set_offline_status(tr("mt.failed", error=st["error"][:80]), True)
        elif pairs and any(not offline_mt.is_installed(p) for p in pairs):
            shown = pairs[0] if len(pairs) == 1 else f"{pairs[0].split('-')[0]}-{pairs[-1].split('-')[1]}"
            self.window.set_offline_status(tr("mt.not_yet", pair=self._pair_name(shown)), True)
        else:
            ready = [self._pair_name(p) for p in offline_mt.installed_pairs()] or ["-"]
            self.window.set_offline_status(tr("mt.ready", pairs=", ".join(ready)), False)

    def _on_mt_progress(self, pair: str, progress: float, error: str):
        if pair:
            self.mt_state.update(pair=pair, progress=progress, error=error)
        elif not error:
            self.mt_state.update(pair="", progress=0.0)
        if progress >= 1.0 and pair:
            self.mt_state["error"] = ""
        self.refresh_offline_status()

    # ------------------------------------------------------------------ capture area
    def _area_rect(self) -> tuple[int, int, int, int]:
        x, y = winapi.cursor_pos()
        return capture.clamp_rect(x - self.cur_w // 2, y - self.cur_h // 2, self.cur_w, self.cur_h)

    def _follow_mouse(self):
        rect = self._area_rect()
        if rect != self.area.phys or not self.area.isVisible():
            self.area.set_phys_rect(*rect)
            if self.live and self.overlay.isVisible():
                self.overlay.set_view(rect)

    def _opts(self) -> dict:
        return {k: self.settings[k] for k in ("ocr_engine", "ocr_lang", "rapid_script", "ocr_device",
                                              "target_lang", "source_lang", "translator", "glossary")}

    def _reset_size_if_needed(self):
        if not self.settings["remember_size"]:
            self.cur_w, self.cur_h = int(self.settings["area_w"]), int(self.settings["area_h"])

    def on_pressed(self):
        self.press_time = time.monotonic()
        self.wheel_used = False
        self.press_was_live = self.live
        if self.settings["translate_mode"] == "live":
            if not self.live:
                self.start_live()
            return
        self.overlay.dismiss()
        self.job += 1  # discard pending results
        self._reset_size_if_needed()
        self.area.theme = self.settings["theme"]
        self.area.set_phys_rect(*self._area_rect())
        self.area.show_aiming()
        self.follow.start()

    def on_wheel(self, delta: int, mods: int):
        self.wheel_used = True
        steps = delta / 120.0
        w, h = float(self.cur_w), float(self.cur_h)
        if mods & MOD_CTRL and not mods & MOD_ALT:
            h += 15 * steps                       # Ctrl + wheel: height
        elif mods & MOD_ALT and not mods & MOD_CTRL:
            w += 30 * steps                       # Alt + wheel: width
        elif mods & MOD_SHIFT:
            f = 1.03 ** steps                     # Shift + wheel: fine adjustment of both
            w, h = w * f, h * f
        else:
            f = 1.12 ** steps                     # wheel alone: both, keeping the ratio
            w, h = w * f, h * f
        self.cur_w = int(min(max(round(w), AREA_MIN_W), AREA_MAX_W))
        self.cur_h = int(min(max(round(h), AREA_MIN_H), AREA_MAX_H))
        rect = self._area_rect()
        self.area.set_phys_rect(*rect)
        if self.live:
            self.overlay.set_view(rect)
            self.scene = None   # new area: read again instead of reusing the previous pass
        if self.settings["remember_size"]:
            self.settings["area_w"], self.settings["area_h"] = self.cur_w, self.cur_h
            self.window.set_area_size(self.cur_w, self.cur_h)
            self.save_timer.start()

    def on_cancelled(self):
        """Esc while the hotkey is held."""
        if self.live:
            self.stop_live(keep=False)
            return
        self.follow.stop()
        self.area.hide_area()

    def on_dismiss(self):
        """Esc while a translation is on screen or live mode is on."""
        if self.live:
            self.stop_live(keep=False)
        else:
            self.overlay.dismiss()

    def on_released(self):
        if self.live:
            if self.settings["live_activation"] == "toggle":
                quick = (time.monotonic() - self.press_time) < 0.35 and not self.wheel_used
                if self.press_was_live and quick:   # short tap while live mode is on → turn it off
                    self.stop_live(keep=False)       # turning it off restores everything
            else:
                self.stop_live(keep=False)
            return
        if self.settings["translate_mode"] == "live":
            return
        # --- "on release" mode: hide the frame before capturing so the OCR never reads it
        self.follow.stop()
        rect = self._area_rect()
        self.job += 1
        jid = self.job
        self.area.hide_area()
        QTimer.singleShot(60, lambda: self._capture_single(jid, rect))

    def _capture_single(self, jid: int, area: tuple[int, int, int, int]):
        if jid != self.job:
            return
        cap = pipeline.expanded_rect(area)
        try:
            img = capture.grab(*cap)
        except Exception:
            log.exception("Screen capture failed")
            self.overlay.show_message(area, tr("msg.capture_failed"), "error")
            self.hook.overlay_visible = True
            return
        self.busy_rect = area
        self.area.set_phys_rect(*area)
        self.area.show_aiming()
        self.area.show_busy(tr("area.reading"))
        fut = self.executor.submit(pipeline.process, img, cap, area, self._opts(), self.cache,
                                   lambda text, j=jid: self.stage.emit(j, text))
        fut.add_done_callback(lambda f, j=jid: self.result_ready.emit(j, f))

    def _on_stage(self, jid: int, text: str):
        if jid == self.job and self.area.isVisible():
            self.area.show_busy(text)

    def on_result(self, jid: int, fut):
        if jid != self.job:
            return
        rect = self.busy_rect or self.area.phys
        self.area.hide_area()
        try:
            blocks, warning = fut.result()
        except concurrent.futures.CancelledError:
            return
        except OcrError as exc:
            self.overlay.show_message(rect, str(exc), "error", 8)
            self.hook.overlay_visible = True
            return
        except Exception as exc:
            log.exception("OCR error")
            self.overlay.show_message(rect, tr("msg.ocr_error", error=exc), "error", 6)
            self.hook.overlay_visible = True
            return
        log.info("Result: %d blocks", len(blocks))
        if not blocks:
            self.overlay.show_message(rect, tr("msg.no_text"), "warn", 2)
        elif warning:
            log.warning("Translation problem: %s: %s", getattr(warning, "kind", "?"), warning)
            self.overlay.show_message(rect, str(warning), "error", 5)
        else:
            self.overlay.set_excluded(False)  # so it shows up in Win+Shift+S
            self.overlay.show_blocks(blocks, rect, int(self.settings["overlay_auto_hide"]), interactive=True)
            if self.settings["history_enabled"]:
                self.history.add_blocks(blocks)
        self.hook.overlay_visible = True

    def _overlay_closed(self):
        self.hook.overlay_visible = self.live

    # ------------------------------------------------------------------ live mode
    def start_live(self):
        self.overlay.dismiss()
        self.job += 1
        self._reset_size_if_needed()
        self.live = True
        self.live_inflight = False
        self.scene = None
        self.shown_blocks = []
        self.live_last = self.live_last_full = 0.0
        self.live_last_area = None
        self.snip_started = None
        self.hook.overlay_visible = True
        self.hook.free_wheel = self.settings["live_activation"] == "toggle"
        self.hook.snip_intercept = True
        self.hook.pin_armed = True
        self.area.theme = self.settings["theme"]
        self.area.set_phys_rect(*self._area_rect())
        self.area.show_aiming(tr("area.live"))
        self.overlay.set_excluded(True)
        if not self._capture_safe():
            log.warning("Capture exclusion unavailable: the frame will flicker on every pass")
        self.follow.start()
        self.live_timer.start()
        self.refresh_status()

    def _capture_safe(self) -> bool:
        return self.area.ensure_native() and self.overlay.excluded

    def stop_live(self, keep: bool):
        if not self.live:
            return
        self.live = False
        self.snip_started = None
        self.hook.free_wheel = False
        self.hook.snip_intercept = False
        self.hook.pin_armed = False
        self.live_timer.stop()
        self.follow.stop()
        self.job += 1
        self.area.hide_area()
        if keep and self.overlay.items and self.overlay.isVisible():
            self.overlay.set_view(None)
            self.overlay.set_interactive(True)
            self.overlay.set_excluded(False)   # visible to Win+Shift+S
            self.overlay.start_auto_hide(int(self.settings["overlay_auto_hide"]))
            self.hook.overlay_visible = True
        else:
            self.overlay.dismiss()
        self.refresh_status()

    def on_pin(self):
        """Pin key in live mode: live mode stops and the translation stays where it is
        (click or Esc closes it, right-click copies it)."""
        if not self.live:
            return
        if not self.overlay.items or not self.overlay.isVisible():
            return                                 # nothing to keep yet
        log.info("Live translation pinned")
        self.stop_live(keep=True)

    # --- Windows snipping (Win+Shift+S / Print Screen) while live mode is on
    def on_snip(self, kind: str):
        if not self.live:
            winapi.send_snip_keys(kind)
            return
        log.info("Screen snip: live mode paused")
        self.snip_started = time.monotonic()
        self.area.hide()                       # the frame must not appear in the snip
        self.overlay.set_excluded(False)       # the translation should
        QTimer.singleShot(120, lambda: winapi.send_snip_keys(kind))

    def _check_snip_done(self) -> bool:
        """True while the snipping tool is still open."""
        elapsed = time.monotonic() - self.snip_started
        if elapsed < 1.0 or (winapi.foreground_process_name() in winapi.SNIP_PROCESSES and elapsed < 90):
            return True
        log.info("Snip finished: live mode resumed")
        self.snip_started = None
        self.overlay.set_excluded(True)
        self.scene = None
        self.area.show()
        return False

    # --- loop
    @staticmethod
    def _gray(img):
        return cv2.cvtColor(img, cv2.COLOR_BGRA2GRAY)

    @staticmethod
    def _thumb(gray):
        return cv2.resize(gray, (64, 24), interpolation=cv2.INTER_AREA).astype(np.int16)

    def _scene_changed(self, gray) -> bool:
        """Did the screen content inside the last capture change?
        Checks the whole image (high threshold, for animated backgrounds) and every text line."""
        sc = self.scene
        if float(np.abs(self._thumb(gray) - sc["thumb"]).mean()) > 7.0:
            return True
        for (x, y, w, h), ref in sc["line_crops"]:
            crop = gray[y:y + h, x:x + w].astype(np.int16)
            if crop.shape == ref.shape and float(np.abs(crop - ref).mean()) > 14.0:
                return True
        return False

    def _make_scene(self, img, cap, lines):
        gray = self._gray(img)
        crops = []
        for ln in lines:
            x, y = ln.x - cap[0], ln.y - cap[1]
            x0, y0 = max(0, x), max(0, y)
            x1, y1 = min(gray.shape[1], x + ln.w), min(gray.shape[0], y + ln.h)
            if x1 - x0 > 2 and y1 - y0 > 2:
                crops.append(((x0, y0, x1 - x0, y1 - y0), gray[y0:y1, x0:x1].astype(np.int16)))
        return {"cap": cap, "img": img, "lines": lines, "thumb": self._thumb(gray), "line_crops": crops}

    @staticmethod
    def _inside(area, cap, inset: int = 4) -> bool:
        inset = max(inset, int(area[3] * 0.25), 20)   # margin: a line cut by the capture edge was misread
        ax, ay, aw, ah = area
        cx, cy, cw, ch = cap
        return ax >= cx + inset and ay >= cy + inset and ax + aw <= cx + cw - inset and ay + ah <= cy + ch - inset

    def _live_tick(self):
        if not self.live or self.live_inflight:
            return
        if self.snip_started is not None and self._check_snip_done():
            return
        now = time.monotonic()
        if now - self.live_last < LIVE_FAST_INTERVAL:
            return
        self.live_last = now
        area = self._area_rect()
        safe = self._capture_safe()
        sc = self.scene
        if safe and sc is not None and self._inside(area, sc.get("roi", sc["cap"])):
            try:
                gray = self._gray(capture.grab(*sc["cap"]))
            except Exception:
                log.exception("Screen capture failed (live)")
                return
            if not self._scene_changed(gray):
                if area == self.live_last_area:
                    return                     # nothing changed: nothing to do
                self._submit_live("reuse", area, sc["img"], sc["cap"], sc["lines"])
                return
        # wait in proportion to how long a pass takes: a fast PC reacts sooner, a slow one is not flooded
        interval = min(LIVE_INTERVAL, max(LIVE_MIN_INTERVAL, 1.3 * self.live_pass_s))
        if now - self.live_last_full < interval:
            return
        self.live_last_full = now
        if safe:
            self._live_full_capture(area, restore=False)
        else:  # old Windows: hide our windows for an instant so we never read ourselves
            self.live_inflight = True
            self.area.hide()
            self.overlay.hide()
            QTimer.singleShot(45, lambda: self._live_full_capture(area, restore=True))

    def _live_full_capture(self, area, restore: bool):
        self.live_inflight = False
        if not self.live:
            return
        cap = pipeline.expanded_rect(area)
        try:
            img = capture.grab(*cap)
        except Exception:
            log.exception("Screen capture failed (live)")
            img = None
        if restore:
            self.area.show()
            if self.overlay.items:
                self.overlay.show()
        if img is not None:
            self._submit_live("full", area, img, cap, None)

    def _log_live(self, warning):
        """Writes translation problems (once per change) and a timing summary every 30 s."""
        text = "" if warning is None else f"{getattr(warning, 'kind', type(warning).__name__)}: {warning}"
        if text != self.live_warning_logged:
            if text:
                log.warning("Live translation problem: %s", text)
            elif self.live_warning_logged:
                log.info("Live translation working again")
            self.live_warning_logged = text
        now = time.monotonic()
        if now - self.timing_last_log >= 30:
            self.timing_last_log = now
            t = pipeline.TIMINGS
            if t["ocr"] or t["translate"]:
                from gocr import translate as tl

                def avg(v):
                    return f"{sum(v) / len(v):.0f} ms x{len(v)}" if v else "-"
                log.info("Live timing: OCR %s, translation %s (%s)", avg(t["ocr"]), avg(t["translate"]),
                         tl.last["engine"] or "-")
                self._refresh_device_info()
                t["ocr"].clear()
                t["translate"].clear()

    def _submit_live(self, kind, area, img, cap, lines):
        jid = self.job
        self.live_inflight = True
        self.live_submit_t = time.monotonic()
        prev = list(self.shown_blocks)
        if kind == "full":
            fut = self.executor.submit(pipeline.live_full, img, cap, area, self._opts(), self.cache, prev)
        else:
            fut = self.executor.submit(pipeline.live_reuse, lines, img, cap, area, self._opts(), self.cache, prev)
        fut.add_done_callback(lambda f, j=jid, a=area, k=kind, i=img, c=cap: self.live_ready.emit(j, f, (a, k, i, c)))

    def on_live_result(self, jid: int, fut, meta):
        area, kind, img, cap = meta
        self.live_inflight = False
        if kind == "full":   # moving average of how long a full pass takes
            took = time.monotonic() - getattr(self, "live_submit_t", time.monotonic())
            self.live_pass_s = 0.7 * self.live_pass_s + 0.3 * took
        if jid != self.job or not self.live:
            return
        try:
            blocks, warning, lines = fut.result()
        except concurrent.futures.CancelledError:
            return
        except OcrError as exc:
            log.warning("Live OCR: %s", exc)
            self.area.set_label(tr("area.ocr_error"))
            return
        except Exception:
            log.exception("OCR error (live)")
            return
        if kind == "full":
            self.scene = self._make_scene(img, cap, lines)
            self.scene["roi"] = pipeline.read_region(area, cap)   # only these lines were read
        self.live_last_area = area
        blocks = [b for b in blocks if b.translation]
        sig = [(b.translation, b.x // 6, b.y // 6, b.w // 6, b.h // 6) for b in blocks]
        old = [(b.translation, b.x // 6, b.y // 6, b.w // 6, b.h // 6) for b in self.shown_blocks]
        if blocks and sig != old:
            self.overlay.show_blocks(blocks, area, 0, interactive=False)
            if self.settings["history_enabled"]:
                self.history.add_blocks(blocks)
        elif not blocks and self.overlay.isVisible():
            self.overlay.hide()
            self.overlay.items = []
        if blocks or not self.shown_blocks or sig != old:
            self.shown_blocks = blocks
        self.overlay.set_view(self._area_rect())
        self._log_live(warning)
        from gocr import translate as tl
        if warning is None and tl.last["note"] == "downloading" and self.settings["translator"] == "offline":
            self.area.set_label(tr("area.live_downloading", pct=int(self.mt_state["progress"] * 100)))
        elif warning is None:
            self.area.set_label(tr("area.live"))
        elif getattr(warning, "kind", "") == "rate":
            self.area.set_label(tr("area.live_rate"))
        elif getattr(warning, "kind", "") == "offline":
            self.area.set_label(tr("area.live_offline"))
        else:
            self.area.set_label(tr("area.live_error"))


# --------------------------------------------------------------------------- single instance
def _single_instance() -> QLocalServer | None:
    name = f"{APP_NAME}-{getpass.getuser()}"
    sock = QLocalSocket()
    sock.connectToServer(name)
    if sock.waitForConnected(300):
        sock.write(b"show")
        sock.flush()
        sock.waitForBytesWritten(300)
        sock.disconnectFromServer()
        return None
    QLocalServer.removeServer(name)
    server = QLocalServer()
    server.listen(name)
    return server


def main() -> int:
    setup_logging()
    log.info("GOCR %s starting (Python %s)", VERSION, sys.version.split()[0])
    if winapi.IS_WIN:
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Sairock.GOCR")
            # the installer uses this mutex to detect a running GOCR
            global _APP_MUTEX
            _APP_MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, "GOCR_AppMutex")
        except Exception:
            pass

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_TITLE)
    app.setQuitOnLastWindowClosed(False)

    server = _single_instance()
    if server is None:
        log.info("GOCR was already running; showing the existing window")
        return 0

    settings = Settings()
    start_hidden = ("--minimized" in sys.argv) or (bool(settings["start_minimized"]) and not settings.is_first_run)
    if settings.is_first_run:
        settings.save()
    if not QSystemTrayIcon.isSystemTrayAvailable():
        start_hidden = False

    ctrl = Controller(app, settings, start_hidden)

    def on_connection():
        conn = server.nextPendingConnection()
        if conn:
            conn.readyRead.connect(lambda: (conn.readAll(), ctrl.window.show_and_raise()))
    server.newConnection.connect(on_connection)

    code = app.exec()
    ctrl.hook.stop()
    return code
