from datetime import timedelta
from pathlib import Path

from app.models import Source
from app.pipeline import (
    DEFAULT_BASE_URL,
    Pipeline,
    RunResult,
    _has_specific_section,
    format_result,
)
from app.util import from_iso, utcnow


def test_has_specific_section():
    assert _has_specific_section("https://qubit.hu/tag/pszichologia")
    assert _has_specific_section("https://jelenkor.net/visszhang?visszhang=kepzomuveszet")
    assert not _has_specific_section("https://magyarkonyhaonline.hu/cikkek")
    assert not _has_specific_section("https://magyarkonyhaonline.hu/toplistak")
    assert not _has_specific_section("https://example.hu")


def test_reextract_item_deletes_static_page_and_updates_article(tmp_path: Path):
    import asyncio

    from app.fetch import Page
    from app.store import Item

    pipe = Pipeline(tmp_path)
    try:
        src = Source(
            id="src-list",
            url="https://example.hu/kapcsolataink",
            title="Src",
            mode="list",
            membership_check=False,
        )
        static_html = (
            '<html><head><meta property="og:type" content="website"><title>Központ</title></head>'
            '<body><main><h1>Központ</h1><p>' + ("Bemutatkozó szöveg a szakértőinkről. " * 20) + "</p></main></body></html>"
        )
        article_html = (
            '<html><head><meta property="og:type" content="article">'
            '<meta property="article:published_time" content="2099-12-21T22:25:15+0100">'
            "<title>Új cikk</title></head><body><article><h1>Új cikk</h1><p>"
            + ("Ez egy hosszú, friss cikk szövege. " * 15)
            + '</p><p><img src="/kepek/uj.jpg"></p></article></body></html>'
        )

        class FakeFetcher:
            def __init__(self, html):
                self.html = html

            async def get(self, url, **kw):
                return Page(url=url, status=200, text=self.html, headers={"content-type": "text/html"})

        static_item = Item(
            source_id=src.id,
            guid="https://example.hu/tanacsadokozpont",
            link="https://example.hu/tanacsadokozpont",
            title="Központ",
            content_html="<p>régi tartalom</p>",
            first_seen="2026-11-13T06:00:00+00:00",
        )
        status, detail, new_item = asyncio.run(
            pipe._reextract_item(FakeFetcher(static_html), src, static_item)
        )
        assert status == "deleted" and new_item is None

        link_item = Item(
            source_id=src.id,
            guid="https://example.hu/cikk/uj",
            link="https://example.hu/cikk/uj",
            title="Régi cím",
            content_html="<p>régi tartalom</p>",
            first_seen="2026-11-13T06:00:00+00:00",
        )
        status, detail, new_item = asyncio.run(
            pipe._reextract_item(FakeFetcher(article_html), src, link_item)
        )
        assert status == "upsert" and new_item is not None
        assert new_item.guid == link_item.guid and new_item.first_seen == link_item.first_seen
        assert "friss cikk" in new_item.content_html and "uj.jpg" in new_item.content_html
        assert new_item.published_at is not None
        assert from_iso(new_item.published_at) <= utcnow()
    finally:
        pipe.close()


def test_format_result():
    assert format_result(RunResult(source_id="x", title="X", ok=True, skipped=1)) == ""
    ok = RunResult(source_id="x", title="X", ok=True, new_items=3, strategy="list", elapsed_ms=120)
    assert format_result(ok) == "[ok ]  3 új  x  (list, 120 ms)"
    upd = RunResult(source_id="x", title="X", ok=True, new_items=0, updated_items=2, strategy="rss", elapsed_ms=5)
    assert "(+2 frissítve)" in format_result(upd)
    err = RunResult(source_id="x", title="X", ok=False, error="baj")
    assert format_result(err) == "[HIBA] x: baj"


def test_finish_ok_and_adaptive_backoff(tmp_path: Path):
    pipe = Pipeline(tmp_path)
    try:
        # forrás nélkül is létrejön a DB és a source_state sor
        src = Source(id="src", url="https://example.hu/cikkek", title="Src", refresh_minutes=30)
        pipe.store.save_state(src.id)
        state = pipe.store.get_state(src.id)

        # 1. üres futás: alap intervallum, consecutive_empty=1
        pipe._finish_ok(src, state, new_items=0, strategy="list", etag="e1", last_modified="m1")
        st = pipe.store.get_state(src.id)
        assert st["last_status"] == "ok" and st["consecutive_empty"] == 1
        assert st["interval_minutes"] == 30
        nxt = from_iso(st["next_run_at"])
        assert nxt is not None and abs((nxt - utcnow()).total_seconds() - 30 * 60) < 30
        assert st["etag"] == "e1" and st["last_modified"] == "m1"

        # 2. új item: visszaáll az alap intervallumra
        state = pipe.store.get_state(src.id)
        pipe._finish_ok(src, state, new_items=4, strategy="list", etag="e2", last_modified="m2")
        st = pipe.store.get_state(src.id)
        assert st["consecutive_empty"] == 0 and st["interval_minutes"] == 30
        assert st["etag"] == "e2"

        # 3. három egymás utáni üres futás: duplázott intervallum, etag megőrzés
        for _ in range(3):
            state = pipe.store.get_state(src.id)
            pipe._finish_ok(src, state, new_items=0, strategy="rss", keep_etag=True)
        st = pipe.store.get_state(src.id)
        assert st["consecutive_empty"] == 3
        assert st["interval_minutes"] == 60
        assert st["etag"] == "e2"  # keep_etag nem írja felül
        nxt = from_iso(st["next_run_at"])
        assert nxt is not None and abs((nxt - utcnow()).total_seconds() - 60 * 60) < 30

        # 4. hiba: failures nő, backoff exponenciális, last_status=error
        state = pipe.store.get_state(src.id)
        pipe._finish_error(src, state, "HTTP 500")
        st = pipe.store.get_state(src.id)
        assert st["last_status"] == "error" and st["failures"] == 1 and st["last_error"] == "HTTP 500"
        assert st["interval_minutes"] == 60  # az intervallum nem változik hibánál
        nxt = from_iso(st["next_run_at"])
        assert nxt is not None and abs((nxt - utcnow()).total_seconds() - 30 * 60) < 30
        state = pipe.store.get_state(src.id)
        pipe._finish_error(src, state, "HTTP 500")
        st = pipe.store.get_state(src.id)
        assert st["failures"] == 2
        nxt = from_iso(st["next_run_at"])
        assert nxt is not None and abs((nxt - utcnow()).total_seconds() - 60 * 60) < 30
    finally:
        pipe.close()


def test_select_sources_only_patterns(tmp_path: Path):
    pipe = Pipeline(tmp_path)
    try:
        from app.registry import save_source

        save_source(tmp_path / "sources", Source(id="raketa-ur", url="https://raketa.hu/ur", title="Rakéta – Űr"))
        save_source(tmp_path / "sources", Source(id="prae-film", url="https://prae.hu/film", title="Prae – Film"))
        assert [s.id for s in pipe._select_sources(["raketa*"])] == ["raketa-ur"]
        assert [s.id for s in pipe._select_sources(["prae-film"])] == ["prae-film"]
        assert sorted(s.id for s in pipe._select_sources(None)) == ["prae-film", "raketa-ur"]
        assert DEFAULT_BASE_URL.startswith("http")
    finally:
        pipe.close()
