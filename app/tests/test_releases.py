"""D33: releases are picked by tag prefix (v* app, pi-v* station), never GitHub's "latest"."""

from __future__ import annotations

import httpx
import pytest

from weatherpi_companion.releases import (
    APP_TAG_PREFIX,
    PI_TAG_PREFIX,
    ReleaseListError,
    candidates,
    fetch_releases,
    parse_version,
    tag_version,
)


def rel(tag, **extra):
    return {"tag_name": tag, "published_at": "2026-12-01T00:00:00Z", **extra}


def test_tag_version_needs_the_prefix_at_the_start():
    assert tag_version("v0.3.0", "v") == (0, 3)
    assert tag_version("pi-v2.1.0", "pi-v") == (2, 1)
    assert tag_version("pi-v2.1.0", "v") is None  # "v" must start the tag
    assert tag_version("v0.3.0", "pi-v") is None
    assert tag_version("weatherpi-image-1", "v") is None
    assert tag_version("vnext", "v") is None


def test_parse_version_is_numeric():
    assert parse_version("v0.2.10") > parse_version("0.2.9")
    assert parse_version("1.0") == parse_version("1")
    assert parse_version("") is None


def test_candidates_highest_published_first():
    releases = [rel("pi-v2.2.0"), rel("v0.4.0", draft=True), rel("v0.3.1", prerelease=True),
                rel("v0.2.10"), rel("v0.3.0"), rel("pi-v2.1.0"), "junk", rel("v0.2.9")]
    assert [r["tag_name"] for r in candidates(releases, APP_TAG_PREFIX)] == [
        "v0.3.0", "v0.2.10", "v0.2.9"]
    assert [r["tag_name"] for r in candidates(releases, PI_TAG_PREFIX)] == [
        "pi-v2.2.0", "pi-v2.1.0"]


def test_candidates_same_version_newest_published_first():
    a = rel("v1.0", published_at="2026-01-01T00:00:00Z", name="a")
    b = rel("v1.0.0", published_at="2026-02-01T00:00:00Z", name="b")
    assert [r["name"] for r in candidates([a, b], "v")] == ["b", "a"]


def client_for(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_fetch_releases_asks_for_the_list():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json=[rel("v1")])

    assert fetch_releases(client_for(handler)) == [rel("v1")]
    assert seen[0].url.path.endswith("/releases") and seen[0].url.params["per_page"] == "100"


@pytest.mark.parametrize(("response", "code"), [
    (httpx.Response(500), "http"),
    (httpx.Response(200, text="<html>"), "bad"),
    (httpx.Response(200, json={"tag_name": "v1"}), "bad"),
])
def test_fetch_releases_errors(response, code):
    with pytest.raises(ReleaseListError) as e:
        fetch_releases(client_for(lambda req: response))
    assert e.value.code == code


def test_fetch_releases_404_and_offline():
    assert fetch_releases(client_for(lambda req: httpx.Response(404))) == []

    def refuse(req):
        raise httpx.ConnectError("no internet", request=req)

    with pytest.raises(ReleaseListError) as e:
        fetch_releases(client_for(refuse))
    assert e.value.code == "offline"
