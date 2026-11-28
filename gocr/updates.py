"""Checks GitHub for a newer published version (nothing is downloaded or installed)."""
from __future__ import annotations

import json
import logging
import re
import threading
import urllib.request

from gocr import VERSION

log = logging.getLogger(__name__)

API_URL = "https://api.github.com/repos/Sairock0/gocr-screen-translator/releases/latest"
RELEASES_URL = "https://github.com/Sairock0/gocr-screen-translator/releases/latest"


def parse_version(text: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", text or "")
    return tuple(int(n) for n in nums[:3]) or (0,)


def is_newer(latest: str, current: str = VERSION) -> bool:
    return parse_version(latest) > parse_version(current)


def check_async(callback) -> None:
    """callback(version_or_None, url) is called from a background thread."""
    def run():
        try:
            req = urllib.request.Request(API_URL, headers={"User-Agent": "GOCR",
                                                           "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            tag = str(data.get("tag_name", ""))
            url = str(data.get("html_url") or RELEASES_URL)
            if not url.startswith("https://github.com/"):
                url = RELEASES_URL
            newer = tag if is_newer(tag) else None
            log.info("Update check: latest %s, this is %s", tag or "?", VERSION)
            callback(newer.lstrip("vV") if newer else None, url)
        except Exception as exc:  # noqa: BLE001 - offline, rate limited...: try again another day
            log.info("Update check failed: %r", exc)
            callback(None, RELEASES_URL)
    threading.Thread(target=run, name="gocr-update-check", daemon=True).start()
