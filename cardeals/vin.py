"""VIN enrichment.

Listing trim strings are garbage. Dealers write "i4 eDrive40 Gran Coupe",
"i4 40", "eDrive 40", and "i4" for the same car, which fragments your trim
dummies and wrecks the regression. Decoding the VIN gives one canonical trim
per vehicle and turns a noisy categorical into a clean one.

NHTSA vPIC is free, keyless, and authoritative for build data. It knows
nothing about a specific car's history, only what left the factory.

Recalls come from a second free NHTSA endpoint. An open recall is leverage in
negotiation and a signal the seller skipped service.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any

import requests

VPIC = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{vin}?format=json"
VPIC_BATCH = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVINValuesBatch/"
RECALLS = "https://api.nhtsa.gov/recalls/recallsByVehicle"

TIMEOUT = 25

FIELDS = {
    "Make": "make",
    "Model": "model",
    "ModelYear": "year",
    "Series": "series",
    "Trim": "trim_raw",
    "BodyClass": "body",
    "DriveType": "drive",
    "ElectrificationLevel": "electrification",
    "BatteryKWh": "battery_kwh",
    "EngineKW": "motor_kw",
    "PlantCountry": "plant_country",
    "ErrorCode": "error_code",
}


def decode_batch(vins: list[str], chunk: int = 45) -> dict[str, dict[str, Any]]:
    """Decode up to 50 VINs per request. Returns {vin: fields}.

    vPIC applies rate limits without publishing exact numbers, so this sleeps
    between chunks. Cache results: a VIN's build data never changes, so decode
    each one once and store it forever.
    """
    out: dict[str, dict[str, Any]] = {}
    vins = [v for v in vins if v and len(v) == 17]
    for i in range(0, len(vins), chunk):
        batch = vins[i : i + chunk]
        resp = requests.post(
            VPIC_BATCH,
            data={"format": "json", "data": ";".join(batch)},
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        for row in resp.json().get("Results", []):
            vin = row.get("VIN")
            if not vin:
                continue
            out[vin] = {dest: row.get(src) or None for src, dest in FIELDS.items()}
        time.sleep(1.5)
    return out


def _normalize_trim(model: str | None, raw: str) -> str:
    """Collapse noisy trim strings into a stable label per model.

    Tesla is the reason this exists: vPIC returns no Trim/Series for Tesla, so
    the value falls back to the MarketCheck build.version, which is inconsistent
    ('Dual Motor All-Whel Drive Long Range', 'Long Range', 'Standard Range
    Plus', note the source typo). Without collapsing these, every Model 3 gets
    its own trim dummy and the regression fragments. BMW/Hyundai labels are
    already clean, so they pass through untouched.
    """
    raw = raw.strip()
    m = (model or "").lower()
    low = raw.lower()
    if "model 3" in m or "model s" in m or "model x" in m or "model y" in m:
        if "performance" in low:
            return "Performance"
        if "long range" in low:
            return "Long Range"
        if "standard range" in low:
            return "Standard Range"
        # 'Base', '-', or empty version → the entry-level Standard Range.
        if raw and low not in ("base", "-", "--", "n/a"):
            return raw
        return "Standard Range"
    return raw if raw and raw not in ("-", "--") else "unknown"


def canonical_trim(decoded: dict[str, Any], fallback: str | None) -> str:
    """Collapse vPIC output into one trim label per car.

    vPIC populates Series/Trim for BMW and Hyundai but leaves both empty for
    Tesla, so the fallback (the listing's own trim, i.e. build.version) carries
    the signal there. Whatever we land on gets normalized per-model so noisy
    variants collapse instead of shattering the trim dummies.
    """
    model = decoded.get("model")
    for key in ("trim_raw", "series"):
        val = (decoded.get(key) or "").strip()
        if val:
            val = val.replace("Gran Coupe", "").replace("Sedan", "").strip()
            return _normalize_trim(model, val)
    fb = (fallback or "").strip()
    if fb:
        return _normalize_trim(model, fb)
    return "unknown"


def open_recalls(make: str, model: str, year: int) -> list[dict]:
    """NHTSA reports recalls at the make/model/year level, not per VIN.
    Treat the result as "campaigns this car might carry" and verify the
    specific VIN with a dealer before buying."""
    resp = requests.get(
        RECALLS,
        params={"make": make, "model": model, "modelYear": year},
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json().get("results", [])


VIN_CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS vin_decode (
    vin TEXT PRIMARY KEY,
    make TEXT, model TEXT, year INTEGER, series TEXT, trim_raw TEXT,
    body TEXT, drive TEXT, electrification TEXT,
    battery_kwh REAL, motor_kw REAL, plant_country TEXT,
    canonical TEXT, decoded_at TEXT
);
"""


def enrich_store(conn: sqlite3.Connection, limit: int = 300) -> int:
    """Decode every VIN in `listings` lacking a cache entry, then overwrite the
    listing trim with the canonical one. Run after each collection pass."""
    conn.executescript(VIN_CACHE_SCHEMA)

    # Self-heal already-cached trims: a cached VIN is never re-decoded, so when a
    # normalization rule changes (e.g. Tesla '-'/empty -> 'Standard Range') the
    # old canonical would stick forever. Re-derive the suspicious ones in place.
    for vin, model, trim_raw, series, canon in conn.execute(
            "SELECT vin, model, trim_raw, series, canonical FROM vin_decode "
            "WHERE canonical IS NULL OR canonical IN ('-', '--', '', 'unknown')").fetchall():
        fixed = canonical_trim({"model": model, "trim_raw": trim_raw, "series": series}, canon)
        if fixed != canon:
            conn.execute("UPDATE vin_decode SET canonical = ? WHERE vin = ?", (fixed, vin))
            conn.execute("UPDATE listings SET trim = ? WHERE vin = ?", (fixed, vin))
    conn.commit()

    rows = conn.execute(
        """SELECT DISTINCT l.vin, l.trim FROM listings l
           LEFT JOIN vin_decode v ON v.vin = l.vin
           WHERE l.vin IS NOT NULL AND v.vin IS NULL LIMIT ?""",
        (limit,),
    ).fetchall()
    if not rows:
        return 0

    fallbacks = {r[0]: r[1] for r in rows}
    decoded = decode_batch([r[0] for r in rows])
    now = time.strftime("%Y-%m-%dT%H:%M:%S")

    for vin, fields in decoded.items():
        if str(fields.get("error_code", "")).split(",")[0] not in ("0", "", None):
            continue
        canon = canonical_trim(fields, fallbacks.get(vin))
        conn.execute(
            """INSERT OR REPLACE INTO vin_decode
               (vin, make, model, year, series, trim_raw, body, drive,
                electrification, battery_kwh, motor_kw, plant_country,
                canonical, decoded_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (vin, fields.get("make"), fields.get("model"), fields.get("year"),
             fields.get("series"), fields.get("trim_raw"), fields.get("body"),
             fields.get("drive"), fields.get("electrification"),
             fields.get("battery_kwh"), fields.get("motor_kw"),
             fields.get("plant_country"), canon, now),
        )
        conn.execute("UPDATE listings SET trim = ? WHERE vin = ?", (canon, vin))
    conn.commit()
    return len(decoded)
