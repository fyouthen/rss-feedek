from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlsplit

from selectolax.lexbor import LexborHTMLParser

from .extract import (
    _meta_map,
    extract_list_candidates,
    find_feed_links,
    iter_ld_objects,
    looks_like_feed,
    parse_feed,
)
from .fetch import FetchError, Fetcher, RobotsDisallowed
from .models import Source
from .registry import load_sources, save_source
from .render import write_if_changed
from .util import collapse_ws, iso, normalize_url, utcnow

# Oldalszintű, „gyökér” feed-útvonalak. Ezek egy kategóriaoldalhoz nem tartoznak,
# ezért nem használjuk őket, ha a forrás URL-je nem a gyökérre mutat.
ROOT_FEED_NAMES = {"feed", "rss", "atom", "rss.xml", "atom.xml", "feed.xml", "index.xml", "rss2", "rss2.xml", "rss.php", "feed.php"}
ROOT_PROBE_PATHS = ("/feed", "/feed/", "/rss.xml", "/atom.xml", "/rss")
PATH_PROBE_SUFFIXES = ("/feed", "/feed/", "/rss", "/rss.xml", "/feed.xml")


def is_generic_root_feed(url: str) -> bool:
    u = urlsplit(url)
    raw = (u.path or "/").strip("/").lower()
    if raw not in ROOT_FEED_NAMES:
        return False
    # pl. /rss?level=theme&name=destinations -> query-vel szűkített, nem site-wide
    q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if not k.lower().startswith("utm_")]
    return not q


def _is_comment_feed(url: str, title: str = "") -> bool:
    path = (urlsplit(url).path or "").lower()
    segs = [s for s in path.split("/") if s]
    if "comments" in segs or "comment" in segs:
        return True
    t = (title or "").lower()
    return "comment" in t or "hozzászólás" in t


def _feed_base_path(url: str) -> str:
    path = (urlsplit(url).path or "/").strip("/").lower()
    for suffix in ("feed.xml", "feed", "rss.xml", "rss", "atom.xml", "atom"):
        if path.endswith("/" + suffix):
            return path[: -(len(suffix) + 1)]
        if path == suffix:
            return ""
    return path


def rank_declared_feeds(candidates: List[Tuple[str, str, str]], page_url: str) -> Tuple[List[str], List[str]]:
    """A deklarált feedek pontozott sorrendje és az azonnal elutasítottak."""
    page_path = (urlsplit(page_url).path or "/").strip("/").lower()
    page_root = not page_path
    scored: List[Tuple[int, str]] = []
    rejected: List[str] = []
    seen = set()
    for url, _typ, title in candidates:
        if url in seen:
            continue
        seen.add(url)
        if _is_comment_feed(url, title):
            rejected.append(url)
            continue
        generic_root = is_generic_root_feed(url)
        if not page_root and generic_root:
            rejected.append(url)
            continue
        q = [(k, v) for k, v in parse_qsl(urlsplit(url).query, keep_blank_values=True) if v]
        if not page_root:
            base = _feed_base_path(url)
            related = bool(base) and (
                page_path == base or page_path.startswith(base + "/") or base.startswith(page_path + "/")
            )
            if related:
                score = 100
            elif q:
                score = 70  # pl. /rss?level=theme&name=destinations
            else:
                rejected.append(url)
                continue
        else:
            score = 100 if generic_root else 30
        scored.append((score, url))
    scored.sort(key=lambda x: -x[0])
    return [u for _sc, u in scored], rejected


def _path_has_section(url: str) -> bool:
    return (urlsplit(url).path or "/").strip("/") != ""


async def _probe_feed_at(fetcher: Fetcher, url: str) -> Optional[str]:
    """Ha a megadott URL valódi, nem üres feed, visszaadja a végleges (redirect utáni) URL-jét."""
    try:
        resp = await fetcher.get(url)
    except (FetchError, RobotsDisallowed):
        return None
    if not resp.ok:
        return None
    ctype = resp.content_type
    if not (looks_like_feed(resp.text) or "rss" in ctype or "atom" in ctype):
        return None
    try:
        entries = parse_feed(resp.text, resp.url or url)
    except Exception:
        return None
    if not entries:
        return None
    final = resp.url or url
    if _is_comment_feed(final):
        return None
    return normalize_url(final) or url


async def _probe_common_feed(
    fetcher: Fetcher, page_url: str
) -> Tuple[Optional[str], Optional[str], List[str]]:
    """Ha nincs deklarált feed: szekció-szintű, majd (gyökér oldalnál) gyökér feed-próba."""
    parts = urlsplit(page_url)
    origin = f"{parts.scheme}://{parts.netloc}"
    probed: List[str] = []
    if _path_has_section(page_url):
        base = page_url.split("?")[0].split("#")[0].rstrip("/")
        for suffix in PATH_PROBE_SUFFIXES:
            url = base + suffix
            probed.append(url)
            found = await _probe_feed_at(fetcher, url)
            if found:
                return (found, "path-probe", probed)
        return None, None, probed
    for path in ROOT_PROBE_PATHS:
        url = origin + path
        probed.append(url)
        found = await _probe_feed_at(fetcher, url)
        if found:
            return (found, "root-probe", probed)
    return None, None, probed


@dataclass
class DoctorReport:
    source_id: str
    title: str
    url: str
    status: Optional[int] = None
    final_url: Optional[str] = None
    suggested_mode: str = "list"
    feed_url: Optional[str] = None
    feed_source: Optional[str] = None  # declared | path-probe | root-probe
    feed_candidates: List[str] = field(default_factory=list)
    rejected_feeds: List[str] = field(default_factory=list)
    list_candidates: int = 0
    has_jsonld: bool = False
    has_article_ld: bool = False
    has_meta_date: bool = False
    js_suspected: bool = False
    sitemap: bool = False
    probed_paths: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    error: Optional[str] = None
    ok: bool = False


async def diagnose_source(fetcher: Fetcher, source: Source) -> DoctorReport:
    rep = DoctorReport(source_id=source.id, title=source.title, url=source.url)
    try:
        page = await fetcher.get(source.url)
    except (FetchError, RobotsDisallowed) as exc:
        rep.error = str(exc)
        rep.notes.append("az oldal nem érhető el")
        return rep
    rep.status = page.status
    rep.final_url = page.url
    if not page.ok:
        rep.error = f"HTTP {page.status}"
        return rep

    declared = find_feed_links(page.text, page.url)
    rep.feed_candidates = list(dict.fromkeys(u for u, _t, _title in declared))
    ranked, rejected = rank_declared_feeds(declared, page.url)
    chosen: Optional[str] = None
    for cand in ranked:
        if _is_comment_feed(cand):
            rejected.append(cand)
            continue
        final_url = await _probe_feed_at(fetcher, cand)
        if final_url:
            chosen = final_url
            break
        rejected.append(cand)  # üres vagy érvénytelen feed
    rep.rejected_feeds = list(dict.fromkeys(rejected))

    if chosen:
        rep.feed_url = chosen
        rep.feed_source = "declared"
    else:
        probed_url, probed_kind, probed = await _probe_common_feed(fetcher, page.url)
        rep.probed_paths = probed
        if probed_url:
            rep.feed_url = probed_url
            rep.feed_source = probed_kind
    rep.suggested_mode = "rss" if rep.feed_url else "list"

    try:
        tree = LexborHTMLParser(page.text)
        ld_objs = iter_ld_objects(tree)
        rep.has_jsonld = bool(ld_objs)
        rep.has_article_ld = any(
            str(o.get("@type", "")).lower().find(t) >= 0
            for o in ld_objs
            for t in ("article", "blogposting", "newsarticle")
        )
        meta = _meta_map(tree)
        rep.has_meta_date = any(
            k in meta for k in ("article:published_time", "article:modified_time", "og:updated_time", "datepublished")
        )
        rep.list_candidates = len(extract_list_candidates(page.text, page.url, source))
        body_text = collapse_ws((tree.body.text() if tree.body else ""))
        script_count = len(tree.css("script"))
        rep.js_suspected = len(body_text) < 250 and script_count >= 4
    except Exception as exc:  # noqa: BLE001
        rep.notes.append(f"HTML elemzés hiba: {exc}")

    # sitemap a robots.txt-ből
    try:
        parts = urlsplit(page.url)
        robots = await fetcher.get(f"{parts.scheme}://{parts.netloc}/robots.txt")
        if robots.ok and re.search(r"(?im)^\s*sitemap\s*:", robots.text):
            rep.sitemap = True
    except (FetchError, RobotsDisallowed):
        pass

    if rep.feed_url:
        rep.notes.append("natív feed" + (f" ({rep.feed_source})" if rep.feed_source else ""))
    elif rep.rejected_feeds:
        rep.notes.append("csak site-wide gyökér feedet deklarál, szekció-specifikusat nem")
    if not rep.feed_url and rep.list_candidates >= 3:
        rep.notes.append(f"listaoldal-minta ({rep.list_candidates} link)")
    if not rep.feed_url and rep.list_candidates < 3:
        rep.notes.append("kevés linkminta – valószínűleg kézi list_selector kell")
    if rep.js_suspected:
        rep.notes.append("JS-render gyanú (kevés szöveg, sok script)")
    if rep.has_article_ld and not rep.feed_url:
        rep.notes.append("Article JSON-LD")
    rep.ok = True
    return rep


def apply_report(sources_dir: Path, source: Source, rep: DoctorReport) -> bool:
    """A Doctor eredményének visszaírása a source YAML-ba (kézi felülírások megőrzésével)."""
    changed = False
    prev = source.discovered or {}
    prev_auto = prev.get("feed_url_used")
    feed_is_auto = (not source.feed_url) or (prev_auto is not None and source.feed_url == prev_auto)

    if rep.ok and source.mode != "list" and feed_is_auto:
        new_feed = rep.feed_url if rep.feed_url else None
        if new_feed != source.feed_url:
            source.feed_url = new_feed
            changed = True

    discovered = {
        "checked_at": iso(utcnow()),
        "status": rep.status,
        "feed_source": rep.feed_source,
        "feed_url_used": source.feed_url,
        "feed_candidates": len(rep.feed_candidates),
        "rejected_root_feeds": len(rep.rejected_feeds),
        "list_candidates": rep.list_candidates,
        "jsonld": rep.has_jsonld,
        "article_ld": rep.has_article_ld,
        "meta_date": rep.has_meta_date,
        "js_suspected": rep.js_suspected,
        "sitemap": rep.sitemap,
        "notes": rep.notes,
    }
    if rep.error:
        discovered["error"] = rep.error
    if source.discovered != discovered:
        source.discovered = discovered
        changed = True
    if changed:
        save_source(sources_dir, source)
    return changed


def render_doctor_markdown(reports: List[DoctorReport]) -> str:
    total = len(reports)
    ok = [r for r in reports if r.ok]
    err = [r for r in reports if not r.ok]
    with_feed = [r for r in ok if r.feed_url]
    declared = [r for r in with_feed if r.feed_source == "declared"]
    scoped = [r for r in with_feed if r.feed_source != "declared"]
    with_list = [r for r in ok if not r.feed_url and r.list_candidates >= 3]
    need_work = [r for r in ok if not r.feed_url and r.list_candidates < 3]
    lines = [
        "# Doctor riport",
        "",
        f"Generálva: {iso(utcnow())}",
        "",
        f"- Összes forrás: **{total}**",
        f"- Sikeresen feltérképezve: **{len(ok)}**, hiba: **{len(err)}**",
        f"- Natív feeddel megoldható: **{len(with_feed)}** (deklarált: {len(declared)}, szekció/gyökér próbából: {len(scoped)})",
        f"- Listaoldal-mintával (>=3 link) megoldható: **{len(with_list)}**",
        f"- Valószínűleg kézi szelektor kell: **{len(need_work)}**",
        "",
        "## Források",
        "",
        "| id | cím | HTTP | mód | feed_url | honnan | lista linkek | JSON-LD | jegyzet |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in sorted(reports, key=lambda x: x.source_id):
        if r.error:
            lines.append(
                f"| `{r.source_id}` | {r.title} | {r.status or '–'} | – | – | – | 0 | – | HIBA: {r.error} |"
            )
            continue
        notes = "; ".join(r.notes).replace("|", "/")
        feed = r.feed_url or ""
        lines.append(
            f"| `{r.source_id}` | {r.title} | {r.status} | {r.suggested_mode} | {feed} | "
            f"{r.feed_source or '–'} | {r.list_candidates} | {'igen' if r.has_jsonld else 'nem'} | {notes} |"
        )
    if need_work:
        lines += ["", "## Kézi beállítást igénylő források", ""]
        for r in need_work:
            lines.append(
                f"- `{r.source_id}` – {r.url} (lista linkek: {r.list_candidates}). "
                f"Add meg a `list_selector`-t (pl. `.article-list a`) a `sources/{r.source_id}.yaml`-ban."
            )
    if err:
        lines += ["", "## Hibás források", ""]
        for r in err:
            lines.append(f"- `{r.source_id}` – {r.url}: {r.error}")
    lines.append("")
    return "\n".join(lines)


async def diagnose_all_async(
    root: Path,
    *,
    only: Optional[List[str]] = None,
    concurrency: int = 8,
    per_host_interval: float = 1.0,
    respect_robots: bool = True,
    progress: Optional[Callable[[DoctorReport], None]] = None,
) -> List[DoctorReport]:
    sources_dir = root / "sources"
    report_dir = root / "reports"
    sources = load_sources(sources_dir)
    if only:
        import fnmatch

        sources = [
            s for s in sources
            if any(fnmatch.fnmatch(s.id, p) or fnmatch.fnmatch(s.title.lower(), p.lower()) for p in only)
        ]
    reports: List[DoctorReport] = []
    async with Fetcher(
        concurrency=concurrency,
        per_host_interval=per_host_interval,
        respect_robots=respect_robots,
    ) as fetcher:
        sem = asyncio.Semaphore(max(1, concurrency * 2))

        async def worker(src: Source) -> DoctorReport:
            async with sem:
                rep = await diagnose_source(fetcher, src)
            apply_report(sources_dir, src, rep)
            if progress:
                progress(rep)
            return rep

        tasks = [asyncio.ensure_future(worker(s)) for s in sources]
        for fut in asyncio.as_completed(tasks):
            reports.append(await fut)

    report_dir.mkdir(parents=True, exist_ok=True)
    write_if_changed(
        report_dir / "doctor.json",
        json.dumps([asdict(r) for r in sorted(reports, key=lambda x: x.source_id)], ensure_ascii=False, indent=2),
    )
    write_if_changed(report_dir / "doctor.md", render_doctor_markdown(reports))
    return reports


def run_doctor(root: Path, **kwargs: Any) -> List[DoctorReport]:
    return asyncio.run(diagnose_all_async(root, **kwargs))
