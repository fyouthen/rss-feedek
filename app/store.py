from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

from .util import iso, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    source_id TEXT NOT NULL,
    guid TEXT NOT NULL,
    link TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    author TEXT,
    published_at TEXT,
    updated_at TEXT,
    summary TEXT NOT NULL DEFAULT '',
    content_html TEXT NOT NULL DEFAULT '',
    image_url TEXT,
    images TEXT NOT NULL DEFAULT '[]',
    categories TEXT NOT NULL DEFAULT '[]',
    first_seen TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    PRIMARY KEY (source_id, guid)
);
CREATE INDEX IF NOT EXISTS idx_items_source_pub ON items(source_id, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_items_source_link ON items(source_id, link);

CREATE TABLE IF NOT EXISTS skipped_links (
    source_id TEXT NOT NULL,
    link TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    first_seen TEXT NOT NULL,
    PRIMARY KEY (source_id, link)
);

CREATE TABLE IF NOT EXISTS source_state (
    source_id TEXT PRIMARY KEY,
    etag TEXT,
    last_modified TEXT,
    interval_minutes INTEGER,
    consecutive_empty INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    last_run_at TEXT,
    last_success_at TEXT,
    last_status TEXT,
    last_error TEXT,
    last_new_items INTEGER NOT NULL DEFAULT 0,
    next_run_at TEXT,
    total_items INTEGER NOT NULL DEFAULT 0,
    membership_disabled INTEGER NOT NULL DEFAULT 0
);
"""

STATE_DEFAULTS: Dict[str, Any] = {
    "etag": None,
    "last_modified": None,
    "interval_minutes": None,
    "consecutive_empty": 0,
    "failures": 0,
    "last_run_at": None,
    "last_success_at": None,
    "last_status": None,
    "last_error": None,
    "last_new_items": 0,
    "next_run_at": None,
    "total_items": 0,
    "membership_disabled": 0,
}


@dataclass
class Item:
    source_id: str
    guid: str
    link: str
    title: str
    author: Optional[str] = None
    published_at: Optional[str] = None  # ISO UTC
    updated_at: Optional[str] = None
    summary: str = ""
    content_html: str = ""
    image_url: Optional[str] = None
    images: Optional[List[str]] = None
    categories: Optional[List[str]] = None
    first_seen: str = ""
    content_hash: str = ""


def content_hash(
    title: str,
    author: Optional[str],
    published_at: Optional[str],
    updated_at: Optional[str],
    content_html: str,
    categories: Iterable[str],
) -> str:
    payload = json.dumps(
        [title, author, published_at, updated_at, content_html, list(categories)],
        ensure_ascii=False,
        sort_keys=False,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


class Store:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(source_state)")}
        if "membership_disabled" not in cols:
            self.conn.execute("ALTER TABLE source_state ADD COLUMN membership_disabled INTEGER NOT NULL DEFAULT 0")

    def close(self) -> None:
        self.conn.close()

    # ---------------------------- items ----------------------------

    def _row_to_item(self, row: sqlite3.Row) -> Item:
        return Item(
            source_id=row["source_id"],
            guid=row["guid"],
            link=row["link"],
            title=row["title"],
            author=row["author"],
            published_at=row["published_at"],
            updated_at=row["updated_at"],
            summary=row["summary"],
            content_html=row["content_html"],
            image_url=row["image_url"],
            images=json.loads(row["images"] or "[]"),
            categories=json.loads(row["categories"] or "[]"),
            first_seen=row["first_seen"],
            content_hash=row["content_hash"],
        )

    def known_keys(self, source_id: str) -> Set[str]:
        """A már tárolt itemek guid és link (casefold) kulcsai."""
        out: Set[str] = set()
        for row in self.conn.execute("SELECT guid, link FROM items WHERE source_id = ?", (source_id,)):
            out.add(("guid", row["guid"]))
            out.add(("link", (row["link"] or "").casefold()))
        return out

    def skipped_links(self, source_id: str) -> Set[str]:
        return {
            r["link"].casefold()
            for r in self.conn.execute("SELECT link FROM skipped_links WHERE source_id = ?", (source_id,))
        }

    def add_skipped_link(self, source_id: str, link: str, reason: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO skipped_links (source_id, link, reason, first_seen) VALUES (?,?,?,?)",
            (source_id, link, reason[:200], iso(utcnow()) or ""),
        )
        self.conn.commit()

    def clear_skipped_links(self, source_id: str) -> None:
        self.conn.execute("DELETE FROM skipped_links WHERE source_id = ?", (source_id,))
        self.conn.commit()

    def prune_skipped_links(self, older_than_days: int = 14) -> int:
        from datetime import timedelta

        cutoff = iso(utcnow() - timedelta(days=older_than_days)) or ""
        cur = self.conn.execute("DELETE FROM skipped_links WHERE first_seen < ?", (cutoff,))
        self.conn.commit()
        return cur.rowcount or 0

    def get_item(self, source_id: str, guid: str) -> Optional[Item]:
        row = self.conn.execute(
            "SELECT * FROM items WHERE source_id = ? AND guid = ?", (source_id, guid)
        ).fetchone()
        return self._row_to_item(row) if row else None

    def upsert_item(self, item: Item) -> str:
        images = item.images or []
        categories = item.categories or []
        h = content_hash(item.title, item.author, item.published_at, item.updated_at, item.content_html, categories)
        now_iso = item.first_seen or iso(utcnow())
        existing = self.get_item(item.source_id, item.guid)
        if existing is None:
            self.conn.execute(
                """INSERT INTO items (source_id, guid, link, title, author, published_at, updated_at,
                       summary, content_html, image_url, images, categories, first_seen, content_hash)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    item.source_id, item.guid, item.link, item.title, item.author,
                    item.published_at, item.updated_at, item.summary, item.content_html,
                    item.image_url, json.dumps(images, ensure_ascii=False),
                    json.dumps(categories, ensure_ascii=False), now_iso, h,
                ),
            )
            self.conn.commit()
            return "new"
        if existing.content_hash == h:
            return "same"
        self.conn.execute(
            """UPDATE items SET link=?, title=?, author=?, published_at=?, updated_at=?, summary=?,
                   content_html=?, image_url=?, images=?, categories=?, content_hash=?
               WHERE source_id=? AND guid=?""",
            (
                item.link, item.title, item.author, item.published_at, item.updated_at,
                item.summary, item.content_html, item.image_url,
                json.dumps(images, ensure_ascii=False),
                json.dumps(categories, ensure_ascii=False), h,
                item.source_id, item.guid,
            ),
        )
        self.conn.commit()
        return "updated"

    def get_items(self, source_id: str, limit: int = 60) -> List[Item]:
        rows = self.conn.execute(
            """SELECT * FROM items WHERE source_id = ?
               ORDER BY COALESCE(published_at, first_seen) DESC, first_seen DESC, rowid DESC
               LIMIT ?""",
            (source_id, int(limit)),
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def get_all_items(self, source_id: Optional[str] = None) -> List[Item]:
        if source_id:
            rows = self.conn.execute(
                "SELECT * FROM items WHERE source_id = ? ORDER BY rowid", (source_id,)
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM items ORDER BY source_id, rowid").fetchall()
        return [self._row_to_item(r) for r in rows]

    def delete_item(self, source_id: str, guid: str) -> bool:
        cur = self.conn.execute(
            "DELETE FROM items WHERE source_id = ? AND guid = ?", (source_id, guid)
        )
        self.conn.commit()
        return bool(cur.rowcount)

    def count_items(self, source_id: str) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS c FROM items WHERE source_id = ?", (source_id,)).fetchone()
        return int(row["c"]) if row else 0

    def prune_items(self, source_id: str, keep: int = 500) -> int:
        """Ne nőjön korlátlanul a DB: a legrégebbi itemeket levágjuk."""
        cur = self.conn.execute(
            """DELETE FROM items WHERE source_id = ? AND guid NOT IN (
                   SELECT guid FROM items WHERE source_id = ?
                   ORDER BY COALESCE(published_at, first_seen) DESC, first_seen DESC, rowid DESC
                   LIMIT ?)""",
            (source_id, source_id, int(keep)),
        )
        self.conn.commit()
        return cur.rowcount or 0

    # ---------------------------- state ----------------------------

    def get_state(self, source_id: str) -> Dict[str, Any]:
        row = self.conn.execute("SELECT * FROM source_state WHERE source_id = ?", (source_id,)).fetchone()
        state = dict(STATE_DEFAULTS)
        if row:
            state.update(dict(row))
        state["source_id"] = source_id
        return state

    def save_state(self, source_id: str, **fields: Any) -> None:
        allowed = set(STATE_DEFAULTS)
        clean = {k: v for k, v in fields.items() if k in allowed}
        if not clean:
            return
        existing = self.conn.execute("SELECT source_id FROM source_state WHERE source_id = ?", (source_id,)).fetchone()
        if existing is None:
            cols = ["source_id"] + list(clean)
            vals = [source_id] + [clean[k] for k in clean]
            placeholders = ",".join("?" for _ in cols)
            self.conn.execute(f"INSERT INTO source_state ({','.join(cols)}) VALUES ({placeholders})", vals)
        else:
            sets = ", ".join(f"{k} = ?" for k in clean)
            self.conn.execute(f"UPDATE source_state SET {sets} WHERE source_id = ?", list(clean.values()) + [source_id])
        self.conn.commit()

    def all_states(self) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for row in self.conn.execute("SELECT * FROM source_state"):
            d = dict(row)
            out[d["source_id"]] = d
        return out
