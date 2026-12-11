"""Reads text aloud with the voices installed in Windows (Qt Text to Speech)."""
from __future__ import annotations

import logging

from PySide6.QtCore import QLocale

log = logging.getLogger(__name__)

_tts = None
_failed = False


def _engine():
    global _tts, _failed
    if _tts is None and not _failed:
        try:
            from PySide6.QtTextToSpeech import QTextToSpeech
            engines = QTextToSpeech.availableEngines()
            # WinRT voices sound better than the old SAPI ones when both exist
            name = "winrt" if "winrt" in engines else ("sapi" if "sapi" in engines else "")
            _tts = QTextToSpeech(name) if name else QTextToSpeech()
            log.info("Text to speech: engine %s, %d voices", name or "default", len(_tts.availableVoices()))
        except Exception as exc:  # noqa: BLE001
            _failed = True
            log.warning("Text to speech unavailable: %r", exc)
    return _tts


def available() -> bool:
    return _engine() is not None


def speak(text: str, lang: str = "") -> bool:
    """Says the text with a voice of its language when there is one. Returns False when no
    voice could be used."""
    tts = _engine()
    if tts is None or not text.strip():
        return False
    try:
        tts.stop()
        if lang:
            want = QLocale(lang).language()
            voice = next((v for v in tts.availableVoices() if v.locale().language() == want), None)
            if voice is None:
                for loc in tts.availableLocales():
                    if loc.language() == want:
                        tts.setLocale(loc)
                        voice = next(iter(tts.availableVoices()), None)
                        break
            if voice is not None:
                tts.setVoice(voice)
        tts.say(text)
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not read the text aloud: %r", exc)
        return False


def has_voice_for(lang: str) -> bool:
    tts = _engine()
    if tts is None:
        return False
    want = QLocale(lang).language()
    try:
        return any(loc.language() == want for loc in tts.availableLocales())
    except Exception:  # noqa: BLE001
        return False
