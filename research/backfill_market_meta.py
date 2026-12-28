#!/usr/bin/env python3
"""Fetch closed daily-temperature events for the 8 stations from Gamma (read-only)."""
from __future__ import annotations
import json, time
from pathlib import Path
import httpx

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "raw_v3"
RAW.mkdir(exist_ok=True)
H = {"User-Agent": "weather-edge-research/0.3 (+paper-trading research)"}
SERIES = {
    "KLGA": ("10005", "nyc-daily-weather"),
    "KORD": ("10726", "chicago-daily-weather"),
    "KDAL": ("10727", "dallas-daily-weather"),
    "KMIA": ("10728", "miami-daily-weather"),
    "KSEA": ("10734", "seattle-daily-weather"),
    "KATL": ("10739", "atlanta-daily-weather"),
    "EGLC": ("10006", "london-daily-weather"),
    "RKSI": ("10742", "seoul-daily-weather"),
}
CUTOFF = "2026-09-01T00:00:00Z"

def main():
    meta = {}
    for icao, (sid, slug) in SERIES.items():
        events = []
        offset = 0
        while True:
            r = httpx.get(
                "https://gamma-api.polymarket.com/events",
                params={
                    "series_id": sid,
                    "closed": "true",
                    "limit": 100,
                    "offset": offset,
                    "order": "endDate",
                    "ascending": "false",
                },
                headers=H,
                timeout=60.0,
            )
            r.raise_for_status()
            page = r.json()
            (RAW / f"gamma_series_{sid}_offset{offset}.json").write_text(
                json.dumps({"meta": {"url": str(r.url), "status": r.status_code}, "body": page}, indent=2)
            )
            print(icao, sid, "offset", offset, "n", len(page))
            if not page:
                break
            events.extend(page)
            oldest = min(e.get("endDate", "") for e in page)
            if oldest < CUTOFF or len(page) < 100:
                break
            offset += 100
            time.sleep(0.15)
        # Keep only weather daily events in range; save compact normalized metadata
        keep = []
        for e in events:
            if e.get("seriesSlug") not in (slug, None) and e.get("series") and not any(str(s.get("id")) == sid for s in e.get("series", [])):
                continue
            if (e.get("endDate") or "") < CUTOFF:
                continue
            markets = []
            for m in e.get("markets", []):
                tokens = m.get("clobTokenIds")
                if isinstance(tokens, str):
                    try: tokens = json.loads(tokens)
                    except Exception: tokens = []
                prices = m.get("outcomePrices")
                if isinstance(prices, str):
                    try: prices = json.loads(prices)
                    except Exception: prices = None
                markets.append({
                    "id": m.get("id"),
                    "question": m.get("question"),
                    "groupItemTitle": m.get("groupItemTitle"),
                    "conditionId": m.get("conditionId"),
                    "startDate": m.get("startDate"),
                    "endDate": m.get("endDate"),
                    "closed": m.get("closed"),
                    "outcomes": m.get("outcomes"),
                    "outcomePrices": prices,
                    "clobTokenIds": tokens,
                    "volume": m.get("volume"),
                    "lastTradePrice": m.get("lastTradePrice"),
                })
            keep.append({
                "id": e.get("id"),
                "slug": e.get("slug"),
                "title": e.get("title"),
                "startDate": e.get("startDate"),
                "endDate": e.get("endDate"),
                "closed": e.get("closed"),
                "closedTime": e.get("closedTime"),
                "volume": e.get("volume"),
                "markets": markets,
            })
        keep.sort(key=lambda x: (x.get("endDate") or "", x["id"]))
        meta[icao] = {"icao": icao, "series_id": sid, "series_slug": slug, "events": keep}
        print("  kept", len(keep), "events", keep[0]["slug"] if keep else None, "to", keep[-1]["slug"] if keep else None)
        time.sleep(0.15)
    (ROOT / "backfill_market_meta.json").write_text(json.dumps(meta, indent=2))

if __name__ == "__main__":
    main()
