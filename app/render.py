from __future__ import annotations

import html
import json
import mimetypes
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape as _xml_escape

from .models import Source
from .store import Item
from .util import domain_key, iso, rfc822, utcnow

XML_ENTITIES = {'"': "&quot;", "'": "&apos;"}


# XML 1.0-ben tiltott vezérlőkarakterek (pl. hibás oldalakból származó \x01)
_INVALID_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# RFC 3986-ban érvényes URL-karakterek; a szóközt, ékezetes és egyéb karaktereket
# percent-encode-oljuk, hogy a feed-validátorok (W3C) ne jelöljék hibásnak a linkeket.
_URL_SAFE = ":/?#[]@!$&()*+,;=%~-._"


def sanitize_xml_text(value: Any) -> str:
    text = "" if value is None else str(value)
    return _INVALID_XML_RE.sub("", text)


def esc(value: Any) -> str:
    return _xml_escape(sanitize_xml_text(value), XML_ENTITIES)


def url_attr(value: Any) -> str:
    """XML attribútumba írható, percent-encode-olt URL."""
    raw = sanitize_xml_text(value).strip()
    if not raw:
        return ""
    raw = html.unescape(raw)
    # a már meglévő %XX sorozatokat ne kódoljuk újra
    return quote(raw, safe=_URL_SAFE)


def cdata(value: Any) -> str:
    text = sanitize_xml_text(value)
    return "<![CDATA[" + text.replace("]]>", "]]]]><![CDATA[>") + "]]>"


def feed_url_for(base_url: str, source_id: str) -> str:
    return f"{base_url.rstrip('/')}/{source_id}.xml"


def _mime(url: str) -> str:
    guess, _ = mimetypes.guess_type(url.split("?")[0].lower())
    return guess if guess and guess.startswith("image/") else "image/jpeg"


def public_root(base_url: str) -> str:
    """A publikus gyökér (a /feeds nélkül), pl. https://rss.example.com."""
    base = (base_url or "").rstrip("/")
    if base.endswith("/feeds"):
        return base[: -len("/feeds")]
    return base


def opml_url_for(base_url: str) -> str:
    return public_root(base_url) + "/opml.xml"


def all_feed_url_for(base_url: str) -> str:
    return public_root(base_url) + "/all.xml"


def _item_lines(
    it: Item,
    now: datetime,
    source_info: Optional[Tuple[str, str]] = None,
) -> List[str]:
    lines: List[str] = []
    pub = it.published_at or it.first_seen
    pub_dt = datetime.fromisoformat(pub) if pub else now
    lines.append("  <item>")
    lines.append(f"    <title>{esc(it.title or '(cím nélkül)')}</title>")
    lines.append(f"    <link>{esc(url_attr(it.link))}</link>")
    is_perm = "true" if (it.guid or it.link) == it.link else "false"
    lines.append(f'    <guid isPermaLink="{is_perm}">{esc(it.guid or it.link)}</guid>')
    lines.append(f"    <pubDate>{esc(rfc822(pub_dt))}</pubDate>")
    if pub:
        lines.append(f"    <dc:date>{esc(pub)}</dc:date>")
    if it.updated_at:
        lines.append(f"    <atom:updated>{esc(it.updated_at)}</atom:updated>")
    if source_info:
        src_title, src_feed = source_info
        lines.append(f'    <source url="{esc(url_attr(src_feed))}">{esc(src_title)}</source>')
    if it.author:
        lines.append(f"    <dc:creator>{esc(it.author)}</dc:creator>")
        if "@" in it.author:
            lines.append(f"    <author>{esc(it.author)}</author>")
    for cat in it.categories or []:
        lines.append(f"    <category>{esc(cat)}</category>")
    if it.summary:
        lines.append(f"    <description>{esc(it.summary)}</description>")
    if it.content_html:
        lines.append(f"    <content:encoded>{cdata(it.content_html)}</content:encoded>")
    images = it.images or []
    seen_img = set()
    for img in images[:12]:
        if not img or img in seen_img:
            continue
        seen_img.add(img)
        lines.append(
            f'    <media:content url="{esc(url_attr(img))}" medium="image" type="{esc(_mime(img))}"/>'
        )
    primary = it.image_url or (images[0] if images else None)
    if primary:
        lines.append(
            f'    <enclosure url="{esc(url_attr(primary))}" type="{esc(_mime(primary))}" length="0"/>'
        )
    lines.append("  </item>")
    return lines


def render_rss(source: Source, items: List[Item], base_url: str) -> str:
    self_url = feed_url_for(base_url, source.id)
    now = utcnow()
    build_date = rfc822(now)
    lines: List[str] = []
    lines.append('<?xml version="1.0" encoding="UTF-8"?>')
    lines.append(
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:media="http://search.yahoo.com/mrss/">'
    )
    lines.append("<channel>")
    lines.append(f"  <title>{esc(source.title)}</title>")
    lines.append(f"  <link>{esc(url_attr(source.url))}</link>")
    lines.append(f"  <description>{esc(source.title)} – automatikusan generált RSS feed</description>")
    lines.append(f"  <language>{esc(source.language or 'hu')}</language>")
    lines.append(f"  <lastBuildDate>{esc(build_date)}</lastBuildDate>")
    lines.append("  <generator>rssgen 0.1</generator>")
    lines.append(f'  <atom:link href="{esc(url_attr(self_url))}" rel="self" type="application/rss+xml"/>')
    for it in items:
        lines.extend(_item_lines(it, now))
    lines.append("</channel>")
    lines.append("</rss>")
    lines.append("")
    return "\n".join(lines)


def render_combined_rss(sources: List[Source], items: List[Item], base_url: str) -> str:
    """Minden forrás egyetlen feedben (bárhol beilleszthető, egy URL-ből frissül)."""
    self_url = all_feed_url_for(base_url)
    root = public_root(base_url)
    now = utcnow()
    by_id = {s.id: s for s in sources}
    # természetes átfedések (ugyanaz a cikk két rovatban) csak egyszer szerepeljenek
    uniq: List[Item] = []
    seen: set = set()
    for it in items:
        key = (it.link or it.guid or "").casefold()
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)
    newest = None
    for it in uniq:
        dt = it.published_at or it.first_seen
        if dt and (newest is None or dt > newest):
            newest = dt
    build_date = rfc822(now)
    lines: List[str] = []
    lines.append('<?xml version="1.0" encoding="UTF-8"?>')
    lines.append(
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:media="http://search.yahoo.com/mrss/">'
    )
    lines.append("<channel>")
    lines.append(f"  <title>Összes feed – {len(sources)} forrás</title>")
    lines.append(f"  <link>{esc(url_attr(root))}</link>")
    lines.append(
        f"  <description>Összes magyar blog/híroldal egyetlen RSS feedben ({len(sources)} forrás)</description>"
    )
    lines.append("  <language>hu</language>")
    lines.append(f"  <lastBuildDate>{esc(build_date)}</lastBuildDate>")
    lines.append("  <generator>rssgen 0.1</generator>")
    lines.append(f'  <atom:link href="{esc(url_attr(self_url))}" rel="self" type="application/rss+xml"/>')
    for it in uniq:
        src = by_id.get(it.source_id)
        info = (src.title, feed_url_for(base_url, src.id)) if src else None
        lines.extend(_item_lines(it, now, info))
    lines.append("</channel>")
    lines.append("</rss>")
    lines.append("")
    return "\n".join(lines)


def _opml_group(s: Source) -> str:
    """Csoportnév: a forrás csoportja, vagy (ha nincs) a domain-márka."""
    if s.group:
        return s.group
    host = urlsplit(s.url).netloc.lower().split(":")[0]
    return domain_key(host) or host or "Egyéb"


def render_opml(sources: List[Source], base_url: str) -> str:
    groups: Dict[str, List[Source]] = {}
    for s in sources:
        groups.setdefault(_opml_group(s), []).append(s)
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<opml version="2.0">',
        "  <head>",
        "    <title>RSS feedek</title>",
        f"    <dateCreated>{esc(now)}</dateCreated>",
        "  </head>",
        "  <body>",
    ]

    def outline(s: Source, indent: str) -> None:
        lines.append(
            f'{indent}<outline type="rss" text="{esc(s.title)}" title="{esc(s.title)}" '
            f'xmlUrl="{esc(url_attr(feed_url_for(base_url, s.id)))}" htmlUrl="{esc(url_attr(s.url))}"/>'
        )

    for group in sorted(groups, key=lambda g: g.casefold()):
        lines.append(f'    <outline text="{esc(group)}" title="{esc(group)}">')
        for s in sorted(groups[group], key=lambda x: x.title.casefold()):
            outline(s, "      ")
        lines.append("    </outline>")
    lines += ["  </body>", "</opml>", ""]
    return "\n".join(lines)


def render_opml_flat(sources: List[Source], base_url: str) -> str:
    """Csoportok nélküli, lapos OPML (bizonyos olvasók/importálók ezt kedvelik)."""
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<opml version="2.0">',
        "  <head>",
        "    <title>RSS feedek (lapos)</title>",
        f"    <dateCreated>{esc(now)}</dateCreated>",
        "  </head>",
        "  <body>",
    ]
    for s in sorted(sources, key=lambda x: x.title.casefold()):
        lines.append(
            f'    <outline type="rss" text="{esc(s.title)}" title="{esc(s.title)}" '
            f'xmlUrl="{esc(url_attr(feed_url_for(base_url, s.id)))}" htmlUrl="{esc(url_attr(s.url))}"/>'
        )
    lines += ["  </body>", "</opml>", ""]
    return "\n".join(lines)


def render_status_json(sources: List[Source], states: Dict[str, Dict[str, Any]], base_url: str) -> str:
    entries = []
    ok = err = 0
    for s in sources:
        st = states.get(s.id) or {}
        if st.get("last_status") == "ok":
            ok += 1
        elif st.get("last_status") == "error":
            err += 1
        entries.append(
            {
                "id": s.id,
                "title": s.title,
                "group": s.group,
                "url": s.url,
                "mode": s.effective_mode,
                "feed_url": feed_url_for(base_url, s.id),
                "last_status": st.get("last_status"),
                "last_error": st.get("last_error"),
                "last_run_at": st.get("last_run_at"),
                "last_success_at": st.get("last_success_at"),
                "last_new_items": st.get("last_new_items", 0),
                "total_items": st.get("total_items", 0),
                "interval_minutes": st.get("interval_minutes") or s.base_interval,
                "next_run_at": st.get("next_run_at"),
            }
        )
    payload = {
        "generated_at": iso(utcnow()),
        "base_url": base_url,
        "feed_count": len(sources),
        "ok": ok,
        "error": err,
        "never_run": len(sources) - ok - err,
        "sources": entries,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def render_status_html(sources: List[Source], states: Dict[str, Dict[str, Any]], base_url: str) -> str:
    rows = []
    for s in sorted(sources, key=lambda x: (x.group or "~", x.title.casefold())):
        st = states.get(s.id) or {}
        status = st.get("last_status") or "–"
        err = st.get("last_error") or ""
        badge = {"ok": "ok", "error": "err"}.get(status, "new")
        rows.append(
            "<tr>"
            f"<td>{html.escape(s.group or '')}</td>"
            f"<td><a href=\"{html.escape(feed_url_for(base_url, s.id))}\">{html.escape(s.title)}</a></td>"
            f"<td>{html.escape(s.effective_mode)}</td>"
            f'<td><span class="b {badge}">{html.escape(status)}</span></td>'
            f"<td>{(st.get('last_new_items') or 0)}</td>"
            f"<td>{(st.get('total_items') or 0)}</td>"
            f"<td>{html.escape((st.get('last_success_at') or '')[:16].replace('T', ' '))}</td>"
            f"<td class=\"err\">{html.escape(err)}</td>"
            "</tr>"
        )
    body = "\n".join(rows)
    return f"""<!doctype html>
<html lang="hu"><head><meta charset="utf-8"><title>RSS feedek – státusz</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:2rem;color:#1a1a1a;background:#fafafa}}
h1{{font-size:1.3rem}} a{{color:#0b5cad}}
table{{border-collapse:collapse;width:100%;font-size:.85rem;background:#fff}}
th,td{{border-bottom:1px solid #e5e5e5;padding:.4rem .5rem;text-align:left;vertical-align:top}}
th{{background:#f0f0f0;position:sticky;top:0}}
.b{{display:inline-block;padding:.05rem .4rem;border-radius:.4rem;font-size:.75rem}}
.ok{{background:#d9f2dc;color:#155d22}} .err{{background:#fadada;color:#8a1414}} .new{{background:#eee;color:#555}}
td.err{{color:#8a1414;max-width:28rem;word-break:break-word}}
code{{background:#eee;padding:.1rem .3rem;border-radius:.2rem}}
</style></head><body>
<h1>RSS feedek – <a href="status.json">status.json</a> · <a href="opml.xml">opml.xml</a> · <a href="index.html">index</a></h1>
<p>{len(sources)} forrás · base URL: <code>{html.escape(base_url)}</code> · frissítve: {html.escape(iso(utcnow()) or '')}</p>
<table><thead><tr><th>Csoport</th><th>Feed</th><th>Mód</th><th>Státusz</th><th>Új</th><th>Össz</th><th>Utolsó siker</th><th>Hiba</th></tr></thead>
<tbody>
{body}
</tbody></table>
</body></html>
"""


def render_index_html(sources: List[Source], states: Dict[str, Dict[str, Any]], base_url: str) -> str:
    groups: Dict[str, List[Source]] = {}
    for s in sources:
        groups.setdefault(_opml_group(s), []).append(s)
    blocks = []
    for group in sorted(groups, key=lambda g: g.casefold()):
        items = []
        for s in sorted(groups[group], key=lambda x: x.title.casefold()):
            st = states.get(s.id) or {}
            status = st.get("last_status") or "még nem futott"
            items.append(
                f'<li><a href="feeds/{html.escape(s.id)}.xml">{html.escape(s.title)}</a> '
                f'<span class="meta">{html.escape(s.effective_mode)} · {html.escape(status)} · '
                f'{(st.get("total_items") or 0)} item</span></li>'
            )
        blocks.append(
            f"<h2>{html.escape(group)}</h2>\n<ul>\n" + "\n".join(items) + "\n</ul>"
        )
    return f"""<!doctype html>
<html lang="hu"><head><meta charset="utf-8"><title>RSS feedek</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="alternate" type="application/rss+xml" title="Összes feed" href="all.xml">
<style>
body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:2rem;color:#1a1a1a;background:#fafafa;max-width:60rem}}
a{{color:#0b5cad}} h2{{font-size:1rem;margin:1.4rem 0 .3rem}} ul{{margin:0;padding-left:1.2rem;columns:2}}
li{{margin:.15rem 0}} .meta{{color:#777;font-size:.78rem}}
</style></head><body>
<h1>RSS feedek</h1>
<p><a href="telefon.html"><strong>📱 Telefonos beállítás – egy link beillesztése</strong></a></p>
<p><a href="rss-feedek.opml">OPML – mind a {len(sources)} feed</a> · <a href="rss-feedek-flat.opml">lapos OPML (csoportok nélkül)</a> · <a href="all.xml">Egyetlen összesítő feed</a> · <a href="status.html">Státusz</a> · <a href="status.json">status.json</a></p>
{''.join(blocks)}
</body></html>
"""


def render_phone_html(sources: List[Source], base_url: str) -> str:
    all_url = all_feed_url_for(base_url)
    opml_url = opml_url_for(base_url)
    root = public_root(base_url)
    # a .opml kiterjesztésű fájlt text/x-opml típusként szolgálja ki a Pages,
    # ami az OPML-t URL-ről importáló appoknak kedvez
    opml_file_url = root + "/rss-feedek.opml"
    n = len(sources)
    return f"""<!doctype html>
<html lang="hu"><head><meta charset="utf-8"><title>Telefonos beállítás – RSS</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="alternate" type="application/rss+xml" title="Összes feed" href="all.xml">
<style>
body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:1.2rem;color:#1a1a1a;background:#fafafa;max-width:46rem}}
h1{{font-size:1.35rem}} h2{{font-size:1.05rem;margin:1.5rem 0 .4rem}}
.card{{background:#fff;border:1px solid #ddd;border-radius:.7rem;padding:.9rem 1rem;margin:.7rem 0}}
.url{{display:flex;gap:.5rem;align-items:stretch;flex-wrap:wrap;margin:.4rem 0}}
.url input{{flex:1 1 18rem;font:inherit;font-size:.95rem;padding:.5rem .6rem;border:1px solid #bbb;border-radius:.45rem;background:#f7f7f7}}
button{{font:inherit;padding:.5rem .9rem;border:0;border-radius:.45rem;background:#0b5cad;color:#fff;cursor:pointer}}
button.ok{{background:#177a2e}}
ol{{line-height:1.5}} li{{margin:.25rem 0}} code{{background:#eee;padding:.05rem .3rem;border-radius:.2rem}}
.note{{color:#555;font-size:.88rem}} a{{color:#0b5cad}}
</style></head><body>
<h1>📱 RSS a telefonra – egy link beillesztése</h1>
<p>Mind a <strong>{n}</strong> magyar blog / híroldal feedje elérhető innen. Válaszd az egyik módot:</p>

<div class="card">
<h2>1) Egyetlen link – ezt illeszd be az app „Feed hozzáadása / Add feed / Add URL” mezőjébe</h2>
<p>Az összesítő feed az összes ({n}) forrás legfrissebb cikkeit tartalmazza egyetlen feedben, és magától frissül.</p>
<div class="url"><input id="all" readonly value="{html.escape(all_url)}"><button onclick="copy('all',this)">Másolás</button></div>
<p class="note">Ez a legegyszerűbb: bármelyik RSS-olvasó elfogadja sima feed URL-ként.</p>
</div>

<div class="card">
<h2>2) Mind a {n} feed külön-külön (OPML) – csak OPML-importnál használd</h2>
<p><strong>Fontos:</strong> az OPML nem RSS feed, hanem {n} feed listája. Ha az „Add feed” mezőbe illeszted, az app egy <em>üres</em> feedet fog mutatni. Az app „Import OPML / OPML importálása” funkciójába kell tenni – vagy fájlként letölteni és megnyitni.</p>
<div class="url"><input id="opml" readonly value="{html.escape(opml_file_url)}"><button onclick="copy('opml',this)">Másolás</button></div>
<p class="note"><a href="{html.escape(opml_file_url)}" download="rss-feedek.opml"><strong>⬇ OPML fájl letöltése</strong></a> · <a href="{html.escape(root)}/rss-feedek-flat.opml">lapos OPML (csoportok nélkül)</a> · <a href="{html.escape(opml_url)}">opml.xml megnyitása</a> · ha az app „Import OPML from URL” opciót kínál, ott add meg a fenti linket. Az app ezután {n} külön feedet mutat, mindegyik a saját URL-jéről frissül.</p>
</div>

<h2>Beállítás lépésekben</h2>
<ol>
<li><strong>Egy feed:</strong> app → <strong>Feed hozzáadása / Add feed / +</strong> → illeszd be az 1) pont linkjét (<code>all.xml</code>) → mentés.</li>
<li><strong>{n} külön feed:</strong> app → <strong>Beállítások → Import OPML</strong> (vagy fájl megnyitása / megosztás az appnak) → válaszd a letöltött <code>rss-feedek.opml</code> fájlt. Ha az app kifejezetten „Import OPML from URL”-t kér, ott az OPML linket használd.</li>
<li>Kész – az app a saját ütemében frissíti a feedeket.</li>
</ol>
<p class="note">Ha az „Add feed” után egy <em>üres</em> feedet látsz, valószínűleg az OPML linket illesztetted be feedként: töröld, és helyette az 1) pont <code>all.xml</code> linkjét használd.</p>
<p class="note">A feedeket a GitHub Actions frissíti 15 percenként (a források 30 percenként), így nem kell a gépnek bekapcsolva lennie. Áttekintő oldal: <a href="{html.escape(root)}/index.html">{html.escape(root)}</a></p>
<script>
function copy(id, btn) {{
  const el = document.getElementById(id);
  const done = () => {{ const t = btn.textContent; btn.textContent = 'Másolva ✓'; btn.classList.add('ok'); setTimeout(() => {{ btn.textContent = t; btn.classList.remove('ok'); }}, 1500); }};
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    navigator.clipboard.writeText(el.value).then(done).catch(() => {{ el.select(); document.execCommand('copy'); done(); }});
  }} else {{ el.select(); document.execCommand('copy'); done(); }}
}}
</script>
</body></html>
"""


def write_if_changed(path: Path, content: str) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8")
    try:
        if path.exists() and path.read_bytes() == data:
            return False
    except OSError:
        pass
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    return True
