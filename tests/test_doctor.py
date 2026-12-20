from app.doctor import (
    _is_comment_feed,
    is_generic_root_feed,
    rank_declared_feeds,
)


def test_is_generic_root_feed():
    assert is_generic_root_feed("https://example.hu/feed")
    assert is_generic_root_feed("https://example.hu/rss.xml")
    assert not is_generic_root_feed("https://example.hu/category/x/feed")
    # query-vel szűkített feed nem site-wide
    assert not is_generic_root_feed("https://hu.euronews.com/rss?level=theme&name=destinations")
    assert is_generic_root_feed("https://example.hu/feed?utm_source=x")


def test_is_comment_feed():
    assert _is_comment_feed("https://example.hu/comments/feed")
    assert _is_comment_feed("https://example.hu/feed", "Hozzászólások")
    assert not _is_comment_feed("https://example.hu/category/x/feed")


def test_rank_declared_feeds_prefers_section_and_rejects_root_on_category_page():
    page = "https://example.hu/category/zene/"
    cands = [
        ("https://example.hu/feed", "application/rss+xml", "Site feed"),
        ("https://example.hu/comments/feed", "application/rss+xml", "Comments"),
        ("https://example.hu/category/zene/feed", "application/rss+xml", "Zene feed"),
    ]
    ranked, rejected = rank_declared_feeds(cands, page)
    assert ranked[0] == "https://example.hu/category/zene/feed"
    assert "https://example.hu/feed" in rejected
    assert "https://example.hu/comments/feed" in rejected


def test_rank_declared_feeds_accepts_root_feed_on_root_page():
    page = "https://example.hu/"
    cands = [("https://example.hu/feed", "application/rss+xml", "Feed")]
    ranked, rejected = rank_declared_feeds(cands, page)
    assert ranked == ["https://example.hu/feed"]
    assert rejected == []


def test_rank_declared_feeds_query_scoped_feed_on_category_page():
    page = "https://hu.euronews.com/utazas/destinations"
    cands = [
        ("https://hu.euronews.com/rss?level=theme&name=destinations", "application/rss+xml", "Destinations"),
    ]
    ranked, rejected = rank_declared_feeds(cands, page)
    assert ranked == ["https://hu.euronews.com/rss?level=theme&name=destinations"]
    assert rejected == []


def test_rank_declared_feeds_dedupes_and_rejects_site_wide_unknown_path():
    page = "https://www.gsplus.hu/extralife"
    cands = [
        ("https://www.gsplus.hu/site/rss/rss.xml", "application/rss+xml", "GS"),
        ("https://www.gsplus.hu/site/rss/rss.xml", "application/rss+xml", "GS"),
    ]
    ranked, rejected = rank_declared_feeds(cands, page)
    assert ranked == []
    assert rejected == ["https://www.gsplus.hu/site/rss/rss.xml"]
