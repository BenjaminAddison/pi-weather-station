"""D29: checking GitHub for a newer WeatherPi Companion (core, no Qt)."""

from __future__ import annotations

import httpx
import pytest

from weatherpi_companion import RELEASES_URL
from weatherpi_companion.updates import (
    UpdateCheckError,
    UpdateInfo,
    check_for_update,
    parse_latest,
    parse_version,
)

RELEASE = {
    "tag_name": "v0.2.2",
    "html_url": "https://github.com/example/pi-weather-station/releases/tag/v0.2.2",
    "published_at": "2026-12-07T08:00:00Z",
    "assets": [
        {"name": "weatherpi-2026.12.01-1.img.xz", "browser_download_url": "https://x/img"},
        {"name": "WeatherPi-Companion-Setup-0.2.2.exe", "browser_download_url": "https://x/exe"},
        {"name": "WeatherPi-Companion-Setup-0.2.2.exe.sha256",
         "browser_download_url": "https://x/sha"},
    ],
}


def client_for(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("text, expected", [
    ("0.2.1", (0, 2, 1)),
    ("v0.2.10", (0, 2, 10)),
    ("1.0", (1,)),
    ("1.0.0", (1,)),
    ("v2.0.0-rc1", (2,)),
    ("", None),
    ("latest", None),
])
def test_parse_version(text, expected):
    assert parse_version(text) == expected


@pytest.mark.parametrize("current, latest, available", [
    ("0.2.1", "0.2.2", True),
    ("0.2.1", "0.10.0", True),  # numeric, not string, order
    ("0.2.1", "0.2.1", False),
    ("0.2.2", "0.2.1", False),  # running a newer dev build
    ("0.2", "0.2.0", False),
    ("dev", "0.2.2", False),
])
def test_available(current, latest, available):
    assert UpdateInfo(current, latest, RELEASES_URL).available is available


def test_parse_latest_finds_the_installer():
    info = parse_latest(RELEASE, current="0.2.1")
    assert info.latest == "0.2.2" and info.available
    assert info.url == RELEASE["html_url"] and info.installer_url == "https://x/exe"
    assert info.published_at == "2026-12-07T08:00:00Z"


def test_parse_latest_without_installer_or_page():
    info = parse_latest({"tag_name": "v0.3.0"}, current="0.2.1")
    assert info.installer_url is None and info.url == RELEASES_URL


def test_parse_latest_rejects_a_tag_without_a_version():
    with pytest.raises(UpdateCheckError):
        parse_latest({"tag_name": "debug"})


def test_check_for_update_asks_github_without_personal_data():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=[RELEASE])

    info = check_for_update("0.2.1", client=client_for(handler))
    assert info.available and info.latest == "0.2.2"
    # D33: the release list, not releases/latest (which may be a pi-v* station update)
    assert seen[0].url.path.endswith("/releases") and seen[0].method == "GET"
    assert set(seen[0].headers) & {"cookie", "authorization"} == set()


def test_check_for_update_up_to_date():
    info = check_for_update("0.2.2", client=client_for(lambda r: httpx.Response(200,
                                                                               json=[RELEASE])))
    assert not info.available


@pytest.mark.parametrize("handler", [
    lambda r: httpx.Response(404, json={"message": "Not Found"}),
    lambda r: httpx.Response(403, json={"message": "API rate limit exceeded"}),
    lambda r: httpx.Response(200, text="<html>"),
    lambda r: httpx.Response(200, json=["not", "a", "release"]),
    lambda r: httpx.Response(200, json=RELEASE),  # one release, not a list
    lambda r: httpx.Response(200, json=[]),  # nothing published yet
])
def test_check_for_update_errors(handler):
    with pytest.raises(UpdateCheckError):
        check_for_update("0.2.1", client=client_for(handler))


def test_check_for_update_offline():
    def refuse(req):
        raise httpx.ConnectError("no internet", request=req)

    with pytest.raises(UpdateCheckError):
        check_for_update("0.2.1", client=client_for(refuse))


def test_check_for_update_takes_the_highest_v_tag():
    def rel(tag, **extra):
        return {**RELEASE, "tag_name": tag, "html_url": f"https://x/{tag}", **extra}

    releases = [rel("pi-v2.1.0"), rel("v0.4.0", draft=True), rel("v0.3.1", prerelease=True),
                rel("v0.2.10"), rel("v0.3.0"), rel("weatherpi-image-1")]
    info = check_for_update("0.2.2", client=client_for(lambda r: httpx.Response(200,
                                                                               json=releases)))
    assert info.latest == "0.3.0" and info.url == "https://x/v0.3.0" and info.available


def test_only_pi_releases_means_no_app_update():
    releases = [{**RELEASE, "tag_name": "pi-v2.1.0"}]
    with pytest.raises(UpdateCheckError):
        check_for_update("0.2.2", client=client_for(lambda r: httpx.Response(200,
                                                                            json=releases)))
