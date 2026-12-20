import json

from app.extract import (
    article_matches_source,
    clean_content_html,
    clean_title,
    extract_article,
    extract_list_candidates,
    is_article_page,
    is_junk_image_url,
    parse_list_api,
)
from app.models import Source


def test_clean_title_strips_site_prefix_and_suffix():
    s = Source(id="x", url="https://jelenkor.net/visszhang?visszhang=kepzomuveszet", title="Jelenkor – visszhang – képzőművészet")
    assert clean_title("Jelenkor | Laokoón ordítása", s, s.url) == "Laokoón ordítása"
    s2 = Source(id="y", url="https://magyarkonyhaonline.hu/cikkek/x", title="Magyar Konyha Online")
    assert clean_title("Porcukros úticélok: Brassó - Magyar Konyha Online", s2, s2.url) == "Porcukros úticélok: Brassó"
    assert clean_title("Egyszerű cím", s2, s2.url) == "Egyszerű cím"


ARTICLE_HTML = """<!doctype html>
<html lang="hu"><head>
<meta charset="utf-8">
<title>Jelenkor | Teszt cikk</title>
<meta property="og:title" content="Jelenkor | Teszt cikk">
<meta property="og:description" content="Rövid leírás">
<meta property="og:image" content="/kepek/fo.jpg">
<meta property="article:published_time" content="2026-11-13T06:00:00+00:00">
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"Article",
 "headline":"Teszt cikk a képzőművészetről",
 "datePublished":"2026-11-13T06:00:00+00:00",
 "author":{"@type":"Person","name":"Tunner Fruzsina"},
 "articleSection":"képzőművészet",
 "image":{"@type":"ImageObject","url":"https://example.hu/kepek/fo.jpg"}}
</script>
</head><body>
<article>
<h1>Teszt cikk a képzőművészetről</h1>
<div class="datum">2026-11-13 06:00:00</div>
<p>Első bekezdés a kiállításról, amely elég hosszú ahhoz, hogy értelmes szöveg legyen belőle.</p>
<p><img src="/kepek/illusztracio.jpg" alt="kép"><a href="/visszhang?visszhang=kepzomuveszet">képzőművészet</a></p>
<script>alert(1)</script>
</article>
</body></html>"""


def test_extract_article_jsonld_author_date_content_images():
    src = Source(
        id="jelenkor-x",
        url="https://jelenkor.net/visszhang?visszhang=kepzomuveszet",
        title="Jelenkor – visszhang",
        article_selector="article",
    )
    art = extract_article(ARTICLE_HTML, "https://jelenkor.net/visszhang/4394/teszt-cikk", src)
    assert art.title == "Teszt cikk a képzőművészetről"
    assert art.author == "Tunner Fruzsina"
    assert art.published_at is not None and art.published_at.year == 2026
    assert "képzőművészet" in art.categories
    assert len(art.content_html) > 100
    assert "https://jelenkor.net/kepek/illusztracio.jpg" in art.content_html
    assert "alert(1)" not in art.content_html
    assert art.image_url == "https://example.hu/kepek/fo.jpg"
    assert art.raw_html


def test_extract_article_hungarian_text_date_and_media_heading_author():
    html = """<html><head><title>Porcukros úticélok: Brassó - Magyar Konyha Online</title></head>
    <body><article><h1>Porcukros úticélok: Brassó</h1>
    <div class="media-body"><h4 class="media-heading">Kitzinger Szonja</h4> 2026. december 11. </div>
    <p>""" + ("Ez egy hosszú cikk a brassói utazásról. " * 8) + """</p></article></body></html>"""
    src = Source(id="mk", url="https://magyarkonyhaonline.hu/cikkek", title="Magyar Konyha Online")
    art = extract_article(html, "https://magyarkonyhaonline.hu/cikkek/porcukros-uticelok-brasso", src)
    assert art.title == "Porcukros úticélok: Brassó"
    assert art.author == "Kitzinger Szonja"
    assert art.published_at is not None
    assert (art.published_at.year, art.published_at.month, art.published_at.day) == (2026, 12, 11)


def test_clean_content_html_absolutizes_and_removes_boilerplate():
    html = """
    <nav>Menü <a href="/">Főoldal</a></nav>
    <script>bad()</script>
    <p>Bekezdés <a href="/cikk/2">link</a></p>
    <img data-src="/kepek/a.jpg" src="data:image/gif;base64,R0lGOD">
    <iframe src="https://www.youtube.com/embed/x"></iframe>
    """
    out, imgs = clean_content_html(html, "https://example.hu/cikk/1")
    assert "Menü" not in out and "bad()" not in out
    assert 'href="https://example.hu/cikk/2"' in out
    assert 'src="https://example.hu/kepek/a.jpg"' in out
    assert "https://example.hu/kepek/a.jpg" in imgs
    assert "youtube.com/embed/x" in out


LIST_HTML = """<html><body>
<header><a href="/">Főoldal</a> <a href="/rolunk">Rólunk</a></header>
<main>
  <div class="card"><a href="/cikkek/elso-nagy-cikk">Első nagy cikk</a></div>
  <div class="card"><a href="/cikkek/masodik-nagy-cikk">Második nagy cikk</a></div>
  <div class="card"><a href="/cikkek/harmadik-nagy-cikk">Harmadik nagy cikk</a></div>
  <div class="card"><a href="/cikkek/negyedik-nagy-cikk">Negyedik nagy cikk</a></div>
  <a href="/cikkek?page=2">Következő oldal</a>
</main>
<footer><a href="/impresszum">Impresszum</a></footer>
</body></html>"""


def test_extract_list_candidates_heuristic_filters_navigation_and_pagination():
    cands = extract_list_candidates(LIST_HTML, "https://example.hu/cikkek")
    urls = [c.url for c in cands]
    assert urls == [
        "https://example.hu/cikkek/elso-nagy-cikk",
        "https://example.hu/cikkek/masodik-nagy-cikk",
        "https://example.hu/cikkek/harmadik-nagy-cikk",
        "https://example.hu/cikkek/negyedik-nagy-cikk",
    ]
    assert cands[0].title == "Első nagy cikk"


def test_extract_list_candidates_manual_selector():
    src = Source(id="x", url="https://example.hu/cikkek", title="x", list_selector=".sajat a")
    html = '<div class="sajat"><a href="/a">A</a><a href="/b">B</a></div><a href="/c">C</a>'
    cands = extract_list_candidates(html, "https://example.hu/cikkek", src)
    assert [c.url for c in cands] == ["https://example.hu/a", "https://example.hu/b"]


def test_article_matches_source_query_with_accents_and_links():
    src_url = "https://jelenkor.net/visszhang?visszhang=kepzomuveszet"
    html = '<a href="/visszhang?visszhang=k%C3%A9pz%C5%91m%C5%B1v%C3%A9szet">képzőművészet</a>'
    art = extract_article("<p>" + "szöveg " * 50 + "</p>", "https://jelenkor.net/visszhang/1/cikk", None)
    assert article_matches_source(html, "https://jelenkor.net/visszhang/1/cikk", art, src_url) is True
    assert article_matches_source('<a href="/visszhang?visszhang=film">film</a>', "https://jelenkor.net/visszhang/1/cikk", art, src_url) is False


def test_article_matches_source_category_fallback():
    src_url = "https://qubit.hu/tag/pszichologia"
    ld = {"@context": "https://schema.org", "@type": "Article", "headline": "X", "keywords": "pszichológia, agy"}
    html = f'<script type="application/ld+json">{json.dumps(ld)}</script><p>{"szöveg " * 50}</p>'
    art = extract_article(html, "https://qubit.hu/2026/01/01/x", None)
    assert article_matches_source(html, "https://qubit.hu/2026/01/01/x", art, src_url) is True


def test_extract_list_candidates_prefers_multi_segment_over_footer_nav():
    html = """<html><body>
    <nav><a href="/gasztromagazin">Gasztromagazin</a><a href="/receptek">Receptek</a>
    <a href="/eletmod">Életmód</a><a href="/hirek">Hírek</a></nav>
    <main>
      <a href="/cikkek/elso-nagy-cikk">Első cikk</a>
      <a href="/cikkek/masodik-nagy-cikk">Második cikk</a>
    </main>
    <footer><a href="/aszf-2">ÁSZF</a><a href="/adatvedelem-2">Adatvédelem</a></footer>
    </body></html>"""
    cands = extract_list_candidates(html, "https://magyarkonyhaonline.hu/magyar-izek-2")
    assert [c.url for c in cands] == [
        "https://magyarkonyhaonline.hu/cikkek/elso-nagy-cikk",
        "https://magyarkonyhaonline.hu/cikkek/masodik-nagy-cikk",
    ]


def test_extract_list_candidates_single_segment_articles_with_enough_links():
    cards = "".join(
        f'<a href="https://roadster.hu/{slug}">{title}</a>'
        for slug, title in [
            ("tv-japan-lit-design-awards", "Tv Japan"),
            ("a-hazai-epitett-kornyezet-ertekeinek-orzoit-unnepeltuk", "Épített környezet"),
            ("uj-eurobankjegyek-nyertes-tervek", "Új bankjegyek"),
            ("london-va-east-storehouse-muzeum", "London"),
            ("ez-az-otthon-a-viz-kore-szervezodik", "Otthon"),
            ("londoni-muzeum-david-bowie", "Bowie"),
        ]
    )
    html = f'<main>{cards}<a href="https://roadster.hu/road-trip">Road Trip</a></main>'
    cands = extract_list_candidates(html, "https://roadster.hu/design/")
    urls = [c.url for c in cands]
    assert "https://roadster.hu/tv-japan-lit-design-awards" in urls
    assert "https://roadster.hu/road-trip" in urls  # a forrás saját szűrése kezeli majd
    assert len(cands) == 7


def test_extract_list_candidates_prefers_large_single_segment_cluster_over_sidebar():
    articles = "".join(
        f'<a href="https://mindsetpszichologia.hu/cikk-{i}-hosszu-slug">{i}. cikk</a>'
        for i in range(8)
    )
    sidebar = "".join(
        f'<a href="https://mindsetpszichologia.hu/tanacsadokozpont/szemely-{i}">{i}. szakértő</a>'
        for i in range(4)
    )
    html = f"<main>{sidebar}{articles}</main>"
    cands = extract_list_candidates(html, "https://mindsetpszichologia.hu/kapcsolataink")
    assert len(cands) == 8
    assert all("/tanacsadokozpont/" not in c.url for c in cands)


def test_extract_list_candidates_skips_sites_own_brand_page():
    html = """<main>
      <a href="/cikkek/magyar-konyha-online">Magyar Konyha Online</a>
      <a href="/cikkek/megjelent-a-magyar-konyha-decemberi-szama">Megjelent a lapszám</a>
    </main>"""
    cands = extract_list_candidates(html, "https://magyarkonyhaonline.hu/magyar-izek-2")
    assert [c.url for c in cands] == [
        "https://magyarkonyhaonline.hu/cikkek/megjelent-a-magyar-konyha-decemberi-szama"
    ]


def test_extract_article_ignores_login_modal_h1():
    html = """<html><head>
    <meta property="og:title" content="Két magyar vár építése">
    <title>Két magyar vár építése - Kultúra - Hello Hungary</title></head>
    <body>
    <div class="modal"><h1>Bejelentkezés</h1><h1>Bejelentkezés</h1></div>
    <main><article><h1>Két magyar vár építése</h1><p>""" + ("Ez egy hosszú cikk a várakról. " * 10) + """</p></article></main>
    </body></html>"""
    art = extract_article(html, "https://hellohungary.hu/kultura/ket-magyar-var", None)
    assert art.title == "Két magyar vár építése"


def test_clean_content_html_removes_related_support_and_share_blocks():
    html = """
    <div class="support_block"><p>Keresünk 1.000 rendszeres támogatót!</p></div>
    <p>Valódi cikk bekezdés.</p>
    <div class="related-posts"><a href="/masik">Kapcsolódó cikk</a></div>
    <div><h2>Kapcsolódó cikkek</h2><ul><li><a href="/x">X</a></li></ul></div>
    <div class="newsletter-box">Iratkozz fel hírlevelünkre!</div>
    <p>Második bekezdés.</p>
    <p>ITT MEGOSZTHATOD:</p>
    """
    out, _ = clean_content_html(html, "https://example.hu/cikk/1")
    assert "Valódi cikk bekezdés" in out and "Második bekezdés" in out
    assert "Keresünk 1.000" not in out
    assert "Kapcsolódó cikk" not in out
    assert "Iratkozz fel" not in out
    assert "ITT MEGOSZTHATOD" not in out


def test_is_junk_image_url_and_extract_article_filters_junk_images():
    assert is_junk_image_url("https://example.hu/static/logo.png") is True
    assert is_junk_image_url("https://example.hu/img/banner-fo.jpg") is True
    assert is_junk_image_url("https://example.hu/kepek/cikk-foto.jpg") is False
    html = """<html><head>
    <meta property="og:title" content="Teszt cikk a képekről">
    <meta property="og:type" content="article">
    <meta property="article:published_time" content="2026-11-13T06:00:00+00:00">
    <meta property="og:image" content="https://example.hu/static/logo.png">
    </head><body><article><h1>Teszt cikk a képekről</h1>
    <p>""" + ("Ez egy hosszú cikk szövege a képekről. " * 12) + """</p>
    <p><img src="/kepek/cikk-foto.jpg" alt="fotó"><img src="/static/logo.png" alt="logó"></p>
    </article></body></html>"""
    art = extract_article(html, "https://example.hu/cikk/teszt", None)
    assert "cikk-foto.jpg" in art.content_html
    assert "logo.png" not in art.content_html
    assert art.image_url != "https://example.hu/static/logo.png"
    assert "https://example.hu/kepek/cikk-foto.jpg" in art.images


def test_extract_article_clamps_future_date_to_now():
    from app.util import utcnow

    html = """<html><head>
    <meta property="og:title" content="Jövőbeli cikk">
    <script type="application/ld+json">{"@context":"https://schema.org","@type":"Article",
      "headline":"Jövőbeli cikk","datePublished":"2099-12-21T22:25:15+0100"}</script>
    </head><body><article><h1>Jövőbeli cikk</h1>
    <p>""" + ("Ez egy hosszú cikk szövege. " * 12) + """</p></article></body></html>"""
    art = extract_article(html, "https://example.hu/cikk/jovo", None)
    assert art.published_at is not None
    assert art.published_at <= utcnow()


def test_is_article_page_rejects_static_website_page():
    static_html = """<html><head><meta property="og:type" content="website">
    <title>Tanácsadó Központ</title></head><body><main><h1>Tanácsadó Központ</h1>
    <p>""" + ("Bemutatkozó szöveg a szakértőinkről. " * 20) + """</p></main></body></html>"""
    static_art = extract_article(static_html, "https://example.hu/tanacsadokozpont", None)
    assert is_article_page(static_art) is False

    # og:type=website, de van dátum és érdemi szöveg (pl. jelenkor.net) -> cikk
    website_article_html = """<html><head><meta property="og:type" content="website">
    <meta property="date" content="2026-11-28T08:00:00+00:00">
    <title>Jelenkor | Cikk</title></head><body><article>
    <p>""" + ("Ez egy hosszú cikk szövege. " * 20) + """</p></article></body></html>"""
    website_art = extract_article(website_article_html, "https://jelenkor.net/kulfold/4414/cikk", None)
    assert website_art.published_at is not None
    assert is_article_page(website_art) is True

    article_html = """<html><head><meta property="og:type" content="article">
    <meta property="article:published_time" content="2026-11-13T06:00:00+00:00">
    <title>Cikk</title></head><body><article><h1>Cikk</h1>
    <p>""" + ("Ez egy hosszú cikk szövege. " * 12) + """</p></article></body></html>"""
    art = extract_article(article_html, "https://example.hu/cikk/1", None)
    assert is_article_page(art) is True


def test_extract_list_candidates_prefers_source_section_cluster():
    magazin = "".join(
        f'<a href="/magazin/cikk-{i}-hosszu-slug">{i}. magazin cikk</a>' for i in range(3)
    )
    menu = "".join(
        f'<a href="/menu-{i}-oldal">{i}. menüpont</a>' for i in range(6)
    )
    html = f"<html><body><nav>{menu}</nav><main>{magazin}</main></body></html>"
    cands = extract_list_candidates(html, "https://example.hu/magazin/")
    urls = [c.url for c in cands]
    assert len(urls) == 3
    assert all("/magazin/" in u for u in urls)


def test_parse_list_api_wordpress_json():
    payload = json.dumps([
        {"link": "https://example.hu/magazin/elso/", "title": {"rendered": "Első &#8211; cikk"}},
        {"link": "https://example.hu/magazin/masodik/", "title": {"rendered": "<b>Második</b> cikk"}},
        {"link": "https://example.hu/magazin/elso/", "title": {"rendered": "Dupla"}},
    ])
    cands = parse_list_api(payload, "https://example.hu/magazin/")
    assert [c.url for c in cands] == [
        "https://example.hu/magazin/elso",
        "https://example.hu/magazin/masodik",
    ]
    assert cands[0].title == "Első – cikk"
    assert cands[1].title == "Második cikk"
    assert parse_list_api("nem json", "https://example.hu") == []


def test_parse_list_api_sitemap_filters_section_and_sorts_by_lastmod():
    sitemap = """<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://example.hu/magazin/</loc><lastmod>2026-01-01T00:00:00+00:00</lastmod></url>
      <url><loc>https://example.hu/magazin/regi-cikk/</loc><lastmod>2025-01-01T00:00:00+00:00</lastmod></url>
      <url><loc>https://example.hu/magazin/uj-cikk/</loc><lastmod>2026-08-04T09:50:43+00:00</lastmod></url>
      <url><loc>https://example.hu/rolunk/</loc><lastmod>2026-09-01T00:00:00+00:00</lastmod></url>
    </urlset>"""
    cands = parse_list_api(sitemap, "https://example.hu/magazin/")
    assert [c.url for c in cands] == [
        "https://example.hu/magazin/uj-cikk",
        "https://example.hu/magazin/regi-cikk",
    ]
