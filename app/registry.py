from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qsl, urlsplit

import yaml

from .models import Source
from .util import domain_key, slugify

DEFAULT_LINKS = "linkek.md"

# Általános útvonal-szegmensek, amiket a slugból/címkéből kihagyunk (ha nem egyedüliek).
GENERIC_SEGMENTS = {
    "category", "categories", "kategoria", "kategoriak", "rovat", "cikkek",
    "articles", "article", "tag", "cimke", "temak", "tema", "hu", "en",
    "index", "blog", "hirek",
}


@dataclass
class LinkEntry:
    url: str
    group: Optional[str]
    line: int


def parse_links_markdown(text: str) -> List[LinkEntry]:
    """linkek.md -> linklista csoportokkal.

    Szabályok:
      - a `- URL` (vagy `* URL`) sorok a linkek;
      - egy nem-link, nem üres sor fejléc, ami az utána *közvetlenül* következő
        linkblokkra vonatkozik (üres sor után új blokk kezdődik, fejléc nélkül);
      - az üres sorok, a `---` és egyéb, linket nem követő sorok megjegyzések.
    """
    entries: List[LinkEntry] = []
    pending_header: Optional[str] = None
    active_group: Optional[str] = None
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            pending_header = None
            active_group = None
            continue
        if re.match(r"^[-*]\s+", line):
            candidate = re.sub(r"^[-*]\s+", "", line).strip()
            if candidate.startswith("http://") or candidate.startswith("https://"):
                if active_group is None and pending_header is not None:
                    active_group = pending_header
                entries.append(LinkEntry(url=candidate, group=active_group, line=lineno))
            # nem-URL bulleteket (pl. üres "-") csendben kihagyunk
            continue
        # fejléc / megjegyzés sor
        pending_header = line
        active_group = None
    return entries


def _path_segments(url: str) -> List[str]:
    return [s for s in urlsplit(url).path.split("/") if s]


def _meaningful_segments(url: str) -> List[str]:
    segs = _path_segments(url)
    meaningful = [s for s in segs if slugify(s) not in GENERIC_SEGMENTS]
    if not meaningful and segs:
        meaningful = [segs[-1]]
    return meaningful


def _host_prefix(url: str) -> str:
    host = urlsplit(url).netloc.lower().split(":")[0]
    labels = host.split(".")
    domain = domain_key(host)
    prefix_labels = labels[: len(labels) - len(domain.split("."))]
    if prefix_labels and prefix_labels[0] == "www":
        prefix_labels = prefix_labels[1:]
    return "-".join(prefix_labels)


def derive_slug(entry: LinkEntry) -> str:
    parts = urlsplit(entry.url)
    prefix = _host_prefix(entry.url)
    segs = _meaningful_segments(entry.url)
    pieces: List[str] = []
    if entry.group:
        pieces.append(slugify(entry.group, 50))
        if prefix and slugify(prefix) not in pieces[0]:
            pieces.append(slugify(prefix))
    else:
        # névtelen blokk: domainből indulunk
        domain_label = domain_key(parts.netloc).split(".")[0]
        if prefix:
            pieces.append(slugify(prefix))
            pieces.append(slugify(domain_label))
        else:
            pieces.append(slugify(domain_label))
    for seg in segs[-2:]:
        s = slugify(seg)
        if s not in GENERIC_SEGMENTS and (not pieces or s != pieces[-1]):
            pieces.append(s)
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if value:
            v = slugify(value)
            if v not in pieces:
                pieces.append(v)
    slug = "-".join(p for p in pieces if p)
    return slug[:90].rstrip("-") or "feed"


def derive_title(entry: LinkEntry) -> str:
    parts = urlsplit(entry.url)
    segs = _meaningful_segments(entry.url)
    labels: List[str] = []
    for seg in segs[-2:]:
        if slugify(seg) in GENERIC_SEGMENTS:
            continue
        clean = re.sub(r"^\d+[-_]", "", seg).replace("-", " ").replace("_", " ")
        clean = re.sub(r"\s+", " ", clean).strip()
        if clean:
            labels.append(clean)
    for _, value in parse_qsl(parts.query, keep_blank_values=True):
        if value:
            v = value.replace("-", " ").replace("_", " ")
            if v not in labels and v not in (" ".join(labels),):
                labels.append(v)
    label = " / ".join(labels[-2:]) if labels else ""
    if entry.group:
        title = f"{entry.group} – {label}" if label else entry.group
    else:
        host_label = domain_key(parts.netloc).split(".")[0]
        prefix = _host_prefix(entry.url)
        base = f"{prefix} {host_label}".strip() if prefix and prefix != host_label else host_label
        title = f"{base} – {label}" if label else base
    return title[:120]


def _read_yaml(path: Path) -> Dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, yaml.YAMLError):
        return {}


def load_sources(sources_dir: Path) -> List[Source]:
    sources: List[Source] = []
    if not sources_dir.exists():
        return sources
    for path in sorted(sources_dir.glob("*.yaml")):
        data = _read_yaml(path)
        if not data:
            continue
        data.setdefault("id", path.stem)
        try:
            sources.append(Source.from_dict(data))
        except TypeError:
            continue
    return sources


def save_source(sources_dir: Path, source: Source) -> Path:
    sources_dir.mkdir(parents=True, exist_ok=True)
    path = sources_dir / f"{source.id}.yaml"
    payload = yaml.safe_dump(source.to_dict(), allow_unicode=True, sort_keys=False, width=120)
    if not path.exists() or path.read_text(encoding="utf-8") != payload:
        path.write_text(payload, encoding="utf-8")
    return path


def init_sources(
    root: Path,
    links_path: Optional[Path] = None,
    prune: bool = False,
) -> Dict[str, int]:
    """linkek.md -> sources/<slug>.yaml. A meglévő fájlokat (overrides) nem írja felül."""
    links_path = links_path or (root / DEFAULT_LINKS)
    sources_dir = root / "sources"
    text = links_path.read_text(encoding="utf-8")
    entries = parse_links_markdown(text)

    existing = load_sources(sources_dir)
    by_url = {s.url: s for s in existing}
    used_ids = {s.id for s in existing}
    created = 0
    kept = 0
    new_sources: List[Source] = []

    for entry in entries:
        url = entry.url
        if url in by_url:
            kept += 1
            new_sources.append(by_url[url])
            continue
        base_slug = derive_slug(entry)
        slug = base_slug
        n = 2
        while slug in used_ids:
            slug = f"{base_slug}-{n}"[:90]
            n += 1
        used_ids.add(slug)
        src = Source(
            id=slug,
            url=url,
            title=derive_title(entry),
            group=entry.group,
        )
        save_source(sources_dir, src)
        new_sources.append(src)
        created += 1

    removed = 0
    if prune:
        wanted = {s.id for s in new_sources}
        for s in existing:
            if s.id not in wanted:
                p = sources_dir / f"{s.id}.yaml"
                if p.exists():
                    p.unlink()
                    removed += 1
    return {"links": len(entries), "created": created, "kept": kept, "pruned": removed}
