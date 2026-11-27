"""Short links for alert messages.

The alert pollers call :func:`shorten` right before sending. It picks a short
code, asks the Worker whether that code is already in use, then POSTs the pair
to Cloudflare KV, which serves ``<base>/q/<code>`` (or ``/f/``).

Codes are deterministic (a hash of the source URL), so re-sending the same
alert reuses the same link. Four base36 characters give 1.68M codes; if a code
is already taken by a different target, the hash is salted and retried, so a
collision can never overwrite another alert's link.

Shortening is strictly best-effort: if anything is misconfigured or the Worker
is unreachable, the full URL is returned unchanged so alerts never fail because
of the link.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request

__all__ = ["shorten", "slugify", "short_code"]

_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"
_CODE_LENGTH = 4
_MAX_ATTEMPTS = 5
_USER_AGENT = "meshmonitor-alert/1.0"
_UNSAFE = re.compile(r"[^a-z0-9]+")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Surface 3xx instead of following it, so we can read Location."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def slugify(value: str, limit: int = 48) -> str:
    """Lowercase, dash-separated, URL/key safe. Empty string if nothing usable."""
    slug = _UNSAFE.sub("-", (value or "").strip().lower()).strip("-")
    return slug[:limit].strip("-")


def short_code(value: str, length: int = _CODE_LENGTH) -> str:
    """Deterministic base36 code derived from ``value``."""
    digest = hashlib.sha256((value or "").encode("utf-8")).digest()
    number = int.from_bytes(digest[:8], "big")
    out = []
    for _ in range(length):
        number, rem = divmod(number, 36)
        out.append(_ALPHABET[rem])
    return "".join(out)


def _existing_target(base: str, kind: str, code: str):
    """None if the code is free, the target URL if taken, "" if unknown."""
    request = urllib.request.Request(
        f"{base}/{kind}/{code}",
        headers={"User-Agent": _USER_AGENT, "Accept": "text/plain"},
    )
    try:
        _OPENER.open(request, timeout=10).close()
        return ""  # 200: unexpected, treat as taken
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        if exc.code in (301, 302, 303, 307, 308):
            return exc.headers.get("Location") or ""
        return ""
    except (urllib.error.URLError, OSError):
        return None  # can't tell; assume free


def shorten(kind: str, seed: str, target: str, log=None) -> str:
    """Return a short URL for ``target``, or ``target`` itself on any problem.

    ``kind`` is ``"q"`` (quake) or ``"f"`` (fire); ``seed`` is what the code is
    derived from (e.g. the event id or the source URL).
    """
    base = (os.environ.get("SHORT_BASE") or "").rstrip("/")
    token = os.environ.get("SHORT_API_TOKEN") or ""
    if not (base and token and seed and target):
        return target

    code = ""
    for attempt in range(_MAX_ATTEMPTS):
        candidate = short_code(seed if attempt == 0 else f"{seed}#{attempt}")
        current = _existing_target(base, kind, candidate)
        if current is None or current.rstrip("/") == target.rstrip("/"):
            code = candidate
            break
    if not code:
        if log:
            log("no free short code; using full URL")
        return target

    payload = json.dumps({"key": f"{kind}:{code}", "url": target}).encode("utf-8")
    request = urllib.request.Request(
        f"{base}/api/link",
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8") or "{}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        if log:
            log(f"short link unavailable ({exc}); using full URL")
        return target

    short = data.get("short")
    if not short:
        if log:
            log("short link not confirmed; using full URL")
        return target
    if log:
        log(f"short link {short}")
    return short
