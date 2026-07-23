"""Alerting.

A daily digest loses the best cars. Underpriced EVs from private sellers clear
in four to twelve hours. Underpriced dealer inventory lasts a day or two, and
the good ones get bought by other dealers before retail buyers see them.

Run collection every 10 to 15 minutes and push on two triggers:
  NEW   - a listing appears already scoring below the cutoff
  DROP  - an existing listing cuts price enough to cross the cutoff

The DROP trigger is where the edge sits. A dealer cutting 8% on day 40 has an
aging-inventory problem and will take less. A car underpriced on day 1 is
often underpriced for a reason the listing hides.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass

import requests


@dataclass
class Trigger:
    kind: str          # "NEW" or "DROP"
    listing_id: str
    headline: str
    body: str
    url: str


def price_drops(conn: sqlite3.Connection, min_pct: float = 4.0,
                lookback_days: int = 45) -> list[dict]:
    """Listings whose current price sits meaningfully below their first
    observed price. Age matters: `days_listed` feeds negotiating leverage."""
    rows = conn.execute(
        """
        WITH bounds AS (
          SELECT listing_id,
                 MIN(observed) AS first_obs,
                 MAX(observed) AS last_obs
          FROM price_history GROUP BY listing_id
        )
        SELECT l.*,
               fp.price AS first_price,
               lp.price AS current_price,
               julianday(b.last_obs) - julianday(b.first_obs) AS days_listed
        FROM bounds b
        JOIN price_history fp ON fp.listing_id = b.listing_id AND fp.observed = b.first_obs
        JOIN price_history lp ON lp.listing_id = b.listing_id AND lp.observed = b.last_obs
        JOIN listings l       ON l.listing_id  = b.listing_id
        WHERE l.active = 1
          AND fp.price > lp.price
          AND (fp.price - lp.price) * 100.0 / fp.price >= ?
          AND julianday('now') - julianday(b.first_obs) <= ?
        """,
        (min_pct, lookback_days),
    ).fetchall()
    return [dict(r) for r in rows]


def send_telegram(text: str, parse_mode: str | None = "HTML") -> bool:
    token, chat = os.environ.get("TG_BOT_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not (token and chat):
        return False
    payload = {"chat_id": chat, "text": text, "disable_web_page_preview": True}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    resp = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage", json=payload, timeout=15)
    return resp.ok


def send_telegram_document(path: str, caption: str = "") -> bool:
    """Send a file (the full report.md) as a Telegram document attachment."""
    token, chat = os.environ.get("TG_BOT_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not (token and chat):
        return False
    with open(path, "rb") as fh:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendDocument",
            data={"chat_id": chat, "caption": caption[:1024]},
            files={"document": ("report.md", fh, "text/markdown")},
            timeout=30,
        )
    return resp.ok


def send_pushover(title: str, text: str, url: str = "") -> bool:
    token, user = os.environ.get("PUSHOVER_TOKEN"), os.environ.get("PUSHOVER_USER")
    if not (token and user):
        return False
    resp = requests.post(
        "https://api.pushover.net/1/messages.json",
        data={"token": token, "user": user, "title": title, "message": text,
              "url": url, "priority": 1},
        timeout=15,
    )
    return resp.ok


def dispatch(triggers: list[Trigger]) -> int:
    sent = 0
    for t in triggers:
        text = f"<b>[{t.kind}] {t.headline}</b>\n{t.body}\n{t.url}"
        if send_telegram(text) or send_pushover(f"[{t.kind}] {t.headline}", t.body, t.url):
            sent += 1
    return sent
