"""SQLite persistence for vehicle listings.

Design notes:
- `listing_id` is a stable hash of (source, source_id). Sources reuse VINs
  across dealers, so VIN alone is not a primary key.
- Every price change is appended to `price_history`, which lets the scorer
  reward listings whose asking price dropped and flag stale inventory.
- `first_seen` drives the "newly listed" filter in the daily report.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    listing_id   TEXT PRIMARY KEY,
    source       TEXT NOT NULL,
    source_id    TEXT NOT NULL,
    vin          TEXT,
    make         TEXT NOT NULL,
    model        TEXT NOT NULL,
    trim         TEXT,
    year         INTEGER NOT NULL,
    mileage      INTEGER,
    price        INTEGER NOT NULL,
    city         TEXT,
    state        TEXT,
    lat          REAL,
    lon          REAL,
    seller_type  TEXT,
    title_status TEXT,
    one_owner    INTEGER,
    url          TEXT,
    raw          TEXT,
    first_seen   TEXT NOT NULL,
    last_seen    TEXT NOT NULL,
    active       INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_listings_model ON listings(make, model, year);
CREATE INDEX IF NOT EXISTS idx_listings_seen  ON listings(first_seen);

CREATE TABLE IF NOT EXISTS price_history (
    listing_id TEXT NOT NULL,
    observed   TEXT NOT NULL,
    price      INTEGER NOT NULL,
    PRIMARY KEY (listing_id, observed)
);

CREATE TABLE IF NOT EXISTS reported (
    listing_id TEXT PRIMARY KEY,
    reported_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Listing:
    source: str
    source_id: str
    make: str
    model: str
    year: int
    price: int
    vin: Optional[str] = None
    trim: Optional[str] = None
    mileage: Optional[int] = None
    city: Optional[str] = None
    state: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    seller_type: Optional[str] = None
    title_status: Optional[str] = None
    one_owner: Optional[bool] = None
    url: Optional[str] = None
    raw: dict = field(default_factory=dict)

    @property
    def listing_id(self) -> str:
        key = f"{self.source}:{self.source_id}".encode()
        return hashlib.sha1(key).hexdigest()[:16]


class Store:
    def __init__(self, path: str | Path = "deals.db", busy_timeout_ms: int = 30000):
        # timeout lets sqlite's own busy handler wait on a competing writer
        # instead of raising immediately; WAL below lets readers proceed during
        # a write. Together they keep an overlapping cron run from corrupting or
        # crashing on the DB. WAL is persistent (a DB-level pragma) but harmless
        # to re-issue each connection.
        self.conn = sqlite3.connect(str(path), timeout=busy_timeout_ms / 1000)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after a DB was first created (e.g. one_owner)."""
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(listings)")}
        if "one_owner" not in cols:
            self.conn.execute("ALTER TABLE listings ADD COLUMN one_owner INTEGER")

    def upsert(self, listings: Iterable[Listing]) -> tuple[int, int]:
        """Insert or refresh listings. Returns (new_count, updated_count)."""
        now = _now()
        new = updated = 0
        cur = self.conn.cursor()
        for lst in listings:
            lid = lst.listing_id
            row = cur.execute(
                "SELECT price FROM listings WHERE listing_id = ?", (lid,)
            ).fetchone()
            payload = asdict(lst)
            payload["raw"] = json.dumps(lst.raw, default=str)
            if row is None:
                cur.execute(
                    """INSERT INTO listings (listing_id, source, source_id, vin, make,
                       model, trim, year, mileage, price, city, state, lat, lon,
                       seller_type, title_status, one_owner, url, raw, first_seen,
                       last_seen, active)
                       VALUES (:listing_id, :source, :source_id, :vin, :make, :model,
                       :trim, :year, :mileage, :price, :city, :state, :lat, :lon,
                       :seller_type, :title_status, :one_owner, :url, :raw, :seen, :seen, 1)""",
                    {**payload, "listing_id": lid, "seen": now},
                )
                new += 1
            else:
                cur.execute(
                    """UPDATE listings SET price = :price, mileage = :mileage,
                       last_seen = :seen, active = 1, raw = :raw,
                       title_status = :title_status, one_owner = :one_owner
                       WHERE listing_id = :listing_id""",
                    {**payload, "listing_id": lid, "seen": now},
                )
                updated += 1
            cur.execute(
                "INSERT OR IGNORE INTO price_history VALUES (?, ?, ?)",
                (lid, now, lst.price),
            )
        self.conn.commit()
        return new, updated

    def deactivate_stale(self, days: int = 4) -> int:
        """Mark listings we haven't observed in `days` as inactive — they've most
        likely sold or been pulled. They stay in the table as comps; they just
        drop out of the 'currently available' report. Cheap reported cars are in
        our daily pull window, so an unseen one really is gone."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        cur = self.conn.execute(
            "UPDATE listings SET active = 0 WHERE active = 1 AND last_seen < ?", (cutoff,))
        self.conn.commit()
        return cur.rowcount

    def deactivate_missing(self, source: str, seen_ids: set[str]) -> int:
        """Mark listings absent from the latest pull as sold or pulled."""
        cur = self.conn.cursor()
        rows = cur.execute(
            "SELECT listing_id FROM listings WHERE source = ? AND active = 1", (source,)
        ).fetchall()
        gone = [r["listing_id"] for r in rows if r["listing_id"] not in seen_ids]
        cur.executemany(
            "UPDATE listings SET active = 0 WHERE listing_id = ?", [(g,) for g in gone]
        )
        self.conn.commit()
        return len(gone)

    def comps(self, make: str, model: str) -> list[sqlite3.Row]:
        """All observed listings for a model, sold or active. Sold rows still
        carry pricing signal, so the comp set intentionally includes them."""
        return self.conn.execute(
            """SELECT * FROM listings
               WHERE make = ? COLLATE NOCASE AND model = ? COLLATE NOCASE
                 AND price > 3000 AND mileage IS NOT NULL""",
            (make, model),
        ).fetchall()

    def all_comps(self) -> list[sqlite3.Row]:
        """Every observed listing across all models, for discovery-mode grouping.
        Sold rows are kept — they still carry pricing signal."""
        return self.conn.execute(
            """SELECT * FROM listings
               WHERE price > 3000 AND mileage IS NOT NULL AND year > 0"""
        ).fetchall()

    def active(self, make: str, model: str) -> list[sqlite3.Row]:
        """All currently-active listings for a model, regardless of whether they
        were reported before. The daily digest uses this so it always shows the
        best deal on the market today, not just brand-new arrivals."""
        return self.conn.execute(
            """SELECT * FROM listings
               WHERE make = ? COLLATE NOCASE AND model = ? COLLATE NOCASE
                 AND active = 1""",
            (make, model),
        ).fetchall()

    def all_active(self) -> list[sqlite3.Row]:
        """Every active listing across all models (discovery candidates)."""
        return self.conn.execute(
            "SELECT * FROM listings WHERE active = 1"
        ).fetchall()

    def all_active_unreported(self) -> list[sqlite3.Row]:
        """Active, not-yet-reported listings across all models (discovery candidates)."""
        return self.conn.execute(
            """SELECT l.* FROM listings l
               LEFT JOIN reported r ON r.listing_id = l.listing_id
               WHERE l.active = 1 AND r.listing_id IS NULL"""
        ).fetchall()

    def unreported_active(self, make: str, model: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT l.* FROM listings l
               LEFT JOIN reported r ON r.listing_id = l.listing_id
               WHERE l.make = ? COLLATE NOCASE AND l.model = ? COLLATE NOCASE
                 AND l.active = 1 AND r.listing_id IS NULL""",
            (make, model),
        ).fetchall()

    def mark_reported(self, listing_ids: Iterable[str]) -> None:
        now = _now()
        self.conn.executemany(
            "INSERT OR IGNORE INTO reported VALUES (?, ?)",
            [(lid, now) for lid in listing_ids],
        )
        self.conn.commit()

    def close(self) -> None:
        """Fold the WAL back into the main db file and close. The CI job commits
        only deals.db to the data branch, so the -wal sidecar must be checkpointed
        first or the newest rows would be left behind."""
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            self.conn.close()
