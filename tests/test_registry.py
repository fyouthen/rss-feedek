from pathlib import Path

from app.registry import (
    LinkEntry,
    derive_slug,
    derive_title,
    init_sources,
    load_sources,
    parse_links_markdown,
)
from app.models import Source


SAMPLE = """# Címek

diningguide
- https://diningguide.hu/wineguide/
- https://diningguide.hu/lounge/

prae
- https://www.prae.hu/article/category/art-design/kiallitas/

- https://example.hu/cikkek/elso-cikk
"""


def test_parse_links_markdown_groups_and_ungrouped():
    entries = parse_links_markdown(SAMPLE)
    assert len(entries) == 4
    assert entries[0].group == "diningguide"
    assert entries[1].group == "diningguide"
    assert entries[2].group == "prae"
    # az utolsó blokk fejléc nélkül áll: az előző csoport nem öröklődik át
    assert entries[3].group is None


def test_parse_links_markdown_blank_line_resets_group():
    text = "csoport\n- https://a.hu/x\n\n- https://b.hu/y\n"
    entries = parse_links_markdown(text)
    assert entries[0].group == "csoport"
    assert entries[1].group is None


def test_derive_slug_and_title():
    e = LinkEntry(url="https://diningguide.hu/wineguide/", group="diningguide", line=1)
    assert derive_slug(e).startswith("diningguide-wineguide")
    assert derive_title(e) == "diningguide – wineguide"

    e2 = LinkEntry(url="https://www.prae.hu/article/category/art-design/kiallitas/", group="prae", line=2)
    slug = derive_slug(e2)
    assert "prae" in slug and "kiallitas" in slug
    assert "category" not in slug

    e3 = LinkEntry(url="https://example.hu/cikkek/elso-cikk", group=None, line=3)
    assert derive_slug(e3) == "example-elso-cikk"
    assert "elso" in derive_title(e3)


def test_init_sources_does_not_overwrite_existing(tmp_path: Path):
    links = tmp_path / "linkek.md"
    links.write_text(SAMPLE, encoding="utf-8")
    stats = init_sources(tmp_path, links_path=links)
    assert stats["links"] == 4 and stats["created"] == 4

    sources = load_sources(tmp_path / "sources")
    assert len(sources) == 4
    target = next(s for s in sources if "wineguide" in s.id)
    target.list_selector = ".sajat-szelektor"
    target.refresh_minutes = 15

    from app.registry import save_source

    save_source(tmp_path / "sources", target)

    stats2 = init_sources(tmp_path, links_path=links)
    assert stats2["created"] == 0 and stats2["kept"] == 4
    reloaded = {s.id: s for s in load_sources(tmp_path / "sources")}
    assert reloaded[target.id].list_selector == ".sajat-szelektor"
    assert reloaded[target.id].refresh_minutes == 15


def test_init_sources_prune(tmp_path: Path):
    links = tmp_path / "linkek.md"
    links.write_text(SAMPLE, encoding="utf-8")
    init_sources(tmp_path, links_path=links)
    links.write_text("- https://diningguide.hu/wineguide/\n", encoding="utf-8")
    stats = init_sources(tmp_path, links_path=links, prune=True)
    assert stats["pruned"] == 3
    assert len(load_sources(tmp_path / "sources")) == 1
