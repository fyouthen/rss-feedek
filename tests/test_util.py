from datetime import datetime, timezone

from app.util import (
    collapse_ws,
    from_iso,
    iso,
    normalize_url,
    parse_datetime,
    rfc822,
    slugify,
    truncate,
)


def test_slugify_strips_hungarian_accents():
    assert slugify("Jelenkor – visszhang – képzőművészet") == "jelenkor-visszhang-kepzomuveszet"
    assert slugify("  Író és Olvasó!  ") == "iro-es-olvaso"
    assert slugify("") == "x"


def test_slugify_respects_max_len():
    out = slugify("a" * 100, max_len=20)
    assert len(out) <= 20


def test_normalize_url_resolves_relative_and_strips_tracking():
    base = "https://example.hu/cikkek/elso?utm_source=x"
    assert normalize_url("/masodik?utm_medium=y&id=5", base) == "https://example.hu/masodik?id=5"
    assert normalize_url("https://example.hu/a/", base) == "https://example.hu/a"
    assert normalize_url("#resz", base) == "https://example.hu/cikkek/elso"
    assert normalize_url("javascript:void(0)", base) is None or normalize_url("javascript:void(0)", base) == ""


def test_parse_datetime_iso_rfc_and_timestamp():
    dt = parse_datetime("2026-11-13T06:00:00+01:00")
    assert dt is not None and dt.tzinfo is not None
    assert dt.astimezone(timezone.utc).hour == 5
    assert parse_datetime("Fri, 13 Nov 2026 06:00:00 +0000").year == 2026
    assert parse_datetime(1700000000).year == 2023
    assert parse_datetime("nem dátum") is None


def test_iso_and_rfc822_roundtrip():
    dt = datetime(2026, 12, 19, 14, 30, tzinfo=timezone.utc)
    s = iso(dt)
    assert s == "2026-12-19T14:30:00+00:00"
    assert from_iso(s) == dt
    assert rfc822(dt).startswith("Sat, 19 Dec 2026 14:30:00")


def test_collapse_ws_and_truncate():
    assert collapse_ws("  a \n\t b  ") == "a b"
    assert truncate("x" * 50, 10) == "x" * 10 + "…"
    assert truncate("rövid", 10) == "rövid"
