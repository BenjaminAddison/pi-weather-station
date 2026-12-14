"""Which GitHub release to use, picked by tag prefix (D33), never by GitHub's "latest".

The repository publishes two kinds of release: the app (``v0.3.0``, with the installer and the
SD card image) and the Pi software update package (``pi-v2.1.0``, D32). GitHub's
``releases/latest`` is whichever was marked latest, so it can't tell them apart. Everything in
the app that looks for a release asks for the list instead and takes, for one tag prefix, the
**highest version** that is published (no drafts, no pre-releases).

Older apps (0.2.x) still read ``releases/latest``, so ``pi-v*`` releases are always published
with ``--latest=false`` (docs/updating-from-the-sd-card.md, "Releasing"). Nothing here imports Qt.
"""

from __future__ import annotations

import re

import httpx

from . import GITHUB_REPO

#: newest first, one page (GitHub's maximum, 100, is plenty for this repository)
RELEASES_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=100"
APP_TAG_PREFIX = "v"
PI_TAG_PREFIX = "pi-v"

_VERSION_RE = re.compile(r"^(\d+(?:\.\d+)*)")


class ReleaseListError(Exception):
    """GitHub couldn't be asked (``offline``) or gave an odd answer (``http``, ``bad``)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def parse_version(text: str) -> tuple[int, ...] | None:
    """``v0.2.10`` -> ``(0, 2, 10)``; trailing zeros don't matter (``1.0`` == ``1``)."""
    m = _VERSION_RE.match((text or "").strip().removeprefix("v"))
    if not m:
        return None
    parts = [int(p) for p in m.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def tag_version(tag: str, prefix: str) -> tuple[int, ...] | None:
    """The version in ``tag`` if it is ``<prefix><digits>...`` (``pi-v2.1.0``, ``v0.3.0``).

    ``v`` doesn't match ``pi-v2.1.0``: the prefix must start the tag.
    """
    tag = (tag or "").strip()
    if not tag.startswith(prefix):
        return None
    m = _VERSION_RE.match(tag[len(prefix):])
    return parse_version(m.group(1)) if m else None


def candidates(releases: list, prefix: str) -> list[dict]:
    """Published releases whose tag has ``prefix``, highest version first."""
    out = []
    for r in releases:
        if not isinstance(r, dict) or r.get("draft") or r.get("prerelease"):
            continue
        v = tag_version(str(r.get("tag_name") or ""), prefix)
        if v is not None:
            out.append((v, str(r.get("published_at") or ""), r))
    out.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [r for _v, _p, r in out]


def fetch_releases(client: httpx.Client | None = None, url: str = RELEASES_API_URL) -> list:
    """GitHub's release list (newest first). Raises :class:`ReleaseListError`."""
    c = client or httpx.Client(timeout=httpx.Timeout(15.0, connect=10.0), follow_redirects=True,
                               headers={"User-Agent": "WeatherPi-Companion"})
    try:
        r = c.get(url, headers={"Accept": "application/vnd.github+json"})
    except httpx.HTTPError as exc:
        raise ReleaseListError("offline", f"couldn't reach GitHub: {exc}") from exc
    finally:
        if client is None:
            c.close()
    if r.status_code == 404:  # no such repository (or not public)
        return []
    if r.status_code != 200:
        raise ReleaseListError("http", f"GitHub API: HTTP {r.status_code}")
    try:
        data = r.json()
    except ValueError as exc:
        raise ReleaseListError("bad", "GitHub's answer isn't JSON") from exc
    if not isinstance(data, list):
        raise ReleaseListError("bad", "GitHub's answer isn't a release list")
    return data
