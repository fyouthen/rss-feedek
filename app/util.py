from __future__ import annotations

import posixpath
import re
import unicodedata
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from dateutil import parser as dateutil_parser

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 RSSGen/1.0"
)

# Csak jól ismert tracking paramétereket dobunk el, a tartalmi query-ket (pl. ?visszhang=film) megtartjuk.
TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "dclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "_ga",
    "_gl",
    "igshid",
}
TRACKING_PREFIXES = ("utm_",)

_HU_MAP = str.maketrans(
    {
        "á": "a", "é": "e", "í": "i", "ó": "o", "ö": "o", "ő": "o",
        "ú": "u", "ü": "u", "ű": "u", "Á": "a", "É": "e", "Í": "i",
        "Ó": "o", "Ö": "o", "Ő": "o", "Ú": "u", "Ü": "u", "Ű": "u",
    }
)


def slugify(text: str, max_len: int = 60) -> str:
    if not text:
        return "x"
    t = text.translate(_HU_MAP)
    t = unicodedata.normalize("NFKD", t)
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    t = t.encode("ascii", "ignore").decode("ascii").lower()
    t = re.sub(r"[^a-z0-9]+", "-", t)
    t = re.sub(r"-{2,}", "-", t).strip("-")
    if len(t) > max_len:
        t = t[:max_len].rstrip("-")
    return t or "x"


def _is_tracking(key: str) -> bool:
    k = key.lower()
    return k in TRACKING_PARAMS or any(k.startswith(p) for p in TRACKING_PREFIXES)


def normalize_url(url: str, base: Optional[str] = None) -> str:
    """Abszolút, fragment nélküli, kanonikus URL. A tartalmi query-ket megőrzi."""
    url = (url or "").strip()
    if not url:
        return ""
    if base:
        url = urljoin(base, url)
    if url.startswith("//"):
        url = "https:" + url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return ""
    host = parts.netloc.lower()
    # default portok le
    host = re.sub(r":(80|443)$", "", host)
    raw_path = re.sub(r"/{2,}", "/", parts.path or "/")
    norm_path = posixpath.normpath(raw_path)
    if not norm_path.startswith("/"):
        norm_path = "/" + norm_path
    if norm_path == "/.":
        norm_path = "/"
    path = norm_path
    # a gyökér maradjon "/", egyébként a záró slash-t levágjuk a kanonikus kulcshoz
    if len(path) > 1:
        path = path.rstrip("/")
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking(k)
    ]
    query.sort()
    return urlunsplit((parts.scheme, host, path, urlencode(query), ""))


def host_of(url: str) -> str:
    return urlsplit(url).netloc.lower()


def domain_key(host: str) -> str:
    """Közelítő regisztrálható domain (utolsó két címke) az azonos oldalcsalád felismeréséhez."""
    host = host.lower().split(":")[0]
    labels = host.split(".")
    return ".".join(labels[-2:]) if len(labels) >= 2 else host


def parse_datetime(value: Any) -> Optional[datetime]:
    """Mindenféle dátumformátumból időzónás (UTC) datetime, vagy None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)):
        try:
            dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        s = str(value).strip()
        if not s:
            return None
        dt = None
        # ISO 8601
        try:
            iso = s.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
        except ValueError:
            pass
        # RFC 2822 (RSS pubDate)
        if dt is None:
            try:
                dt = parsedate_to_datetime(s)
            except (TypeError, ValueError, IndexError):
                pass
        if dt is None:
            try:
                dt = dateutil_parser.parse(s, fuzzy=True)
            except (ValueError, OverflowError, TypeError):
                return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.astimezone(timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def from_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def rfc822(dt: Optional[datetime]) -> str:
    dt = (dt or utcnow()).astimezone(timezone.utc)
    return dt.strftime("%a, %d %b %Y %H:%M:%S +0000")


def collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def truncate(text: str, limit: int = 300) -> str:
    text = collapse_ws(text)
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.-") + "…"


def resolve_url(url: str, base: str) -> str:
    return normalize_url(url, base)


def url_path_label(url: str) -> str:
    """Olvasható címke az URL-ből (az utolsó értelmes path-szegmens)."""
    parts = urlsplit(url)
    segs = [s for s in parts.path.split("/") if s]
    if segs:
        label = segs[-1]
        label = re.sub(r"^\d+[-_]", "", label)
        label = label.replace("-", " ").replace("_", " ")
        return collapse_ws(label) or parts.netloc
    host = parts.netloc.lower()
    labels = host.split(".")
    sub = labels[0] if labels[0] not in ("www", "hu", "com") else ""
    return sub or host
