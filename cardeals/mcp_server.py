"""MCP server exposing the local deal database to Claude.

MCP does not supply car data. Nobody publishes a "car listings MCP server"
you plug into. MCP moves the other direction: you own the pipeline, then wrap
it as a server so an assistant queries your data in plain language.

Install:  pip install "mcp[cli]"
Register in Claude Desktop config:

    {"mcpServers": {"cardeals": {
        "command": "python",
        "args": ["-m", "cardeals.mcp_server"],
        "env": {"DEALS_DB": "/absolute/path/deals.db"}}}}
"""

from __future__ import annotations

import os
from dataclasses import asdict

from mcp.server.fastmcp import FastMCP

from .score import score_model
from .store import Store

mcp = FastMCP("cardeals")
DB = os.environ.get("DEALS_DB", "deals.db")


@mcp.tool()
def best_deals(make: str, model: str, limit: int = 10) -> list[dict]:
    """Rank active listings for a model by how far below fitted market price
    they sit. Negative deal_score means underpriced."""
    store = Store(DB)
    comps = [dict(r) for r in store.comps(make, model)]
    live = [dict(r) for r in store.unreported_active(make, model)]
    return [asdict(s) for s in score_model(comps, live)[:limit]]


@mcp.tool()
def price_curve(make: str, model: str, year: int) -> dict:
    """Observed price versus mileage for one model year. Use it to sanity check
    whether an asking price sits inside the normal band."""
    store = Store(DB)
    rows = [dict(r) for r in store.comps(make, model) if r["year"] == year]
    points = sorted(((r["mileage"], r["price"]) for r in rows if r["mileage"]))
    return {"n": len(points), "points": points}


@mcp.tool()
def search(make: str, model: str, max_price: int, max_mileage: int) -> list[dict]:
    """Filter active listings by hard constraints."""
    store = Store(DB)
    rows = store.unreported_active(make, model)
    return [
        dict(r)
        for r in rows
        if r["price"] <= max_price and (r["mileage"] or 0) <= max_mileage
    ]


if __name__ == "__main__":
    mcp.run()
