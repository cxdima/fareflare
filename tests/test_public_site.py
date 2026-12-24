"""Public discovery must work before JavaScript without exposing private routes."""

import json
import re
import xml.etree.ElementTree as ET
from html import unescape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fareflare.contracts import CHECK_INTERVAL_SECONDS, RETRY_SECONDS
from fareflare.portal import create_portal
from fareflare.product_config import ProductConfig
from fareflare.service import MonitoringService
from fareflare.site_content import content_document, public_pages, render_document
from fareflare.sources import GOOGLE


@pytest.fixture
def public_site(store, clock, tmp_path):
    (tmp_path / "index.html").write_text("""<!doctype html><html lang="en"><head>
        <meta charset="utf-8"><title>Build placeholder</title><meta name="description" content="placeholder">
        <link rel="canonical" href="https://wrong.example/"><link rel="stylesheet" href="/styles-ABC12345.css">
        </head><body><app-root></app-root><script src="/main-ABC12345.js" type="module"></script></body></html>""")
    for name in ("main-ABC12345.js", "chunk-ABC12345.js", "styles-ABC12345.css", "favicon.svg"):
        (tmp_path / name).write_text("/* fixture */")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "fareflare-mark.png").write_bytes(b"image")
    (tmp_path / "assets" / "plane.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
    (tmp_path / "media").mkdir()
    (tmp_path / "media" / "font-ABC12345.woff2").write_bytes(b"font")
    (tmp_path / "favicon.ico").write_bytes(b"\x00\x00\x01\x00")
    (tmp_path / "site.webmanifest").write_text('{"name": "Fareflare"}')
    (tmp_path / ".env").write_text("DO_NOT_SERVE=private")
    (tmp_path / "main-ABC12345.js.map").write_text("private sources")
    (tmp_path / "secret.json").write_text('{"secret":"private"}')
    outside = tmp_path.parent / "private-ABC12345.js"
    outside.write_text("private")
    (tmp_path / "symlink-ABC12345.js").symlink_to(outside)
    config = ProductConfig(public_url="https://preview.example.com", search_enabled=True)
    service = MonitoringService(store, lambda: clock[0])
    app = create_portal(service, config, static_dir=tmp_path)
    with TestClient(app, base_url=config.public_url) as client:
        yield client, config


def json_ld(html):
    return json.loads(
        re.search(r'<script type="application/ld\+json" nonce="[^"]+">(.*?)</script>', html, re.S)[
            1
        ]
    )


def test_public_pages_have_crawlable_content_and_matching_metadata(public_site):
    client, config = public_site
    document = client.get("/site-content.json").json()
    assert len(document["pages"]) == 10
    for page in document["pages"]:
        for section in page["sections"]:
            assert all(isinstance(section[key], list) for key in ("paragraphs", "bullets", "links"))
        response = client.get(page["path"])
        assert response.status_code == 200
        assert "<h1>" + page["headline"] + "</h1>" in unescape(response.text)
        assert page["intro"] in unescape(response.text)
        assert (
            '<link rel="canonical" href="' + config.public_url + page["path"] + '">'
            in response.text
        )
        assert (
            '<meta property="og:url" content="' + config.public_url + page["path"] + '">'
            in response.text
        )
        assert '<meta name="robots" content="index, follow">' in response.text
        assert "wrong.example" not in response.text and "Build placeholder" not in response.text
        assert response.text.count("<title>") == 1
        assert response.text.count('name="description"') == 1
        assert 'style="' not in response.text and "onclick=" not in response.text
        data = json_ld(response.text)
        assert data["@context"] == "https://schema.org"
        assert not any(
            "aggregateRating" in entity or "review" in entity for entity in data["@graph"]
        )
        if page["kind"] == "guide":
            article = next(entity for entity in data["@graph"] if entity["@type"] == "BlogPosting")
            assert article["headline"] == page["headline"]
            assert article["datePublished"] == page["published"]
            assert "By Fareflare" in response.text
            assert response.text.count("<p>") >= 8


def test_nonce_is_random_per_document_and_shared_with_angular_and_jsonld(public_site):
    client, _ = public_site
    first, second = client.get("/"), client.get("/")
    first_nonce = re.search(r'ngCspNonce="([^"]+)"', first.text)[1]
    second_nonce = re.search(r'ngCspNonce="([^"]+)"', second.text)[1]
    assert first_nonce != second_nonce and len(first_nonce) >= 32
    policy = first.headers["content-security-policy"]
    assert "'nonce-" + first_nonce + "'" in policy
    assert 'nonce="' + first_nonce + '"' in first.text
    assert "unsafe-inline" not in policy and "unsafe-eval" not in policy
    assert "style-src-attr 'none'" in policy and "object-src 'none'" in policy
    assert first.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "path",
    [
        "/app",
        "/login",
        "/register",
        "/recover",
        "/?invite=do-not-echo-token",
        "/?authorize=do-not-echo-token",
    ],
)
def test_private_pages_and_auth_queries_are_not_indexable(public_site, path):
    client, _ = public_site
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["x-robots-tag"] == "noindex, nofollow"
    assert '<meta name="robots" content="noindex, nofollow">' in response.text
    assert "application/ld+json" not in response.text
    assert "do-not-echo-token" not in response.text
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "path",
    [
        "/missing",
        "/guides/not-a-guide",
        "/app/missing",
        "/app/settings",
        "/authorize",
        "/.env",
        "/secret.json",
        "/main-ABC12345.js.map",
        "/symlink-ABC12345.js",
        "/assets/../../.env",
    ],
)
def test_unknown_routes_and_nonpublic_files_return_real_404(public_site, path):
    client, _ = public_site
    response = client.get(path)
    assert response.status_code == 404
    assert response.headers["x-robots-tag"] == "noindex, nofollow"
    assert "DO_NOT_SERVE" not in response.text and "private sources" not in response.text


def test_sitemap_and_feed_only_list_real_public_pages(public_site):
    client, config = public_site
    site_map = client.get("/sitemap.xml")
    assert "application/xml" in site_map.headers["content-type"]
    root = ET.fromstring(site_map.text)
    locations = [node.text for node in root.findall("{*}url/{*}loc")]
    assert set(locations) == {config.public_url + page.path for page in public_pages(config)}
    assert not any("/app" in url or "invite=" in url for url in locations)
    assert "Sitemap: " + config.public_url + "/sitemap.xml" in client.get("/robots.txt").text
    rss = client.get("/feed.xml")
    assert "application/rss+xml" in rss.headers["content-type"]
    items = ET.fromstring(rss.text).findall("channel/item")
    assert len(items) == 3
    assert all(item.findtext("link").startswith(config.public_url + "/guides/") for item in items)


def test_llms_txt_and_security_txt(public_site, clock):
    client, config = public_site
    summary = client.get("/llms.txt")
    assert summary.headers["content-type"].startswith("text/markdown")
    assert summary.text.startswith("# Fareflare\n\n> ")
    for page in public_pages(config):
        if page.path != "/":
            assert f"]({config.public_url}{page.path})" in summary.text
    assert "/app" not in summary.text and "invite" not in summary.text
    contact = client.get("/.well-known/security.txt")
    assert contact.headers["content-type"].startswith("text/plain")
    fields = dict(line.split(": ", 1) for line in contact.text.strip().splitlines())
    assert fields["Contact"].startswith("https://github.com/") and "@" not in contact.text
    assert fields["Canonical"] == config.public_url + "/.well-known/security.txt"
    # RFC 9116: always in the future, and less than a year away.
    from datetime import datetime

    expires = datetime.fromisoformat(fields["Expires"].replace("Z", "+00:00")).timestamp()
    assert clock[0] + 150 * 86400 < expires < clock[0] + 365 * 86400


def test_static_cache_matches_asset_names_and_does_not_capture_api(public_site):
    client, _ = public_site
    for path in (
        "/main-ABC12345.js",
        "/chunk-ABC12345.js",
        "/styles-ABC12345.css",
        "/media/font-ABC12345.woff2",
    ):
        response = client.get(path)
        assert response.status_code == 200 and "immutable" in response.headers["cache-control"]
    assert (
        client.get("/assets/fareflare-mark.png").headers["cache-control"] == "public, max-age=3600"
    )
    assert client.get("/favicon.svg").status_code == 200
    assert client.get("/favicon.ico").headers["content-type"] == "image/x-icon"
    assert client.get("/site.webmanifest").headers["content-type"] == "application/manifest+json"
    assert client.get("/v1/account").status_code == 401
    assert client.get("/v1/config").json()["product_name"] == "Fareflare"
    assert client.head("/about").status_code == 200 and not client.head("/about").content
    assert client.get("/docs").status_code == 200


def test_artwork_and_fonts_carry_their_type_without_a_system_type_table(public_site, monkeypatch):
    # The Lambda image's Python knows neither WebP nor WOFF; the portal must say so itself.
    monkeypatch.setattr("starlette.responses.guess_type", lambda _path: (None, None))
    client, _ = public_site
    for path, kind in (
        ("/assets/plane.webp", "image/webp"),
        ("/media/font-ABC12345.woff2", "font/woff2"),
    ):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["content-type"] == kind


def test_every_page_states_the_schedule_the_service_keeps():
    interval, retry = CHECK_INTERVAL_SECONDS // 60, RETRY_SECONDS // 60
    slower = GOOGLE.interval_seconds // 60
    # Pages written by hand take the numbers from the content document, or leave them out.
    for page in (Path(__file__).parents[1] / "web/src/app/public").glob("*.html"):
        assert not re.search(r"\d+[- ]minute", page.read_text()), page.name
    for config in (ProductConfig(), ProductConfig(min_interval_seconds=1800)):
        assert content_document(config)["sources"] == config.public()["sources"]
    guides = json.dumps(content_document(ProductConfig.from_env({})))
    assert f"minimum requested interval of {interval} minutes" in guides
    assert guides.count(f"tried again {retry} minutes later") == 4 and "backoff" not in guides
    assert guides.count(f"one of the flights it prices there every {retry} minutes") == 4
    assert (
        guides.count(
            f"A flight priced on Google Flights is checked no more often than every {slower} min"
        )
        == 4
    )
    assert guides.count("Accounts take turns") == 4


@pytest.mark.parametrize("searches", [False, True])
def test_route_searches_are_named_only_where_they_are_on(store, clock, tmp_path, searches):
    (tmp_path / "index.html").write_text(
        "<html><head></head><body><app-root></app-root></body></html>"
    )
    config = ProductConfig(public_url="https://preview.example.com", search_enabled=searches)
    app = create_portal(MonitoringService(store, lambda: clock[0]), config, static_dir=tmp_path)
    with TestClient(app, base_url=config.public_url) as client:
        checks = client.get("/v1/status").json()["components"][1]
        named = [
            client.get("/v1/config").json()["sources"][1]["flights"],
            checks["sources"][1]["flights"],
            client.get("/site-content.json").json()["sources"][1]["flights"],
        ]
        guide = unescape(client.get("/guides/choosing-a-flight-link").text)
    kinds = ["round trips", "links with bags", "other currencies"]
    assert named == [GOOGLE.flights(searches=searches)] * 3
    assert all(kind in named[0] for kind in kinds)
    assert ("route searches" in named[0]) is searches
    assert f"({named[0]})" in guide and ("Route searches are off here" in guide) is not searches


def test_content_tracks_config_and_never_executes_brand_text():
    config = ProductConfig(
        public_url="https://preview.example.com",
        product_name="</script><img src=x onerror=alert(1)>",
        min_interval_seconds=900,
        monitor_limit=4,
        registration_mode="open",
    )
    doc = content_document(config)
    text = str(doc)
    assert "minimum requested interval of 15 minutes" in text
    assert "4 monitors" in text and "free and open" in text
    assert "Route searches are off here" in text
    shell = "<html><head></head><body><app-root></app-root></body></html>"
    result = render_document(shell, public_pages(config)[0], config, "safe-nonce")
    assert "</script><img" not in result
    assert r"\u003c/script\u003e" in result
    assert json_ld(result)["@graph"][0]["name"] == config.product_name
