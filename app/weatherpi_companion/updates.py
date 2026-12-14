"""Is there a newer WeatherPi Companion? (D29)

Asks GitHub for its release list and takes the highest published ``v*`` release (D33:
drafts, pre-releases and the station's ``pi-v*`` releases are skipped; ``releases.py``), then
compares its tag (``v0.2.2``) with ``__version__``. Only the version is compared: nothing is
downloaded or installed here. The owner downloads the installer from the release page and
runs it over the old version (Inno Setup upgrades in place and keeps the app data folder).
Updating itself is a follow-up, not built (D29): it would need a signature check.

The request carries no personal data: only the ``User-Agent: WeatherPi-Companion`` header.
Nothing here imports Qt.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import httpx

from . import RELEASES_URL, __version__
from .releases import (
    APP_TAG_PREFIX,
    RELEASES_API_URL,
    ReleaseListError,
    candidates,
    fetch_releases,
    parse_version,
)

INSTALLER_RE = re.compile(r"^WeatherPi-Companion-Setup-.*\.exe$", re.IGNORECASE)


class UpdateCheckError(Exception):
    """The check couldn't be done (no internet, GitHub refused, odd answer)."""


@dataclass(frozen=True)
class UpdateInfo:
    current: str
    latest: str
    #: the release page (what the owner opens to download)
    url: str
    installer_url: str | None = None
    published_at: str | None = None

    @property
    def available(self) -> bool:
        cur, new = parse_version(self.current), parse_version(self.latest)
        return cur is not None and new is not None and new > cur


def parse_latest(data: dict, current: str = __version__) -> UpdateInfo:
    """An :class:`UpdateInfo` from one GitHub release (JSON)."""
    tag = str(data.get("tag_name") or "")
    if parse_version(tag) is None:
        raise UpdateCheckError(f"latest release has no version tag: {tag!r}")
    installer = next((a.get("browser_download_url") for a in data.get("assets") or []
                      if INSTALLER_RE.match(str(a.get("name") or ""))), None)
    return UpdateInfo(current=current, latest=tag.lstrip("v"),
                      url=str(data.get("html_url") or RELEASES_URL),
                      installer_url=installer, published_at=data.get("published_at"))


def check_for_update(current: str = __version__, client: httpx.Client | None = None,
                     url: str = RELEASES_API_URL) -> UpdateInfo:
    """The highest published ``v*`` release (D33; never GitHub's "latest", which may be a
    ``pi-v*`` station update). Raises :class:`UpdateCheckError` on any failure."""
    try:
        releases = fetch_releases(client, url)
    except ReleaseListError as exc:
        raise UpdateCheckError(str(exc)) from exc
    found = candidates(releases, APP_TAG_PREFIX)
    if not found:
        raise UpdateCheckError("no published app release")
    return parse_latest(found[0], current)
