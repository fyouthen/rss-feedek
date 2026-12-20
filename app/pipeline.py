from __future__ import annotations

import asyncio
import fnmatch
import gzip
import hashlib
import os
import time
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

from . import __version__
from .extract import (
    ArticleData,
    FeedItem,
    NON_ARTICLE_SEGMENTS,
    _link_ok,
    _has_junk_markers,
    article_matches_source,
    extract_article,
    extract_list_candidates,
    html_to_text,
    is_article_page,
    is_junk_image_url,
    looks_like_feed,
    parse_feed,
    parse_list_api,
)
from .fetch import FetchError, Fetcher, Page, RobotsDisallowed
from .models import Source
from .registry import load_sources
from .render import (
    feed_url_for,
    render_combined_rss,
    render_index_html,
    render_opml,
    render_opml_flat,
    render_phone_html,
    render_rss,
    render_status_html,
    render_status_json,
    write_if_changed,
)
from .store import Item, Store
from .util import domain_key, from_iso, iso, normalize_url, parse_datetime, utcnow

DEFAULT_BASE_URL = os.environ.get("RSSGEN_BASE_URL", "http://localhost:8000/feeds")


GENERIC_SECTION_SEGMENTS = {
    "cikkek", "cikk", "hirek", "hírek", "articles", "news", "blog", "toplistak",
    "receptek", "magazin", "archivum", "archívum", "index", "osszes", "all",
}


def _has_specific_section(url: str) -> bool:
    segs = [x.lower() for x in urlsplit(url).path.split("/") if x]
    if not segs:
        return False
    return segs[-1] not in GENERIC_SECTION_SEGMENTS


@dataclass
class RunResult:
    source_id: str
    title: str
    ok: bool
    strategy: str = "auto"
    new_items: int = 0
    updated_items: int = 0
    fetched_articles: int = 0
    skipped: int = 0   # a futtatás kimaradt (nem esedékes)
    rejected: int = 0  # kiszűrt jelöltek (rövid cikk, nem a kategóriához tartozik)
    error: Optional[str] = None
    notes: List[str] = field(default_factory=list)
    elapsed_ms: int = 0


class Pipeline:
    def __init__(
        self,
        root: Path,
        base_url: Optional[str] = None,
        concurrency: int = 8,
        per_host_interval: float = 1.0,
        respect_robots: bool = True,
        archive_raw: bool = True,
        raw_retention_days: int = 30,
    ) -> None:
        self.root = Path(root)
        self.sources_dir = self.root / "sources"
        self.public_dir = self.root / "public"
        self.data_dir = self.root / "data"
        self.raw_dir = self.data_dir / "raw"
        self.reports_dir = self.root / "reports"
        self.db_path = self.data_dir / "rss.db"
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.concurrency = concurrency
        self.per_host_interval = per_host_interval
        self.respect_robots = respect_robots
        self.archive_raw = archive_raw
        self.raw_retention_days = raw_retention_days
        self.store = Store(self.db_path)
        self._source_url_cache: Optional[Dict[str, str]] = None

    def close(self) -> None:
        self.store.close()

    def _source_url_map(self) -> Dict[str, str]:
        """normalizált forrás-URL -> source_id (más források kategórialinkjeinek kiszűréséhez)."""
        if self._source_url_cache is None:
            cache: Dict[str, str] = {}
            try:
                for src in load_sources(self.sources_dir):
                    u = normalize_url(src.url)
                    if u:
                        cache[u.casefold()] = src.id
            except Exception:
                pass
            self._source_url_cache = cache
        return self._source_url_cache

    # ------------------------------------------------------------------
    # archívum
    # ------------------------------------------------------------------

    def _archive_raw(self, source_id: str, url: str, html: str) -> None:
        if not self.archive_raw or not html:
            return
        key = hashlib.sha1(url.encode("utf-8")).hexdigest()[:24]
        path = self.raw_dir / source_id / f"{key}.html.gz"
        if path.exists():
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(path, "wt", encoding="utf-8", compresslevel=6) as fh:
                fh.write(html)
        except OSError:
            pass

    def _cleanup_raw(self) -> int:
        if not self.raw_dir.exists():
            return 0
        cutoff = time.time() - self.raw_retention_days * 86400
        removed = 0
        for root, _dirs, files in os.walk(self.raw_dir):
            for name in files:
                p = Path(root) / name
                try:
                    if p.stat().st_mtime < cutoff:
                        p.unlink()
                        removed += 1
                except OSError:
                    continue
        return removed

    # ------------------------------------------------------------------
    # feed konfiguráció (állapot)
    # ------------------------------------------------------------------

    def _finish_ok(
        self,
        source: Source,
        state: Dict[str, Any],
        *,
        new_items: int,
        strategy: str,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
        keep_etag: bool = False,
    ) -> None:
        now = utcnow()
        base = source.base_interval
        if new_items > 0:
            empty = 0
            interval = base
        else:
            empty = int(state.get("consecutive_empty") or 0) + 1
            interval = base if empty < 3 else min(base * (2 ** (empty // 3)), max(base * 6, 360))
        fields: Dict[str, Any] = {
            "last_run_at": iso(now),
            "last_success_at": iso(now),
            "last_status": "ok",
            "last_error": None,
            "failures": 0,
            "last_new_items": new_items,
            "total_items": self.store.count_items(source.id),
            "interval_minutes": interval,
            "consecutive_empty": empty,
            "next_run_at": iso(now + timedelta(minutes=interval)),
        }
        if not keep_etag:
            fields["etag"] = etag
            fields["last_modified"] = last_modified
        self.store.save_state(source.id, **fields)

    def _finish_error(self, source: Source, state: Dict[str, Any], error: str) -> None:
        now = utcnow()
        failures = int(state.get("failures") or 0) + 1
        base = source.base_interval
        backoff = min(base * (2 ** min(failures - 1, 4)), 360)
        self.store.save_state(
            source.id,
            last_run_at=iso(now),
            last_status="error",
            last_error=error[:400],
            failures=failures,
            last_new_items=0,
            total_items=self.store.count_items(source.id),
            next_run_at=iso(now + timedelta(minutes=backoff)),
        )

    # ------------------------------------------------------------------
    # egy forrás futtatása
    # ------------------------------------------------------------------

    async def run_source(
        self,
        fetcher: Fetcher,
        source: Source,
        *,
        force: bool = False,
        max_new_override: Optional[int] = None,
    ) -> RunResult:
        started = time.monotonic()
        result = RunResult(source_id=source.id, title=source.title, ok=False)
        state = self.store.get_state(source.id)
        if not source.enabled and not force:
            result.ok = True
            result.error = "kikapcsolva"
            return result
        if not force and state.get("next_run_at"):
            nxt = from_iso(state["next_run_at"])
            if nxt and nxt > utcnow():
                result.ok = True
                result.skipped = 1
                result.strategy = source.effective_mode
                result.notes.append("még nem esedékes")
                return result

        max_new = max_new_override if max_new_override is not None else max(1, source.max_new_items)
        mode = source.effective_mode
        try:
            if mode == "rss" and source.feed_url:
                try:
                    result = await self._run_feed(fetcher, source, state, result, max_new)
                except Exception as exc:
                    if source.mode == "auto" and not isinstance(exc, asyncio.CancelledError):
                        result.notes.append(f"feed hiba, lista fallback: {exc}")
                        result = await self._run_list(fetcher, source, state, result, max_new)
                    else:
                        raise
            else:
                result = await self._run_list(fetcher, source, state, result, max_new)
            result.ok = True
        except RobotsDisallowed as exc:
            result.ok = False
            result.strategy = mode
            result.error = str(exc)
            self._finish_error(source, state, result.error)
        except Exception as exc:  # noqa: BLE001
            result.ok = False
            result.strategy = mode
            result.error = f"{type(exc).__name__}: {exc}"
            self._finish_error(source, state, result.error)
        result.elapsed_ms = int((time.monotonic() - started) * 1000)
        # a feedet mindig újrageneráljuk (hiba esetén a korábbi itemekkel)
        try:
            self.render_source(source)
        except Exception as exc:  # noqa: BLE001
            result.notes.append(f"render hiba: {exc}")
        return result

    async def _enrich_article(
        self, fetcher: Fetcher, source: Source, url: str
    ) -> Optional[ArticleData]:
        page = await fetcher.get(url)
        if not page.ok:
            raise FetchError(f"HTTP {page.status}: {url}")
        if page.content_type and "html" not in page.content_type and "xml" not in page.content_type:
            raise FetchError(f"nem HTML cikkoldal ({page.content_type}): {url}")
        self._archive_raw(source.id, page.url, page.text)
        return extract_article(page.text, page.url, source)

    # ------------------------------ feed mód ------------------------------

    async def _run_feed(
        self,
        fetcher: Fetcher,
        source: Source,
        state: Dict[str, Any],
        result: RunResult,
        max_new: int,
    ) -> RunResult:
        result.strategy = "rss"
        feed_url = normalize_url(source.feed_url or source.url) or source.url
        page = await fetcher.get(
            feed_url, etag=state.get("etag"), last_modified=state.get("last_modified")
        )
        if page.not_modified:
            self._finish_ok(source, state, new_items=0, strategy="rss", keep_etag=True)
            result.notes.append("304 Not Modified")
            return result
        if not page.ok:
            raise FetchError(f"HTTP {page.status} a feeden: {feed_url}")
        if not looks_like_feed(page.text):
            raise FetchError(f"a válasz nem feednek tűnik: {feed_url}")
        feed_items = parse_feed(page.text, page.url)
        if not feed_items:
            raise FetchError(f"a feed üres: {feed_url}")

        now = utcnow()
        known = self.store.known_keys(source.id)
        processed = 0
        for fi in feed_items:
            if processed >= max_new:
                break
            guid_key = ("guid", fi.guid)
            link_key = ("link", fi.link.casefold())
            if guid_key in known or link_key in known:
                continue
            processed += 1

            content_text_len = len(html_to_text(fi.content_html))
            article: Optional[ArticleData] = None
            if content_text_len < 500:
                try:
                    article = await self._enrich_article(fetcher, source, fi.link)
                    result.fetched_articles += 1
                except (FetchError, RobotsDisallowed) as exc:
                    result.notes.append(f"cikk letöltés hiba: {str(exc)[:120]}")
            if content_text_len < 150 and (article is None or len(html_to_text(article.content_html)) < 80):
                result.rejected += 1
                continue

            item = self._merge_feed_item(source, fi, article, now)
            outcome = self.store.upsert_item(item)
            known.add(guid_key)
            known.add(link_key)
            if outcome == "new":
                result.new_items += 1
            elif outcome == "updated":
                result.updated_items += 1

        if result.fetched_articles or processed:
            self.store.prune_items(source.id, keep=max(source.max_items * 6, 400))
        self._finish_ok(
            source, state, new_items=result.new_items, strategy="rss",
            etag=page.headers.get("etag"), last_modified=page.headers.get("last-modified"),
        )
        return result

    def _merge_feed_item(
        self, source: Source, fi: FeedItem, article: Optional[ArticleData], now
    ) -> Item:
        feed_html = fi.content_html or ""
        art_html = article.content_html if article else ""
        content = art_html if len(html_to_text(art_html)) > len(html_to_text(feed_html)) else feed_html
        images: List[str] = []
        for u in ([fi.image_url] if fi.image_url else []) + list(fi.images) + (
            ([article.image_url] if article and article.image_url else []) + list(article.images) if article else []
        ):
            if u and not is_junk_image_url(u) and u not in images:
                images.append(u)
        published = fi.published_at or (article.published_at if article else None) or now
        updated = (article.updated_at if article else None) or fi.updated_at
        categories: List[str] = []
        for c in list(fi.categories) + (list(article.categories) if article else []):
            if c and c.lower() not in (x.lower() for x in categories):
                categories.append(c)
        title = fi.title or (article.title if article else "") or "(cím nélkül)"
        summary = fi.summary or (article.summary if article else "") or ""
        author = fi.author or (article.author if article else None)
        return Item(
            source_id=source.id,
            guid=fi.guid or fi.link,
            link=fi.link,
            title=title[:300],
            author=author,
            published_at=iso(published),
            updated_at=iso(updated),
            summary=summary[:500],
            content_html=content,
            image_url=fi.image_url or (article.image_url if article else None) or (images[0] if images else None),
            images=images[:20],
            categories=categories[:8],
            first_seen=iso(now),
        )

    # ------------------------------ lista mód ------------------------------

    def _article_to_item(self, source: Source, cand_url: str, article: ArticleData, now) -> Item:
        return Item(
            source_id=source.id,
            guid=article.url or cand_url,
            link=article.url or cand_url,
            title=article.title[:300],
            author=article.author,
            published_at=iso(article.published_at or now),
            updated_at=iso(article.updated_at),
            summary=(article.summary or "")[:500],
            content_html=article.content_html,
            image_url=article.image_url,
            images=article.images[:20],
            categories=article.categories[:8],
            first_seen=iso(now),
        )

    async def _run_list(
        self,
        fetcher: Fetcher,
        source: Source,
        state: Dict[str, Any],
        result: RunResult,
        max_new: int,
    ) -> RunResult:
        result.strategy = "list"
        if source.list_api_url:
            # JSON/sitemap lista végpont (pl. WordPress REST API vagy sitemap): a HTML listaoldal
            # JS-ből tölti a cikkeket, ezért itt közvetlenül a végpontot kérdezzük le. Több URL is
            # megadható szóközzel elválasztva (pl. page-sitemap.xml page-sitemap2.xml).
            candidates = []
            seen_cand: set = set()
            for api_url in source.list_api_url.split():
                api_page = await fetcher.get(api_url)
                if not api_page.ok:
                    raise FetchError(f"HTTP {api_page.status}: {api_url}")
                for c in parse_list_api(api_page.text, source.url):
                    if c.url.casefold() not in seen_cand:
                        seen_cand.add(c.url.casefold())
                        candidates.append(c)
            list_etag = None
            list_last_modified = None
        else:
            page = await fetcher.get(
                source.url, etag=state.get("etag"), last_modified=state.get("last_modified")
            )
            if page.not_modified:
                self._finish_ok(source, state, new_items=0, strategy="list", keep_etag=True)
                result.notes.append("304 Not Modified")
                return result
            if not page.ok:
                raise FetchError(f"HTTP {page.status}: {source.url}")
            candidates = extract_list_candidates(page.text, page.url, source)
            list_etag = page.headers.get("etag")
            list_last_modified = page.headers.get("last-modified")
        # más források saját URL-jei (kategória/rovat oldalak) és nem cikk jellegű linkek kiszűrése
        other_sources = self._source_url_map()
        candidates = [
            c for c in candidates
            if other_sources.get(c.url.casefold(), source.id) == source.id
            and _link_ok(c.url, source.url)
        ]
        if not candidates:
            raise FetchError(
                "nem találtam cikk-linket a listaoldalon (állíts be list_selector-t vagy list_api_url-t a source YAML-ban)"
            )
        known = self.store.known_keys(source.id)
        # a korábban elutasított (nem cikkoldal / rossz kategória) linkeket ne próbáljuk újra
        known |= {("link", k) for k in self.store.skipped_links(source.id)}
        had_items_before = self.store.count_items(source.id) > 0
        # kategória-hozzátartozás ellenőrzése: csak nem gyökér URL-nél, lista módban
        check_membership = (
            bool(source.membership_check)
            and _has_specific_section(source.url)
            and not bool(state.get("membership_disabled"))
        )
        fresh = [c for c in candidates if ("link", c.url.casefold()) not in known]
        now = utcnow()
        membership_rejected = 0
        accepted = 0
        attempts = 0
        max_attempts = max(max_new * 3, max_new + 8)
        rejected_articles: List[Tuple[str, ArticleData]] = []

        for cand in fresh:
            if accepted >= max_new or attempts >= max_attempts:
                break
            attempts += 1
            try:
                article = await self._enrich_article(fetcher, source, cand.url)
            except (FetchError, RobotsDisallowed) as exc:
                result.notes.append(f"cikk hiba: {str(exc)[:120]}")
                continue
            if article is None:
                continue
            result.fetched_articles += 1
            # átirányítás más domainre (pl. hirdetés/partner): nem a forrás cikke
            if article.url and domain_key(urlsplit(article.url).netloc) != domain_key(urlsplit(source.url).netloc):
                result.rejected += 1
                self.store.add_skipped_link(source.id, cand.url, "más domainre mutató link")
                result.notes.append(f"más domainre mutató link, kihagyva: {cand.url}")
                continue
            text_len = len(html_to_text(article.content_html))
            if not article.title or text_len < 80:
                result.rejected += 1
                self.store.add_skipped_link(source.id, cand.url, "gyanúsan rövid cikk")
                result.notes.append(f"gyanúsan rövid cikk, kihagyva: {cand.url}")
                continue
            if not is_article_page(article):
                # statikus oldal (tanácsadó központ, GYIK, impresszum, kategórialista stb.)
                result.rejected += 1
                self.store.add_skipped_link(source.id, cand.url, "nem cikkoldal")
                result.notes.append(f"nem cikkoldal, kihagyva: {cand.url}")
                continue
            if check_membership and not article_matches_source(article.raw_html, article.url or cand.url, article, source.url):
                membership_rejected += 1
                result.rejected += 1
                rejected_articles.append((cand.url, article))
                continue
            accepted += 1
            outcome = self.store.upsert_item(self._article_to_item(source, cand.url, article, now))
            if outcome == "new":
                result.new_items += 1
            elif outcome == "updated":
                result.updated_items += 1

        fallback_used = False
        if membership_rejected > 0 and accepted == 0 and not had_items_before:
            # Minden jelöltet kiszűrt a hozzáférés-ellenőrzés: ez inkább azt jelenti, hogy az
            # oldal nem linkel vissza a kategóriára (pl. generikus /cikkek lista) -> kikapcsoljuk.
            fallback_used = True
            self.store.save_state(source.id, membership_disabled=1)
            result.notes.append("nincs kategória-visszalink: a hozzáférés-ellenőrzés kikapcsolva erre a forrásra")
            for cand_url, article in rejected_articles[:max_new]:
                outcome = self.store.upsert_item(self._article_to_item(source, cand_url, article, now))
                if outcome == "new":
                    result.new_items += 1
                elif outcome == "updated":
                    result.updated_items += 1
                accepted += 1
        elif membership_rejected > 0:
            for cand_url, _article in rejected_articles:
                self.store.add_skipped_link(source.id, cand_url, "nem a kategóriához tartozik")
            result.notes.append(f"{membership_rejected} link nem tartozik a kategóriához (kihagyva)")

        if fresh:
            self.store.prune_items(source.id, keep=max(source.max_items * 6, 400))
            self.store.prune_skipped_links()
        self._finish_ok(
            source, state, new_items=result.new_items, strategy="list",
            etag=list_etag, last_modified=list_last_modified,
        )
        return result

    # ------------------------------------------------------------------
    # renderelés
    # ------------------------------------------------------------------

    def render_source(self, source: Source) -> bool:
        items = self.store.get_items(source.id, source.max_items)
        xml = render_rss(source, items, self.base_url)
        changed = write_if_changed(self.public_dir / "feeds" / f"{source.id}.xml", xml)
        return changed

    def render_global(self, sources: Optional[List[Source]] = None) -> None:
        sources = sources if sources is not None else load_sources(self.sources_dir)
        states = self.store.all_states()
        opml_xml = render_opml(sources, self.base_url)
        write_if_changed(self.public_dir / "opml.xml", opml_xml)
        # .opml kiterjesztésű másolat: mobilon sok olvasó ezt letöltésként kezeli
        write_if_changed(self.public_dir / "rss-feedek.opml", opml_xml)
        write_if_changed(
            self.public_dir / "rss-feedek-flat.opml",
            render_opml_flat(sources, self.base_url),
        )
        write_if_changed(self.public_dir / "status.json", render_status_json(sources, states, self.base_url))
        write_if_changed(self.public_dir / "status.html", render_status_html(sources, states, self.base_url))
        write_if_changed(self.public_dir / "index.html", render_index_html(sources, states, self.base_url))
        write_if_changed(self.public_dir / "telefon.html", render_phone_html(sources, self.base_url))
        # egyetlen összesítő feed: minden forrás legfrissebb cikkei egy URL mögött
        combined = self._combined_items(sources)
        write_if_changed(
            self.public_dir / "all.xml",
            render_combined_rss(sources, combined, self.base_url),
        )

    def _combined_items(self, sources: List[Source]) -> List[Item]:
        """Minden forrásból legalább egy saját cikk (link szerint deduplikálva), majd a legfrissebbek."""
        per_source = {s.id: self.store.get_items(s.id, 5) for s in sources}
        chosen: List[Item] = []
        seen: set = set()

        def add(it: Item) -> bool:
            key = (it.link or it.guid or "").casefold()
            if key in seen:
                return False
            seen.add(key)
            chosen.append(it)
            return True

        # 1) minden forrásnak legalább egy (nem átfedő) cikke kerüljön be
        for s in sources:
            for it in per_source[s.id]:
                if add(it):
                    break
        # 2) forrásonként még egy cikk, ha van nem átfedő
        for s in sources:
            for it in per_source[s.id]:
                key = (it.link or it.guid or "").casefold()
                if key not in seen:
                    add(it)
                    break
        chosen.sort(key=lambda it: (it.published_at or it.first_seen or ""), reverse=True)
        return chosen[:300]

    def render_all(self, sources: Optional[List[Source]] = None) -> int:
        sources = sources if sources is not None else load_sources(self.sources_dir)
        changed = 0
        for s in sources:
            if self.render_source(s):
                changed += 1
        self.render_global(sources)
        return changed

    # ------------------------------------------------------------------
    # meglévő itemek újrakinyerése (tartalmi javítás után)
    # ------------------------------------------------------------------

    async def _reextract_item(
        self, fetcher: Fetcher, source: Source, item: Item
    ) -> Tuple[str, str, Optional[Item]]:
        """Egy tárolt item újraletöltése és újrakinyerése.

        Visszaad: (státusz, részlet, új item). Státusz: "upsert" | "deleted" | "kept".
        """
        is_list = source.effective_mode == "list"
        segs = [s.lower() for s in urlsplit(item.link).path.split("/") if s]
        non_article_link = any(s in NON_ARTICLE_SEGMENTS for s in segs)
        if is_list and non_article_link:
            return "deleted", "nem cikk link", None
        try:
            page = await fetcher.get(item.link)
        except (FetchError, RobotsDisallowed) as exc:
            return "kept", f"letöltés hiba: {str(exc)[:100]}", None
        if not page.ok:
            return "kept", f"HTTP {page.status}", None
        if page.content_type and "html" not in page.content_type and "xml" not in page.content_type:
            return "kept", f"nem HTML ({page.content_type})", None
        self._archive_raw(source.id, page.url, page.text)
        art = extract_article(page.text, page.url, source)
        text = html_to_text(art.content_html)
        existing_text = html_to_text(item.content_html)
        now = utcnow()

        if is_list:
            if not art.title or len(text) < 80:
                return "kept", "rövid kinyerés", None
            if not is_article_page(art):
                return "deleted", "nem cikkoldal", None
            published = art.published_at or (
                from_iso(item.published_at) if item.published_at else None
            ) or now
            if published > now:
                published = now
            new_item = Item(
                source_id=source.id,
                guid=item.guid,
                link=item.link,
                title=art.title[:300],
                author=art.author,
                published_at=iso(published),
                updated_at=iso(art.updated_at) if art.updated_at else item.updated_at,
                summary=(art.summary or "")[:500],
                content_html=art.content_html,
                image_url=art.image_url,
                images=art.images[:20],
                categories=art.categories[:8],
                first_seen=item.first_seen or iso(now),
            )
            return "upsert", "", new_item

        # natív feed: csak akkor írjuk felül a feed tartalmát, ha az oldal kinyerése
        # érdemi, cikkoldal, és nem rövidebb a feedben lévőnél
        if not art.title or len(text) < 80 or not is_article_page(art):
            return "kept", "nincs jobb kinyerés", None
        if len(text) < 0.5 * len(existing_text) and not _has_junk_markers(existing_text):
            return "kept", "rövidebb, mint a feed tartalma", None
        published = from_iso(item.published_at) if item.published_at else None
        if published is None:
            published = art.published_at
        if published and published > now:
            published = now
        new_item = Item(
            source_id=source.id,
            guid=item.guid,
            link=item.link,
            title=(art.title or item.title)[:300],
            author=art.author or item.author,
            published_at=iso(published) if published else item.published_at,
            updated_at=iso(art.updated_at) if art.updated_at else item.updated_at,
            summary=(art.summary or item.summary or "")[:500],
            content_html=art.content_html,
            image_url=art.image_url or item.image_url,
            images=art.images[:20] or list(item.images or []),
            categories=art.categories[:8] or list(item.categories or []),
            first_seen=item.first_seen or iso(now),
        )
        return "upsert", "", new_item

    async def reextract_all_async(
        self,
        *,
        only: Optional[Iterable[str]] = None,
        progress: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, int]:
        sources = self._select_sources(only)
        stats = {"items": 0, "updated": 0, "same": 0, "deleted": 0, "kept": 0, "errors": 0}
        jobs: List[Tuple[Source, Item]] = []
        for src in sources:
            for item in self.store.get_all_items(src.id):
                jobs.append((src, item))
        async with Fetcher(
            concurrency=self.concurrency,
            per_host_interval=self.per_host_interval,
            respect_robots=self.respect_robots,
        ) as fetcher:
            sem = asyncio.Semaphore(max(1, self.concurrency * 2))

            async def worker(src: Source, item: Item) -> Tuple[Source, Item, Tuple[str, str, Optional[Item]]]:
                async with sem:
                    return src, item, await self._reextract_item(fetcher, src, item)

            tasks = [asyncio.ensure_future(worker(s, it)) for s, it in jobs]
            for fut in asyncio.as_completed(tasks):
                try:
                    src, item, (status, detail, new_item) = await fut
                except Exception as exc:  # noqa: BLE001
                    stats["errors"] += 1
                    if progress:
                        progress(f"[hiba] {type(exc).__name__}: {exc}")
                    continue
                stats["items"] += 1
                if status == "deleted":
                    self.store.delete_item(src.id, item.guid)
                    self.store.add_skipped_link(src.id, item.link, detail or "nem cikkoldal")
                    stats["deleted"] += 1
                    if progress:
                        progress(f"[törölve] {src.id}: {item.title[:60]} ({detail})")
                elif status == "upsert" and new_item is not None:
                    outcome = self.store.upsert_item(new_item)
                    if outcome == "updated":
                        stats["updated"] += 1
                    elif outcome == "same":
                        stats["same"] += 1
                    else:
                        stats["updated"] += 1
                    if progress and outcome == "updated":
                        progress(f"[frissítve] {src.id}: {new_item.title[:60]}")
                else:
                    stats["kept"] += 1
                    if progress and detail:
                        progress(f"[megtartva] {src.id}: {item.title[:50]} ({detail})")
        for src in sources:
            self.store.save_state(src.id, total_items=self.store.count_items(src.id))
            self.render_source(src)
        self.render_global(load_sources(self.sources_dir))
        return stats

    def reextract_all(self, **kwargs: Any) -> Dict[str, int]:
        return asyncio.run(self.reextract_all_async(**kwargs))

    # ------------------------------------------------------------------
    # kötegelt futtatás
    # ------------------------------------------------------------------

    def _select_sources(self, only: Optional[Iterable[str]]) -> List[Source]:
        sources = load_sources(self.sources_dir)
        if only:
            patterns = list(only)
            selected = []
            for s in sources:
                for pat in patterns:
                    if fnmatch.fnmatch(s.id, pat) or fnmatch.fnmatch(s.title.lower(), pat.lower()) or (s.group and fnmatch.fnmatch(s.group.lower(), pat.lower())):
                        selected.append(s)
                        break
            sources = selected
        return sources

    async def run_all_async(
        self,
        *,
        only: Optional[Iterable[str]] = None,
        due_only: bool = True,
        force: bool = False,
        max_new: Optional[int] = None,
        progress: Optional[Callable[[RunResult], None]] = None,
    ) -> List[RunResult]:
        sources = self._select_sources(only)
        if not sources:
            return []
        results: List[RunResult] = []
        async with Fetcher(
            concurrency=self.concurrency,
            per_host_interval=self.per_host_interval,
            respect_robots=self.respect_robots,
        ) as fetcher:
            sem = asyncio.Semaphore(max(1, self.concurrency * 2))

            async def worker(src: Source) -> RunResult:
                async with sem:
                    res = await self.run_source(fetcher, src, force=force, max_new_override=max_new)
                if progress:
                    progress(res)
                return res

            tasks = [asyncio.ensure_future(worker(s)) for s in sources]
            for fut in asyncio.as_completed(tasks):
                try:
                    results.append(await fut)
                except Exception as exc:  # noqa: BLE001
                    results.append(RunResult(source_id="?", title="?", ok=False, error=str(exc)))
        # a még soha nem renderelt feedeket is hozzuk létre (akár üresen)
        for s in sources:
            path = self.public_dir / "feeds" / f"{s.id}.xml"
            if not path.exists():
                self.render_source(s)
        self.render_global(load_sources(self.sources_dir))
        self._cleanup_raw()
        return results

    def run_all(self, **kwargs: Any) -> List[RunResult]:
        return asyncio.run(self.run_all_async(**kwargs))

    async def run_forever_async(
        self,
        *,
        poll_seconds: int = 30,
        progress: Optional[Callable[[RunResult], None]] = None,
    ) -> None:
        while True:
            results = await self.run_all_async(due_only=True, progress=progress)
            # alvás a legközelebbi esedékességig, max poll_seconds
            states = self.store.all_states()
            now = utcnow()
            earliest: Optional[Any] = None
            for st in states.values():
                nxt = from_iso(st.get("next_run_at"))
                if nxt and nxt > now and (earliest is None or nxt < earliest):
                    earliest = nxt
            sleep_for = float(poll_seconds)
            if earliest is not None:
                sleep_for = max(5.0, min(float(poll_seconds), (earliest - now).total_seconds()))
            await asyncio.sleep(sleep_for)


def format_result(r: RunResult) -> str:
    if r.skipped and r.ok:
        return ""
    if r.ok:
        extra = f" (+{r.updated_items} frissítve)" if r.updated_items else ""
        notes = f"  ! {'; '.join(r.notes[:2])}" if r.notes else ""
        return f"[ok ] {r.new_items:>2} új{extra}  {r.source_id}  ({r.strategy}, {r.elapsed_ms} ms){notes}"
    return f"[HIBA] {r.source_id}: {r.error}"
