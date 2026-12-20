from __future__ import annotations

import html as html_lib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qsl, urlsplit
from xml.sax.saxutils import escape as xml_escape

import trafilatura
from selectolax.lexbor import LexborHTMLParser

from .models import Source
from .util import (
    collapse_ws,
    domain_key,
    host_of,
    normalize_url,
    parse_datetime,
    slugify,
    truncate,
    utcnow,
)

ARTICLE_TYPES = {
    "article", "newsarticle", "blogposting", "reportagenewsarticle",
    "reviewnewsarticle", "scholarlyarticle", "techarticle", "liveblogposting",
    "socialmediaposting", "analysisnewsarticle", "opinionnewsarticle",
    "backgroundnewsarticle", "advertisercontentarticle", "satiricalarticle",
    "medicalscholarlyarticle", "blog", "posting",
}

ASSET_EXTENSIONS = (
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".bmp", ".avif",
    ".pdf", ".zip", ".rar", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".mp3", ".mp4", ".m4a", ".ogg", ".wav", ".mov", ".avi", ".mkv", ".webm",
    ".css", ".js", ".json", ".xml", ".rss", ".atom", ".woff", ".woff2", ".ttf",
)

NON_ARTICLE_SEGMENTS = {
    "tag", "tags", "cimke", "cimkek", "author", "authors", "szerzo", "szerzok",
    "page", "oldal", "search", "kereses", "feed", "rss", "atom", "wp-admin",
    "wp-login", "wp-json", "login", "bejelentkezes", "regisztracio", "kosar",
    "cart", "account", "fiok", "impresszum", "kapcsolat", "contact", "adatvedelem",
    "cookie", "cookies", "sitemap", "robots.txt", "members-area", "members",
    "profile", "profiles", "user", "users", "signin", "signup", "oauth", "logout",
    "aszf", "adatvedelem", "adatkezeles", "impresszum", "mediaajanlat", "elofizetes",
    "newsletter", "feliratkozas", "kapcsolat", "rolunk", "gyik", "sutik",
    "ad", "ads", "adv", "hirdetes", "banner", "tamogatas",
}

META_PUBLISHED = (
    "article:published_time", "og:published_time", "datepublished", "date",
    "pubdate", "pub_date", "publish-date", "publishdate", "dc.date.issued",
    "dcterms.created", "dcterms.issued", "sailthru.date", "parsely-pub-date",
    "article:published", "citation_publication_date", "citation_date",
    "originalpublicationdate", "datepublished",
)
META_MODIFIED = (
    "article:modified_time", "og:updated_time", "datemodified", "last-modified",
    "lastmod", "dcterms.modified", "sailthru.date.modified", "article:modified",
)
AUTHOR_META = (
    "author", "article:author", "parsely-author", "sailthru.author",
    "dc.creator", "dcterms.creator", "citation_author", "article:author_name",
)
AUTHOR_SELECTORS = (
    '[itemprop="author"] [itemprop="name"]', '[itemprop="author"]',
    '[rel="author"]', '.author', '.byline', '.szerzo', '.cikk-szerzo',
    '.article-author', '.post-author', '[class*="author"] a', '[class*="byline"]',
    '[class*="szerzo"]', '[class*="author"]', '[class*="byline"]',
    'h4.media-heading', '.media-heading',
)
CONTENT_CONTAINERS = (
    '[itemprop="articleBody"]', "article", "main", ".entry-content",
    ".post-content", ".article-content", ".article-body", ".article__body",
    ".cikk-tartalom", ".content", "#content", '[role="main"]',
)

BOILERPLATE_RE = re.compile(
    r"(^|[\s_-])(share|sharing|social|related|related-posts|related-articles|"
    r"newsletter|subscribe|advertisement|advert|ads|banner|cookie|cookies|"
    r"comment|comments|comment-list|breadcrumb|breadcrumbs|pagination|pager|"
    r"promo|cta|tag-list|tags-list|author-box|authorbio|author-bio)([\s_-]|$)",
    re.I,
)

_CLEAN_SELECTOR = (
    "script, style, noscript, form, nav, aside, footer, svg, canvas, button, "
    "select, textarea, input, dialog, template"
)


# ---------------------------------------------------------------------------
# JSON-LD
# ---------------------------------------------------------------------------

def _parse_jsonld_script(raw: str) -> List[Any]:
    s = (raw or "").strip()
    if not s:
        return []
    s = re.sub(r"^\s*<!--", "", s)
    s = re.sub(r"-->\s*$", "", s)
    s = re.sub(r"^\s*//\s*<!\[CDATA\[", "", s)
    s = re.sub(r"//\s*\]\]>\s*$", "", s)
    s = re.sub(r"^\s*<!\[CDATA\[", "", s)
    s = re.sub(r"\]\]>\s*$", "", s)
    s = s.strip()
    if not s:
        return []
    try:
        data = json.loads(s)
        return data if isinstance(data, list) else [data]
    except (json.JSONDecodeError, ValueError):
        pass
    out: List[Any] = []
    decoder = json.JSONDecoder()
    idx = 0
    while idx < len(s):
        m = re.search(r"[\[{]", s[idx:])
        if not m:
            break
        start = idx + m.start()
        try:
            obj, end = decoder.raw_decode(s[start:])
            out.append(obj)
            idx = start + end
        except (json.JSONDecodeError, ValueError):
            idx = start + 1
    if not out:
        cleaned = re.sub(r",\s*([}\]])", r"\1", s)
        try:
            data = json.loads(cleaned)
            out = data if isinstance(data, list) else [data]
        except (json.JSONDecodeError, ValueError):
            pass
    return out


def _flatten_ld(obj: Any, out: List[Dict[str, Any]]) -> None:
    if isinstance(obj, list):
        for item in obj:
            _flatten_ld(item, out)
    elif isinstance(obj, dict):
        out.append(obj)
        graph = obj.get("@graph")
        if graph is not None:
            _flatten_ld(graph, out)


def iter_ld_objects(source: Any) -> List[Dict[str, Any]]:
    tree = source if isinstance(source, LexborHTMLParser) else LexborHTMLParser(source or "")
    out: List[Dict[str, Any]] = []
    for node in tree.css('script[type="application/ld+json"], script[type="application/json+ld"]'):
        for parsed in _parse_jsonld_script(node.text() or ""):
            _flatten_ld(parsed, out)
    return out


def _ld_types(obj: Dict[str, Any]) -> List[str]:
    t = obj.get("@type")
    if isinstance(t, str):
        return [t.lower()]
    if isinstance(t, list):
        return [str(x).lower() for x in t]
    return []


def find_article_ld(objs: Iterable[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    best = None
    for obj in objs:
        types = _ld_types(obj)
        if any(t in ARTICLE_TYPES for t in types):
            if obj.get("headline") or obj.get("datePublished") or obj.get("articleBody"):
                # a legrészletesebb (leggyakrabban NewsArticle/BlogPosting) nyer
                if best is None or len(json.dumps(obj, default=str)) > len(json.dumps(best, default=str)):
                    best = obj
    return best


def _ld_name(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        return collapse_ws(value) or None
    if isinstance(value, dict):
        name = value.get("name") or value.get("givenName")
        if name:
            return collapse_ws(str(name)) or None
        return None
    if isinstance(value, list):
        names = [n for n in (_ld_name(v) for v in value) if n]
        return ", ".join(dict.fromkeys(names)) or None
    return None


def _ld_url(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        u = value.get("url") or value.get("contentUrl") or value.get("@id")
        return _ld_url(u)
    if isinstance(value, list):
        for v in value:
            u = _ld_url(v)
            if u:
                return u
    return None


# ---------------------------------------------------------------------------
# Meta segédek
# ---------------------------------------------------------------------------

def _meta_map(tree: LexborHTMLParser) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for node in tree.css("meta"):
        a = node.attrs
        key = (a.get("property") or a.get("name") or a.get("itemprop") or "").strip().lower()
        content = (a.get("content") or "").strip()
        if key and content and key not in out:
            out[key] = content
    return out


def _meta_get(meta: Dict[str, str], *keys: str) -> Optional[str]:
    for k in keys:
        v = meta.get(k)
        if v:
            return v
    return None


# ---------------------------------------------------------------------------
# HTML tisztítás, URL-abszolutizálás
# ---------------------------------------------------------------------------

_SRCSET_SPLIT = re.compile(r",\s*(?=(?:https?:)?//|/|[a-zA-Z0-9_.-]+/)")


def _absolutize_srcset(value: str, base_url: str) -> str:
    out = []
    for part in _SRCSET_SPLIT.split(value or ""):
        part = part.strip()
        if not part:
            continue
        bits = part.split(None, 1)
        url = normalize_url(bits[0], base_url)
        if not url:
            continue
        out.append(url + ((" " + bits[1]) if len(bits) > 1 else ""))
    return ", ".join(out)


def html_to_text(html: str) -> str:
    if not html:
        return ""
    tree = LexborHTMLParser(f"<html><body><div id='__txt'>{html}</div></body></html>")
    node = tree.css_first("#__txt")
    if node is None:
        return ""
    return collapse_ws(node.text(separator=" "))


def clean_content_html(html: str, base_url: str) -> Tuple[str, List[str]]:
    """Tartalom-HTML: URL-ek abszolúttá, lazy képek elővétele, boilerplate levágás.

    Visszaad: (tisztított HTML, a tartalomban talált képek URL-jei).
    """
    if not html or not html.strip():
        return "", []
    html = re.sub(r"<graphic\b", "<img", html, flags=re.I)
    html = re.sub(r"</graphic\s*>", "", html, flags=re.I)
    tree = LexborHTMLParser(f"<html><body><div id='__root'>{html}</div></body></html>")
    root = tree.css_first("#__root")
    if root is None:
        return "", []
    for node in list(root.css(_CLEAN_SELECTOR)):
        node.decompose()
    for node in list(root.css("[class], [id]")):
        try:
            ident = " ".join(filter(None, [node.attrs.get("class"), node.attrs.get("id")]))
        except Exception:
            continue
        if ident and BOILERPLATE_RE.search(ident):
            txt = node.text() or ""
            if len(txt) < 500:
                node.decompose()

    images: List[str] = []

    def remember(url: str) -> str:
        u = normalize_url(url, base_url)
        if u and u not in images:
            images.append(u)
        return u

    for node in list(root.css("img")):
        a = node.attrs
        src = html_lib.unescape(a.get("src") or "")
        lazy = html_lib.unescape(
            a.get("data-src") or a.get("data-lazy-src") or a.get("data-original")
            or a.get("data-url") or a.get("data-lazyload") or ""
        )
        low_src = src.strip().lower()
        if lazy and (not src or low_src.startswith("data:") or "blank" in low_src or "placeholder" in low_src or "spacer" in low_src or "loading" in low_src):
            src = lazy
        srcset_raw = html_lib.unescape(a.get("srcset") or a.get("data-srcset") or "")
        srcset = _absolutize_srcset(srcset_raw, base_url) if srcset_raw else ""
        if not src and srcset:
            src = srcset.split(",")[0].strip().split(" ")[0]
        u = remember(src) if src else ""
        if u:
            a["src"] = u
            a["alt"] = a.get("alt") or ""
            if srcset:
                a["srcset"] = srcset
        else:
            node.decompose()
            continue
        w = (a.get("width") or "").strip().lower()
        h = (a.get("height") or "").strip().lower()
        if w in ("1", "0") and h in ("1", "0"):
            node.decompose()
            continue
        if low_src.startswith("data:image") and not lazy:
            node.decompose()

    for node in root.css("a[href]"):
        raw = html_lib.unescape((node.attrs.get("href") or "").strip())
        if not raw:
            continue
        low = raw.lower()
        if low.startswith(("javascript:", "data:")):
            del node.attrs["href"]
            continue
        if low.startswith(("mailto:", "tel:", "#")):
            continue
        u = normalize_url(raw, base_url)
        if u:
            node.attrs["href"] = u

    for tag, attrs in (
        ("source", ("src", "srcset")),
        ("video", ("src", "poster")),
        ("audio", ("src",)),
        ("iframe", ("src",)),
    ):
        for node in root.css(", ".join(f"{tag}[{at}]" for at in attrs)):
            for at in attrs:
                raw = node.attrs.get(at)
                if not raw:
                    continue
                if at.endswith("srcset"):
                    fixed = _absolutize_srcset(raw, base_url)
                else:
                    fixed = normalize_url(raw, base_url)
                if fixed:
                    node.attrs[at] = fixed

    out = root.inner_html or ""
    return out.strip(), images


# ---------------------------------------------------------------------------
# Cikk-kinyerés
# ---------------------------------------------------------------------------

@dataclass
class ArticleData:
    url: str
    title: str = ""
    content_html: str = ""
    summary: str = ""
    author: Optional[str] = None
    published_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    categories: List[str] = field(default_factory=list)
    image_url: Optional[str] = None
    images: List[str] = field(default_factory=list)
    raw_html: str = ""


def _clean_text(value: Any, max_len: int = 300) -> Optional[str]:
    if value is None:
        return None
    text = collapse_ws(str(value))
    if not text:
        return None
    return text[:max_len]


def _author_clean(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    text = collapse_ws(value)
    text = re.sub(
        r"^(szerz[őo]|író|irta|írta|by|author|fotó|foto)\s*[:\-–]\s*",
        "", text, flags=re.I,
    ).strip()
    if not text or len(text) > 120:
        return None
    if text.lower().startswith(("http://", "https://", "www.")):
        return None
    return text


def _valid_date(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    now = utcnow()
    if dt.year < 1995 or dt > now + timedelta(days=2):
        return None
    return dt


def _extract_author(tree: LexborHTMLParser, meta: Dict[str, str], ld: Dict[str, Any], source: Optional[Source]) -> Optional[str]:
    for v in ld.get("author"), ld.get("creator"), ld.get("contributor"):
        name = _ld_name(v)
        if name:
            cleaned = _author_clean(name)
            if cleaned:
                return cleaned
    for key in AUTHOR_META:
        val = meta.get(key)
        if val:
            if val.lower().startswith(("http://", "https://")):
                continue
            cleaned = _author_clean(val)
            if cleaned:
                return cleaned
    selectors: List[str] = []
    if source and source.author_selector:
        selectors.append(source.author_selector)
    selectors.extend(AUTHOR_SELECTORS)
    for sel in selectors:
        try:
            node = tree.css_first(sel)
        except Exception:
            continue
        if node is None:
            continue
        val = node.attrs.get("content") or node.text() or ""
        cleaned = _author_clean(val)
        if cleaned:
            return cleaned
    return None


def _date_candidates(
    tree: LexborHTMLParser,
    meta: Dict[str, str],
    ld: Dict[str, Any],
    ld_keys: Tuple[str, ...],
    meta_keys: Tuple[str, ...],
    selectors: List[str],
    url: str,
    is_published: bool,
) -> Optional[datetime]:
    values: List[Any] = []
    for key in ld_keys:
        if ld.get(key):
            values.append(ld[key])
    for key in meta_keys:
        if meta.get(key):
            values.append(meta[key])
    date_selectors = list(selectors) + [
        ".datum", ".date", ".cikk-datum", ".published", ".pubdate",
        '[class*="datum"]', '[class*="publish-date"]', '[class*="post-date"]',
    ]
    for sel in date_selectors:
        try:
            nodes = tree.css(sel)
        except Exception:
            continue
        for node in nodes[:3]:
            values.append(node.attrs.get("datetime") or node.attrs.get("content") or node.text())
    for node in tree.css('[itemprop="datePublished"], time[datetime], time'):
        values.append(node.attrs.get("datetime") or node.attrs.get("content") or node.text())
    if is_published:
        # URL-ből dátum: /2024/05/12/ vagy /2024-05-12/
        m = re.search(r"/(20\d{2})[/-](\d{1,2})[/-](\d{1,2})(?:[/-]|$)", url)
        if m:
            try:
                values.append(datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc))
            except ValueError:
                pass
    for val in values:
        if isinstance(val, dict) and "@value" in val:
            val = val["@value"]
        if not isinstance(val, (str, datetime, int, float)):
            continue
        dt = _valid_date(parse_datetime(val))
        if dt:
            return dt
    if is_published:
        dt = _hungarian_date_from_text(tree)
        if dt:
            return dt
    return None


HU_MONTHS = {
    "január": 1, "február": 2, "március": 3, "április": 4, "május": 5,
    "június": 6, "július": 7, "augusztus": 8, "szeptember": 9,
    "október": 10, "november": 11, "december": 12,
}


def _hungarian_date_from_text(tree: LexborHTMLParser) -> Optional[datetime]:
    """Magyar nyelvű dátum a lap tetejéről (pl. "2026. december 11.")."""
    try:
        text = tree.body.text() if tree.body is not None else ""
    except Exception:
        return None
    head = collapse_ws(text or "")[:12000]
    m = re.search(
        r"(20\d{2})\.\s*(január|február|március|április|május|június|július|augusztus|szeptember|október|november|december)\s+(\d{1,2})\.",
        head, re.I,
    )
    if m:
        try:
            return datetime(int(m.group(1)), HU_MONTHS[m.group(2).lower()], int(m.group(3)), tzinfo=timezone.utc)
        except (ValueError, KeyError):
            pass
    m = re.search(r"(20\d{2})\.\s*(\d{1,2})\.\s*(\d{1,2})\.", head)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def _extract_categories(tree: LexborHTMLParser, meta: Dict[str, str], ld: Dict[str, Any]) -> List[str]:
    raw: List[str] = []
    section = ld.get("articleSection")
    if isinstance(section, str):
        raw.append(section)
    elif isinstance(section, list):
        raw.extend(str(s) for s in section)
    keywords = ld.get("keywords")
    if isinstance(keywords, str):
        raw.extend(keywords.split(","))
    elif isinstance(keywords, list):
        raw.extend(str(k) for k in keywords)
    for key in ("article:tag", "keywords", "news_keywords", "parsely-tags", "sailthru.tags"):
        val = meta.get(key)
        if val:
            raw.extend(val.split(","))
    for node in tree.css('a[rel="tag"], [class*="tags"] a, [class*="cimke"] a'):
        raw.append(node.text() or "")
    out: List[str] = []
    seen = set()
    for item in raw:
        c = collapse_ws(item).strip(" ,;#")
        if not c or len(c) > 50:
            continue
        low = c.lower()
        if low in seen or low in ("főoldal", "home", "cikkek", "hirek", "hírek"):
            continue
        seen.add(low)
        out.append(c)
        if len(out) >= 8:
            break
    return out


def _extract_image_url(meta: Dict[str, str], ld: Dict[str, Any], tree: LexborHTMLParser, base_url: str) -> Optional[str]:
    candidates = [
        _ld_url(ld.get("image")),
        _meta_get(meta, "og:image:secure_url", "og:image:url", "og:image", "twitter:image", "twitter:image:src", "image", "thumbnailUrl", "thumbnail"),
    ]
    for node in tree.css('link[rel="image_src"]'):
        candidates.append(node.attrs.get("href"))
    for cand in candidates:
        if cand:
            u = normalize_url(cand, base_url)
            if u:
                return u
    return None


def _trafilatura_html(html: str, url: str) -> str:
    try:
        out = trafilatura.extract(
            html,
            url=url,
            output_format="html",
            include_images=True,
            include_links=True,
            include_tables=True,
            include_formatting=True,
            favor_recall=True,
            with_metadata=False,
            deduplicate=True,
        )
    except Exception:
        return ""
    if not out:
        return ""
    m = re.search(r"<body[^>]*>(.*)</body>", out, re.S | re.I)
    if m:
        out = m.group(1)
    return out


def _pick_container(tree: LexborHTMLParser, selector: Optional[str]) -> Tuple[Optional[Any], bool]:
    if selector:
        try:
            node = tree.css_first(selector)
        except Exception:
            node = None
        if node is not None:
            return node, True
    best = None
    best_len = 0
    for sel in CONTENT_CONTAINERS:
        try:
            node = tree.css_first(sel)
        except Exception:
            continue
        if node is None:
            continue
        n = len(node.text() or "")
        if n > best_len:
            best, best_len = node, n
    return best, False


def clean_title(raw: str, source: Optional[Source], url: str) -> str:
    """Cím tisztítása: site-prefix/suffix (pl. "Jelenkor | Laokoón ordítása") eltávolítása."""
    title = collapse_ws(raw or "")
    if not title:
        return ""
    parts = [p.strip() for p in re.split(r"\s+[|–—\-]\s+", title) if p.strip()]
    if len(parts) > 1:
        site_tokens = set()
        if source:
            for t in re.split(r"\s+[|–—\-]\s+|\s+", source.title or ""):
                t = t.strip().casefold()
                if t:
                    site_tokens.add(t)
        host = (urlsplit(url).hostname or "").lower().split(".")
        for h in host[:2]:
            if h and h not in ("www", "http", "https"):
                site_tokens.add(h)
        kept = [p for p in parts if p.casefold() not in site_tokens]
        if kept and len(kept) < len(parts):
            title = max(kept, key=len)
        else:
            # nincs ismert site-név: ha az egyik rész egyetlen rövid szó, az a site-név
            if len(parts[-1]) <= 15 and " " not in parts[-1] and len(parts[-1]) < len(parts[0]):
                title = " ".join(parts[:-1])
            elif len(parts[0]) <= 15 and " " not in parts[0] and len(parts[0]) < len(parts[-1]):
                title = " ".join(parts[1:])
            else:
                title = title
    title = re.sub(r"\s+[|–—\-]\s+[^|–—\-]{2,40}$", "", title).strip() or title
    return collapse_ws(title)


GENERIC_HEADINGS = {
    "bejelentkezés", "belépés", "login", "sign in", "access denied", "404",
    "page not found", "hiba", "error", "kosár", "cart", "keresés", "search",
    "hozzászólás", "komment", "megosztás",
}


def _pick_main_heading(tree: LexborHTMLParser) -> str:
    """A cikk főcíme: előnyben a cikken belüli h1, kiszűrve a modál/UI címeket."""
    for sel in ("article h1", "main h1", "[itemprop='headline']", "h1"):
        try:
            nodes = tree.css(sel)
        except Exception:
            continue
        vals: List[str] = []
        for n in nodes:
            v = collapse_ws(n.text() or "")
            if v and v.casefold() not in GENERIC_HEADINGS:
                vals.append(v)
        if vals:
            return vals[0] if sel != "h1" else max(vals, key=len)
    return ""


def extract_article(html: str, url: str, source: Optional[Source] = None) -> ArticleData:
    tree = LexborHTMLParser(html or "")
    objs = iter_ld_objects(tree)
    ld = find_article_ld(objs) or {}
    meta = _meta_map(tree)
    url = normalize_url(url) or url

    ld_headline = _ld_name(ld.get("headline"))
    ld_name = _ld_name(ld.get("name")) if _ld_types(ld) and any(t in ARTICLE_TYPES for t in _ld_types(ld)) else None
    og_title = _meta_get(meta, "og:title", "twitter:title")
    h1 = _pick_main_heading(tree)
    title = ""
    chosen = ld_headline or ld_name or og_title or ""
    if chosen and h1 and not ld_headline:
        a, b = chosen.casefold(), h1.casefold()
        # ha az og:title és a főcím nem tartalmazza egymást, a főcím a valódi cikkcím
        # (a generikus oldal-leíró og:title gyakori hiba)
        if len(h1) >= 8 and a not in b and b not in a:
            chosen = h1
    if not chosen and h1:
        chosen = h1
    if not chosen and tree.css_first("title") is not None:
        chosen = collapse_ws(tree.css_first("title").text() or "")
    title = clean_title(chosen, source, url)

    author = _extract_author(tree, meta, ld, source)
    selectors: List[str] = []
    if source and source.date_selector:
        selectors.append(source.date_selector)
    published_at = _date_candidates(
        tree, meta, ld,
        ("datePublished", "dateCreated", "uploadDate", "originalPublicationDate"),
        META_PUBLISHED, selectors, url, True,
    )
    updated_at = _date_candidates(
        tree, meta, ld,
        ("dateModified",), META_MODIFIED, selectors, url, False,
    )
    if updated_at and published_at and updated_at < published_at:
        updated_at = published_at
    categories = _extract_categories(tree, meta, ld)
    image_url = _extract_image_url(meta, ld, tree, url)

    # --- tartalom ---
    traf = _trafilatura_html(html, url)
    traf_clean, traf_imgs = clean_content_html(traf, url)
    container, forced = _pick_container(tree, source.article_selector if source else None)
    raw_clean, raw_imgs = ("", [])
    if container is not None:
        raw_clean, raw_imgs = clean_content_html(container.inner_html or "", url)
    tlen = len(html_to_text(traf_clean))
    rlen = len(html_to_text(raw_clean))
    if forced and rlen > 0:
        content, content_imgs = raw_clean, raw_imgs
    elif tlen >= 200 and (rlen == 0 or tlen >= 0.6 * rlen):
        content, content_imgs = traf_clean, traf_imgs
    elif rlen >= 150:
        content, content_imgs = raw_clean, raw_imgs
    elif tlen >= 60:
        content, content_imgs = traf_clean, traf_imgs
    elif tree.body is not None:
        body_html = tree.body.inner_html or ""
        content, content_imgs = clean_content_html(body_html, url)
    else:
        content, content_imgs = "", []
    if not content:
        # végső eset: sima szöveg
        text = html_to_text(html)
        if text:
            content = "".join(f"<p>{xml_escape(p)}</p>" for p in re.split(r"(?<=[.!?])\s+", text) if p)
            content_imgs = []

    images: List[str] = []
    for u in ([image_url] if image_url else []) + content_imgs + traf_imgs + raw_imgs:
        if u and u not in images:
            images.append(u)

    summary = _meta_get(meta, "og:description", "twitter:description", "description") or _ld_name(ld.get("description")) or ""
    summary = truncate(summary, 400) if summary else truncate(html_to_text(content), 300)

    return ArticleData(
        url=url,
        title=title[:300],
        content_html=content,
        summary=summary,
        author=author,
        published_at=published_at,
        updated_at=updated_at,
        categories=categories,
        image_url=image_url or (images[0] if images else None),
        images=images[:20],
        raw_html=html or "",
    )


# ---------------------------------------------------------------------------
# Listaoldal-kinyerés
# ---------------------------------------------------------------------------

@dataclass
class Candidate:
    url: str
    title: str = ""


def _is_asset(url: str) -> bool:
    path = urlsplit(url).path.lower()
    return path.endswith(ASSET_EXTENSIONS)


_PAGINATION_SEG_RE = re.compile(r"^(page|oldal|p|lap)[:\-]?\d+$", re.I)


def _is_pagination(url: str) -> bool:
    p = urlsplit(url)
    segs = [s for s in p.path.split("/") if s]
    if any(_PAGINATION_SEG_RE.match(s) for s in segs):
        return True
    for k, v in parse_qsl(p.query, keep_blank_values=True):
        if k.lower() in ("page", "oldal", "paged", "p") and v.strip().isdigit():
            return True
    return False


def _same_site(url: str, source_url: str) -> bool:
    return domain_key(host_of(url)) == domain_key(host_of(source_url))


def _path_pattern(url: str) -> str:
    p = urlsplit(url)
    norm: List[str] = []
    for seg in [s for s in p.path.split("/") if s]:
        low = seg.lower()
        if seg.isdigit():
            norm.append("{n}")
        elif re.search(r"\d", seg) or len(seg) >= 14 or ("-" in seg and len(seg) >= 8):
            norm.append("{slug}")
        else:
            norm.append(low)
    q = "&".join(sorted({k for k, _ in parse_qsl(p.query, keep_blank_values=True)}))
    return p.netloc.lower() + "/" + "/".join(norm) + (("?" + q) if q else "")


def _clean_hint(text: Optional[str]) -> str:
    t = collapse_ws(text or "")
    t = re.sub(r"^[»›→•\s]+|[»›→•\s]+$", "", t)
    return t[:200]


def _ld_list_urls(objs: Iterable[Dict[str, Any]]) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []

    def add(u: Optional[str], name: Optional[str]) -> None:
        if u and isinstance(u, str) and u.strip().lower().startswith(("http://", "https://")):
            out.append((u.strip(), _clean_hint(name)))

    def walk_items(items: Any) -> None:
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            return
        for it in items:
            if not isinstance(it, dict):
                continue
            name = it.get("name") or it.get("headline")
            url = it.get("url")
            if not url and isinstance(it.get("item"), dict):
                url = it["item"].get("url") or it["item"].get("@id")
                name = name or it["item"].get("headline") or it["item"].get("name")
            if isinstance(url, dict):
                url = url.get("@id") or url.get("url")
            add(url if isinstance(url, str) else None, name)
            if it.get("itemListElement"):
                walk_items(it["itemListElement"])

    for obj in objs:
        types = _ld_types(obj)
        if "itemlist" in types:
            walk_items(obj.get("itemListElement"))
        for key in ("blogPost", "blogPosts", "mainEntity", "hasPart"):
            if key in obj and isinstance(obj[key], (list, dict)):
                val = obj[key]
                if isinstance(val, dict) and val.get("@type") in ("Blog", "ItemList"):
                    walk_items(val.get("blogPost") or val.get("itemListElement"))
                elif isinstance(val, list):
                    for it in val:
                        if isinstance(it, dict):
                            url = it.get("url") or it.get("@id")
                            add(url if isinstance(url, str) else None, it.get("headline") or it.get("name"))
                elif isinstance(val, dict) and val.get("url"):
                    add(val.get("url"), val.get("headline") or val.get("name"))
    return out


def _heuristic_anchors(tree: LexborHTMLParser, source_url: str) -> List[LexborHTMLParser]:
    roots = []
    for sel in ("main", '[role="main"]', "#content", ".site-content", ".entry-content", ".content", "article", "body"):
        try:
            node = tree.css_first(sel)
        except Exception:
            continue
        if node is not None:
            roots.append(node)
    best_root = None
    best_score = -1
    for root in roots:
        anchors = root.css("a[href]")
        score = sum(1 for a in anchors if not _is_asset((a.attrs.get("href") or "")))
        if score > best_score:
            best_root, best_score = root, score
        if root.tag in ("main", '[role="main"]') and score >= 5:
            break
    if best_root is None:
        best_root = tree.body or tree.root
    return best_root.css("a[href]") if best_root is not None else []


def _link_ok(u: str, source_url: str) -> bool:
    src = normalize_url(source_url) or source_url
    if not u or not u.startswith(("http://", "https://")):
        return False
    if not _same_site(u, source_url) or _is_asset(u) or _is_pagination(u):
        return False
    if u.casefold() == src.casefold():
        return False
    up, sp = urlsplit(u), urlsplit(src)
    if up.path.rstrip("/").lower() == sp.path.rstrip("/").lower():
        return False  # ugyanaz a path, csak más query -> kategóriaváltó link, nem cikk
    segs = [seg.lower() for seg in up.path.split("/") if seg]
    if not segs or any(seg in NON_ARTICLE_SEGMENTS for seg in segs):
        return False
    # az oldal saját "névjegye" (pl. /cikkek/magyar-konyha-online) ne legyen cikk
    host = up.netloc.lower().split(":")[0]
    labels = [x for x in host.split(".") if x and x != "www"]
    brand = labels[-2] if len(labels) >= 2 else (labels[0] if labels else "")
    if brand:
        brand_key = re.sub(r"[^a-z0-9]", "", slugify(brand))
        last_key = re.sub(r"[^a-z0-9]", "", slugify(segs[-1]))
        if brand_key and last_key == brand_key:
            return False
    return True


def _heuristic_candidates(tree: LexborHTMLParser, source_url: str) -> List[Candidate]:
    anchors = _heuristic_anchors(tree, source_url)
    clusters: Dict[str, Dict[str, str]] = {}
    for a in anchors:
        href = html_lib.unescape(a.attrs.get("href") or "")
        if not href or href.strip().lower().startswith(("javascript:", "mailto:", "tel:", "#")):
            continue
        u = normalize_url(href, source_url)
        if not u or not _link_ok(u, source_url):
            continue
        hint = a.text() or a.attrs.get("title") or ""
        if not hint.strip():
            img = a.css_first("img[alt]")
            if img is not None:
                hint = img.attrs.get("alt") or ""
        cluster = clusters.setdefault(_path_pattern(u), {})
        if u not in cluster or (not cluster[u] and hint):
            cluster[u] = _clean_hint(hint)

    def rank(item):
        key, urls = item
        has_query = 1 if "?" in key else 0
        return (has_query, -len(urls), -len(urlsplit(next(iter(urls))).path))

    def depth(key: str) -> int:
        segs = [x for x in key.split("?")[0].split("/") if x]
        return max(0, len(segs) - 1)

    ranked = sorted(clusters.items(), key=rank)

    def big_enough(key: str, urls: Dict[str, str]) -> bool:
        # egy szegmenses útvonal (pl. mindsetpszichologia.hu/<slug>) is lehet valódi cikklista,
        # de kisebb (oldalsáv/footer) klaszternél csak sok találat esetén fogadjuk el
        return len(urls) >= (5 if depth(key) == 1 else 3)

    # 1) a legnagyobb, cikknek látszó klaszter (multi- és single-segment vegyesen)
    for key, urls in ranked:
        if big_enough(key, urls):
            return [Candidate(url=u, title=h) for u, h in urls.items()][:60]
    # 2) lazított: kevés, de több szegmenses találat (pl. ritka kategória)
    for key, urls in ranked:
        if depth(key) >= 2 and len(urls) >= 2:
            return [Candidate(url=u, title=h) for u, h in urls.items()][:60]
    return []


def extract_list_candidates(html: str, source_url: str, source: Optional[Source] = None) -> List[Candidate]:
    tree = LexborHTMLParser(html or "")
    source_url = normalize_url(source_url) or source_url
    source_key = source_url.casefold()

    # 1) kézi szelektor: a felhasználó által megadott linkeket elfogadjuk
    if source and source.list_selector:
        out: List[Candidate] = []
        seen = set()
        try:
            nodes = tree.css(source.list_selector)
        except Exception:
            nodes = []
        for node in nodes:
            anchor_nodes = [node] if node.tag == "a" and node.attrs.get("href") else list(node.css("a[href]"))
            for a in anchor_nodes:
                u = normalize_url(html_lib.unescape(a.attrs.get("href") or ""), source_url)
                if not u or not u.startswith(("http://", "https://")) or _is_asset(u):
                    continue
                key = u.casefold()
                if key == source_key or key in seen:
                    continue
                seen.add(key)
                hint = a.text() or a.attrs.get("title") or ""
                if not hint.strip():
                    img = a.css_first("img[alt]")
                    if img is not None:
                        hint = img.attrs.get("alt") or ""
                out.append(Candidate(url=u, title=_clean_hint(hint)))
        return out[:60]

    # 2) heurisztika: ismétlődő linkminta a fő tartalmi részen (ez a megbízhatóbb)
    heur = [c for c in _heuristic_candidates(tree, source_url) if _link_ok(c.url, source_url)]
    if len(heur) >= 3:
        return heur

    # 3) JSON-LD ItemList kiegészítés / fallback
    out: List[Candidate] = []
    seen: set = set()

    def push(cands: List[Candidate]) -> None:
        for c in cands:
            u = normalize_url(html_lib.unescape(c.url), source_url)
            if not u or u.casefold() in seen or not _link_ok(u, source_url):
                continue
            seen.add(u.casefold())
            out.append(Candidate(url=u, title=_clean_hint(c.title)))

    ld_cands: List[Candidate] = []
    for u, name in _ld_list_urls(iter_ld_objects(tree)):
        ld_cands.append(Candidate(url=u, title=name))
    push(ld_cands)
    push(heur)

    if out:
        return out[:60]
    # 4) végső tartalék: ha a heurisztika sem talált 3-as klasztert, a nyers linkekből
    #    a leghosszabb útvonalú, cikknek látszó linkek (ritkán kell)
    fallback: List[Candidate] = []
    fseen = set()
    for a in _heuristic_anchors(tree, source_url):
        u = normalize_url(html_lib.unescape(a.attrs.get("href") or ""), source_url)
        if not u or not _link_ok(u, source_url) or u.casefold() in fseen:
            continue
        segs = [seg for seg in urlsplit(u).path.split("/") if seg]
        last = segs[-1] if segs else ""
        if len(segs) >= 2 and (len(last) >= 12 or "-" in last or last.isdigit() or re.search(r"\d", last)):
            fseen.add(u.casefold())
            fallback.append(Candidate(url=u, title=_clean_hint(a.text() or "")))
    return fallback[:30]


# ---------------------------------------------------------------------------
# Feed (RSS/Atom) feldolgozás
# ---------------------------------------------------------------------------

@dataclass
class FeedItem:
    guid: str
    link: str
    title: str
    author: Optional[str] = None
    published_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    content_html: str = ""
    summary: str = ""
    categories: List[str] = field(default_factory=list)
    images: List[str] = field(default_factory=list)
    image_url: Optional[str] = None


def looks_like_feed(text: str) -> bool:
    s = (text or "").lstrip("\ufeff \t\r\n")[:2000].lower()
    if s.startswith(("<?xml", "<rss", "<feed", "<rdf:rdf", "<rss>")):
        return True
    if s.startswith("{") and '"version"' in s and ('"items"' in s or '"title"' in s):
        return True
    return False


def _feed_date(entry: Any, *keys: str) -> Optional[datetime]:
    for key in keys:
        val = entry.get(key)
        if val:
            dt = _valid_date(parse_datetime(val))
            if dt:
                return dt
        parsed = entry.get(key.replace(".", "_") + "_parsed") if key in ("published", "updated", "created") else None
        if parsed:
            try:
                import calendar
                dt = _valid_date(datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc))
                if dt:
                    return dt
            except (ValueError, OverflowError, TypeError):
                pass
    return None


def _entry_html(entry: Any) -> str:
    best = ""
    for c in entry.get("content") or []:
        if not isinstance(c, dict):
            continue
        val = c.get("value") or ""
        if not val:
            continue
        ctype = (c.get("type") or "").lower()
        if ctype in ("text", "text/plain"):
            val = "".join(f"<p>{xml_escape(p)}</p>" for p in re.split(r"\n{2,}", val) if p.strip())
        if len(val) > len(best):
            best = val
    if not best:
        summary = entry.get("summary") or ""
        if summary:
            stype = (entry.get("summary_detail") or {}).get("type", "text/html")
            if stype in ("text", "text/plain"):
                summary = "".join(f"<p>{xml_escape(p)}</p>" for p in re.split(r"\n{2,}", summary) if p.strip())
            best = summary
    return best


def parse_feed(text: str, feed_url: str) -> List[FeedItem]:
    import feedparser

    parsed = feedparser.parse(text)
    entries = parsed.get("entries") or []
    if not entries and parsed.get("bozo"):
        raise ValueError(f"Érvénytelen feed: {parsed.get('bozo_exception')}")
    out: List[FeedItem] = []
    for e in entries:
        link = normalize_url(e.get("link") or e.get("id") or "", feed_url)
        if not link:
            continue
        title = collapse_ws(e.get("title") or "")
        author = e.get("author") or None
        if not author:
            authors = e.get("authors") or []
            if authors and isinstance(authors[0], dict):
                author = authors[0].get("name")
        author = _author_clean(author)
        content_html = _entry_html(e)
        clean_html, images = clean_content_html(content_html, link)
        categories: List[str] = []
        for t in e.get("tags") or []:
            term = collapse_ws(t.get("term") or "")
            if term and term.lower() not in (c.lower() for c in categories):
                categories.append(term)
        media_images: List[str] = []
        for m in e.get("media_content") or []:
            if isinstance(m, dict) and m.get("url") and (m.get("medium") == "image" or str(m.get("type", "")).startswith("image/") or m.get("medium") is None):
                u = normalize_url(m["url"], link)
                if u and u not in media_images and u not in images:
                    media_images.append(u)
        for m in e.get("media_thumbnail") or []:
            if isinstance(m, dict) and m.get("url"):
                u = normalize_url(m["url"], link)
                if u and u not in media_images and u not in images:
                    media_images.append(u)
        for lk in e.get("links") or []:
            if isinstance(lk, dict) and lk.get("rel") == "enclosure" and str(lk.get("type", "")).startswith("image/"):
                u = normalize_url(lk.get("href") or "", link)
                if u and u not in media_images and u not in images:
                    media_images.append(u)
        all_images = images + media_images
        published = _feed_date(e, "published", "created", "updated")
        updated = _feed_date(e, "updated", "published")
        summary = _meta_text(e.get("summary") or "") or truncate(html_to_text(clean_html), 300)
        out.append(
            FeedItem(
                guid=collapse_ws(str(e.get("id") or link)) or link,
                link=link,
                title=title,
                author=author,
                published_at=published,
                updated_at=updated,
                content_html=clean_html,
                summary=summary,
                categories=categories[:8],
                images=all_images[:20],
                image_url=all_images[0] if all_images else None,
            )
        )
    return out


def _meta_text(html: str) -> str:
    return truncate(html_to_text(html or ""), 400)


# ---------------------------------------------------------------------------
# Feed auto-discovery (Doctorhoz)
# ---------------------------------------------------------------------------

FEED_MIME_HINTS = ("rss+xml", "atom+xml", "feed+json", "rss", "atom")


def find_feed_links(html: str, base_url: str) -> List[Tuple[str, str, str]]:
    tree = LexborHTMLParser(html or "")
    out: List[Tuple[str, str, str]] = []
    seen = set()
    for node in tree.css("link[href]"):
        a = node.attrs
        rel = (a.get("rel") or "").lower()
        typ = (a.get("type") or "").lower()
        href = html_lib.unescape(a.get("href") or "")
        if "alternate" in rel and any(h in typ for h in FEED_MIME_HINTS):
            u = normalize_url(href, base_url)
            if u and u not in seen:
                seen.add(u)
                out.append((u, typ, (a.get("title") or "").strip()))
    return out


# ---------------------------------------------------------------------------
# Kategória-hozzátartozás ellenőrzése (lista mód)
# ---------------------------------------------------------------------------

def article_matches_source(html: str, article_url: str, article: ArticleData, source_url: str) -> bool:
    """A cikk a forrás kategóriájához tartozik-e?

    Igaz, ha a cikkoldal visszalinkel a forrás URL-jére (pl. kategória/tag link),
    vagy a cikk kategóriái/tagjei között szerepel a forrás utolsó path-szegmense.
    """
    src_key = normalize_url(source_url)
    if not src_key:
        return True
    src_parts = urlsplit(src_key)
    src_path = src_parts.path.rstrip("/").lower()
    src_query = src_parts.query
    try:
        tree = LexborHTMLParser(html or "")
        for a in tree.css("a[href]"):
            u = normalize_url(a.attrs.get("href") or "", article_url)
            if not u:
                continue
            up = urlsplit(u)
            if u.casefold() == src_key.casefold():
                return True
            if not src_query and up.path.rstrip("/").lower() == src_path:
                return True
            # pl. /visszhang?visszhang=film: a path egyezik és a query tartalmazza a forrás értékét
            if src_query and up.path.rstrip("/").lower() == src_path:
                src_q = {(slugify(k), slugify(v)) for k, v in parse_qsl(src_query, keep_blank_values=True)}
                up_q = {(slugify(k), slugify(v)) for k, v in parse_qsl(up.query, keep_blank_values=True)}
                if src_q & up_q:
                    return True
    except Exception:
        pass
    last_seg = [s for s in src_path.split("/") if s][-1] if src_path else ""
    if last_seg and len(last_seg) >= 4:
        target = slugify(last_seg)
        if target and target not in ("article", "cikk", "cikkek", "hirek", "index", "blog"):
            for c in article.categories or []:
                cs = slugify(c)
                if cs == target or target in cs or cs in target:
                    return True
    return False
