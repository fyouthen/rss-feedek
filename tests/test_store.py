from pathlib import Path

from app.store import Item, Store


def _item(guid="https://example.hu/1", title="Első", content="<p>tartalom</p>", source="src"):
    return Item(
        source_id=source,
        guid=guid,
        link=guid,
        title=title,
        published_at="2026-11-13T06:00:00+00:00",
        summary="röviden",
        content_html=content,
        categories=["kategória"],
        first_seen="2026-11-13T06:00:00+00:00",
    )


def test_upsert_new_unchanged_updated(tmp_path: Path):
    store = Store(tmp_path / "rss.db")
    try:
        assert store.upsert_item(_item()) == "new"
        assert store.count_items("src") == 1
        assert ("link", "https://example.hu/1") in store.known_keys("src")

        assert store.upsert_item(_item()) == "same"

        changed = _item(content="<p>javított tartalom</p>")
        changed.content_hash = ""
        assert store.upsert_item(changed) == "updated"
        items = store.get_items("src")
        assert items[0].content_html == "<p>javított tartalom</p>"
        assert len(items) == 1
    finally:
        store.close()


def test_prune_items_keeps_newest(tmp_path: Path):
    store = Store(tmp_path / "rss.db")
    try:
        for i in range(5):
            store.upsert_item(
                _item(
                    guid=f"https://example.hu/{i}",
                    title=f"Cikk {i}",
                    content=f"<p>{i}</p>",
                )
            )
        removed = store.prune_items("src", keep=2)
        assert removed == 3
        assert store.count_items("src") == 2
    finally:
        store.close()


def test_skipped_links_roundtrip(tmp_path: Path):
    store = Store(tmp_path / "rss.db")
    try:
        store.add_skipped_link("src", "https://example.hu/nem-tartozik", "nem a kategóriához tartozik")
        assert "https://example.hu/nem-tartozik" in store.skipped_links("src")
        store.clear_skipped_links("src")
        assert store.skipped_links("src") == set()
    finally:
        store.close()


def test_state_save_and_all_states(tmp_path: Path):
    store = Store(tmp_path / "rss.db")
    try:
        store.save_state("src", last_status="ok", total_items=3, membership_disabled=1)
        st = store.get_state("src")
        assert st["last_status"] == "ok"
        assert st["total_items"] == 3
        assert st["membership_disabled"] == 1
        assert "src" in store.all_states()
    finally:
        store.close()


def test_get_all_items_and_delete_item(tmp_path: Path):
    store = Store(tmp_path / "rss.db")
    try:
        store.upsert_item(_item(guid="https://example.hu/1", title="Első"))
        store.upsert_item(_item(guid="https://example.hu/2", title="Második"))
        assert [it.guid for it in store.get_all_items("src")] == [
            "https://example.hu/1",
            "https://example.hu/2",
        ]
        assert store.delete_item("src", "https://example.hu/1") is True
        assert store.delete_item("src", "https://example.hu/1") is False
        assert [it.title for it in store.get_all_items("src")] == ["Második"]
    finally:
        store.close()
