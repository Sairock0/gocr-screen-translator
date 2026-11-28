"""User glossary: terms that must not be translated, or that always translate the same way.

Before translating, each term is replaced by a placeholder ("XX0", "XX1"...) that both
translators copy unchanged; afterwards the placeholder becomes the chosen text. Terms are
matched as whole words, ignoring case, longest first.
"""
from __future__ import annotations

import re

_PLACEHOLDER = re.compile(r"\bXX(\d+)\b", re.IGNORECASE)


def clean_entries(entries) -> list[tuple[str, str]]:
    """Valid [original, translation] pairs (empty translation = keep the original)."""
    out, seen = [], set()
    for item in entries or []:
        try:
            src, dst = str(item[0]).strip(), str(item[1]).strip()
        except (IndexError, TypeError):
            continue
        if src and src.lower() not in seen:
            seen.add(src.lower())
            out.append((src, dst))
    return out


def _pattern(entries: list[tuple[str, str]]):
    terms = sorted((src for src, _ in entries), key=len, reverse=True)
    if not terms:
        return None
    return re.compile(r"(?<!\w)(" + "|".join(re.escape(t) for t in terms) + r")(?!\w)", re.IGNORECASE)


def protect(texts: list[str], entries) -> tuple[list[str], list[list[str]]]:
    """Replaces glossary terms with placeholders. Returns the new texts and, for each text,
    what every placeholder must become."""
    entries = clean_entries(entries)
    pattern = _pattern(entries)
    if pattern is None:
        return list(texts), [[] for _ in texts]
    wanted = {src.lower(): (dst or src) for src, dst in entries}
    out, maps = [], []
    for text in texts:
        repl: list[str] = []

        def sub(m):
            found = m.group(0)
            value = wanted[found.lower()]
            if found.isupper() and len(found) > 1:
                value = value.upper()            # MENU TEXT stays in capitals
            repl.append(value)
            return f"XX{len(repl) - 1}"
        out.append(pattern.sub(sub, text))
        maps.append(repl)
    return out, maps


def restore(translations: list[str], maps: list[list[str]]) -> list[str]:
    out = []
    for text, repl in zip(translations, maps):
        if repl:
            text = _PLACEHOLDER.sub(lambda m: repl[int(m.group(1))] if int(m.group(1)) < len(repl) else m.group(0), text)
        out.append(text)
    return out
