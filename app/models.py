from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from typing import Any, Dict, Optional


@dataclass
class Source:
    id: str
    url: str
    title: str
    group: Optional[str] = None
    enabled: bool = True
    language: str = "hu"
    # auto: van feed_url -> feed, különben listaoldal-kinyerés
    # rss: csak feed; list: csak listaoldal-kinyerés
    mode: str = "auto"
    feed_url: Optional[str] = None
    refresh_minutes: int = 30
    max_items: int = 60
    max_new_items: int = 12
    render: bool = False
    list_selector: Optional[str] = None
    # JSON lista végpont (pl. WordPress REST API): ha meg van adva, a lista mód
    # ebből szerzi a cikk-jelölteket a HTML listaoldal helyett
    list_api_url: Optional[str] = None
    article_selector: Optional[str] = None
    date_selector: Optional[str] = None
    author_selector: Optional[str] = None
    # lista módban: a cikk csak akkor kerül be, ha az oldala visszalinkel a kategóriára
    membership_check: bool = True
    notes: Optional[str] = None
    # Doctor által feltárt infók (csak tájékoztatásul)
    discovered: Optional[Dict[str, Any]] = field(default=None, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if d.get("discovered") is None:
            d.pop("discovered", None)
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Source":
        known = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in (data or {}).items() if k in known}
        src = cls(**filtered)
        for attr in ("refresh_minutes", "max_items", "max_new_items"):
            try:
                setattr(src, attr, int(getattr(src, attr)))
            except (TypeError, ValueError):
                setattr(src, attr, getattr(cls, attr))  # type: ignore[arg-type]
        src.enabled = bool(src.enabled)
        src.render = bool(src.render)
        src.membership_check = bool(src.membership_check)
        return src

    @property
    def effective_mode(self) -> str:
        if self.mode in ("rss", "list"):
            return self.mode
        return "rss" if self.feed_url else "list"

    @property
    def base_interval(self) -> int:
        return max(5, int(self.refresh_minutes or 30))
