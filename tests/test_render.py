from pathlib import Path

import feedparser

from app.models import Source
from app.render import (
    all_feed_url_for,
    cdata,
    opml_url_for,
    render_combined_rss,
    render_opml,
    render_opml_flat,
    render_phone_html,
    render_rss,
    render_status_json,
    write_if_changed,
)
from app.store import Item


def _item(**kw):
    base = dict(
        source_id="src",
        guid="https://example.hu/cikk/1",
        link="https://example.hu/cikk/1",
        title="Teszt cikk <és> jel",
        author="Tunner Fruzsina",
        published_at="2026-11-13T06:00:00+00:00",
        updated_at="2026-11-14T06:00:00+00:00",
        summary="Rövid leírás",
        content_html="<p>Teljes tartalom</p><p><img src=\"https://example.hu/k.jpg\"></p>",
        image_url="https://example.hu/k.jpg",
        images=["https://example.hu/k.jpg", "https://example.hu/k2.png"],
        categories=["képzőművészet", "kiállítás"],
        first_seen="2026-11-13T06:00:00+00:00",
    )
    base.update(kw)
    return Item(**base)


def test_render_rss_lossless_fields_parse_with_feedparser():
    src = Source(id="jelenkor-x", url="https://jelenkor.net/visszhang?visszhang=kepzomuveszet", title="Jelenkor – képzőművészet")
    xml = render_rss(src, [_item(source_id=src.id)], "https://rss.example.com/feeds")
    assert "<![CDATA[" in xml and "content:encoded" in xml
    d = feedparser.parse(xml)
    assert not d.bozo
    assert d.feed.title == "Jelenkor – képzőművészet"
    e = d.entries[0]
    assert e.title == "Teszt cikk <és> jel"
    assert e.author == "Tunner Fruzsina"
    assert e.published_parsed is not None
    assert "Teljes tartalom" in e.content[0].value
    assert [t.term for t in e.tags] == ["képzőművészet", "kiállítás"]
    assert len(e.media_content) == 2
    assert e.enclosures[0]["href"] == "https://example.hu/k.jpg"
    assert e.id == "https://example.hu/cikk/1"


def test_cdata_escapes_terminator():
    assert cdata("a]]>b") == "<![CDATA[a]]]]><![CDATA[>b]]>"


def test_render_rss_handles_missing_fields():
    src = Source(id="simple", url="https://example.hu", title="Simple")
    it = Item(source_id="simple", guid="g1", link="https://example.hu/1", title="Cím", first_seen="2026-01-01T00:00:00+00:00")
    xml = render_rss(src, [it], "http://localhost:8000/feeds")
    d = feedparser.parse(xml)
    assert not d.bozo and len(d.entries) == 1
    assert d.entries[0].title == "Cím"


def test_render_opml_groups_and_ungrouped():
    sources = [
        Source(id="a", url="https://a.hu", title="A", group="gasztro"),
        Source(id="b", url="https://b.hu", title="B", group="gasztro"),
        Source(id="c", url="https://c.hu", title="C"),
    ]
    opml = render_opml(sources, "https://rss.example.com/feeds")
    assert opml.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    assert 'text="gasztro"' in opml
    assert "https://rss.example.com/feeds/a.xml" in opml
    assert 'text="C"' in opml
    # csoport nélküli forrás a domain-márka csoportjába kerül
    assert '<outline text="c.hu" title="c.hu">' in opml

    flat = render_opml_flat(sources, "https://rss.example.com/feeds")
    assert flat.count("<outline ") == 3
    assert 'text="gasztro"' not in flat
    assert "https://rss.example.com/feeds/c.xml" in flat


def test_media_urls_are_percent_encoded():
    src = Source(id="enc", url="https://example.hu", title="Enc")
    url = "https://example.hu/kepek/Xavier világa-borító's.jpg?x=1&y=2"
    it = _item(source_id="enc", image_url=url, images=[url])
    xml = render_rss(src, [it], "https://rss.example.com/feeds")
    assert "%20" in xml and "%C3%A1" in xml and "%27" in xml
    assert "&amp;y=2" in xml
    d = feedparser.parse(xml)
    assert not d.bozo
    assert d.entries[0].media_content[0]["url"] == (
        "https://example.hu/kepek/Xavier%20vil%C3%A1ga-bor%C3%ADt%C3%B3%27s.jpg?x=1&y=2"
    )
    assert d.entries[0].enclosures[0]["href"] == d.entries[0].media_content[0]["url"]


def test_last_build_date_is_now_not_item_date():
    from datetime import datetime, timezone

    src = Source(id="future", url="https://example.hu", title="Future")
    it = _item(source_id="future", published_at="2099-12-21T22:25:15+00:00")
    year = str(datetime.now(timezone.utc).year)
    for xml in (
        render_rss(src, [it], "https://rss.example.com/feeds"),
        render_combined_rss([src], [it], "https://rss.example.com/feeds"),
    ):
        assert f"{year}" in xml.split("<lastBuildDate>")[1].split("</lastBuildDate>")[0]
        assert "2099" not in xml.split("<lastBuildDate>")[1].split("</lastBuildDate>")[0]


def test_render_status_json():
    src = Source(id="a", url="https://a.hu", title="A")
    status = render_status_json([src], {"a": {"last_status": "ok"}}, "https://rss.example.com/feeds")
    import json

    data = json.loads(status)
    assert data["sources"][0]["id"] == "a"
    assert data["sources"][0]["feed_url"].endswith("/a.xml")


def test_write_if_changed(tmp_path: Path):
    p = tmp_path / "x.txt"
    assert write_if_changed(p, "hello") is True
    assert write_if_changed(p, "hello") is False
    assert write_if_changed(p, "world") is True
    assert p.read_text() == "world"


def test_render_rss_strips_invalid_xml_control_chars():
    src = Source(id="ctrl", url="https://example.hu", title="Ctrl")
    it = _item(
        source_id="ctrl",
        content_html="<p>Első\x01 bekezdés</p>",
        summary="leírás\x02",
        title="Cím\x0b",
    )
    xml = render_rss(src, [it], "http://localhost:8000/feeds")
    assert "\x01" not in xml and "\x02" not in xml and "\x0b" not in xml
    d = feedparser.parse(xml)
    assert not d.bozo
    assert d.entries[0].title == "Cím"
    assert "Első bekezdés" in d.entries[0].content[0].value


def test_combined_feed_merges_sources_and_dedupes_links():
    a = Source(id="a", url="https://a.hu", title="A oldal", group="g")
    b = Source(id="b", url="https://b.hu", title="B oldal", group="g")
    it_a = _item(source_id="a", guid="https://a.hu/1", link="https://a.hu/1", title="A cikk")
    it_b = _item(source_id="b", guid="https://b.hu/2", link="https://b.hu/2", title="B cikk")
    it_dup = _item(source_id="b", guid="https://a.hu/1", link="https://a.hu/1", title="A cikk duplán")
    xml = render_combined_rss([a, b], [it_a, it_dup, it_b], "https://rss.example.com/feeds")
    d = feedparser.parse(xml)
    assert not d.bozo
    assert len(d.entries) == 2
    assert {e.title for e in d.entries} == {"A cikk", "B cikk"}
    assert "https://rss.example.com/all.xml" in xml
    assert "https://rss.example.com/feeds/a.xml" in xml
    # a source mező megvan
    assert d.entries[0].source.href.startswith("https://rss.example.com/feeds/")


def test_public_urls_and_phone_page():
    assert opml_url_for("https://rss.example.com/feeds") == "https://rss.example.com/opml.xml"
    assert all_feed_url_for("https://rss.example.com/feeds") == "https://rss.example.com/all.xml"
    srcs = [Source(id="a", url="https://a.hu", title="A")]
    page = render_phone_html(srcs, "https://rss.example.com/feeds")
    assert "https://rss.example.com/all.xml" in page
    assert "https://rss.example.com/rss-feedek.opml" in page
    assert "https://rss.example.com/opml.xml" in page
    assert "https://rss.example.com/rss-feedek-flat.opml" in page
    assert "Másolás" in page
    assert "alagút" not in page and "be van kapcsolva" not in page


def test_index_has_feed_autodiscovery_and_phone_has_opml_download():
    from app.render import render_index_html
    src = Source(id="a", url="https://a.hu", title="A")
    idx = render_index_html([src], {"a": {"last_status": "ok"}}, "https://x.github.io/r/feeds")
    assert 'rel="alternate"' in idx and 'href="all.xml"' in idx
    phone = render_phone_html([src], "https://x.github.io/r/feeds")
    assert 'download="rss-feedek.opml"' in phone
