"""Is there a newer WeatherPi Companion? (D29)

Asks GitHub for the latest published release (the same ``releases/latest`` the flasher uses;
drafts and pre-releases aren't "latest") and compares its tag (``v0.2.2``) with
``__version__``. Only the version is compared: nothing is downloaded or installed here. The
owner downloads the installer from the release page and runs it over the old version (Inno
Setup upgrades in place and keeps the app data folder).

The request carries no personal data: only the ``User-Agent: WeatherPi-Companion`` header.
Nothing here imports Qt.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import httpx

from . import RELEASES_URL, __version__
from .host.flash_image import LATEST_RELEASE_URL

INSTALLER_RE = re.compile(r"^WeatherPi-Companion-Setup-.*\.exe$", re.IGNORECASE)
_VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)")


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


def parse_version(text: str) -> tuple[int, ...] | None:
    """``v0.2.10`` -> ``(0, 2, 10)``; trailing zeros don't matter (``1.0`` == ``1``)."""
    m = _VERSION_RE.match((text or "").strip())
    if not m:
        return None
    parts = [int(p) for p in m.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def parse_latest(data: dict, current: str = __version__) -> UpdateInfo:
    """An :class:`UpdateInfo` from a GitHub ``releases/latest`` JSON answer."""
    tag = str(data.get("tag_name") or "")
    if parse_version(tag) is None:
        raise UpdateCheckError(f"latest release has no version tag: {tag!r}")
    installer = next((a.get("browser_download_url") for a in data.get("assets") or []
                      if INSTALLER_RE.match(str(a.get("name") or ""))), None)
    return UpdateInfo(current=current, latest=tag.lstrip("v"),
                      url=str(data.get("html_url") or RELEASES_URL),
                      installer_url=installer, published_at=data.get("published_at"))


def check_for_update(current: str = __version__, client: httpx.Client | None = None,
                     url: str = LATEST_RELEASE_URL) -> UpdateInfo:
    """Ask GitHub for the latest release. Raises :class:`UpdateCheckError` on any failure."""
    c = client or httpx.Client(timeout=httpx.Timeout(15.0, connect=10.0),
                               headers={"User-Agent": "WeatherPi-Companion",
                                        "Accept": "application/vnd.github+json"},
                               follow_redirects=True)
    try:
        r = c.get(url)
        if r.status_code == 404:  # no published release yet
            raise UpdateCheckError("no published release")
        r.raise_for_status()
        data = r.json()
    except httpx.HTTPError as exc:
        raise UpdateCheckError(f"couldn't reach GitHub: {exc}") from exc
    except ValueError as exc:
        raise UpdateCheckError(f"GitHub's answer isn't JSON: {exc}") from exc
    finally:
        if client is None:
            c.close()
    if not isinstance(data, dict):
        raise UpdateCheckError("GitHub's answer isn't a release")
    return parse_latest(data, current)
