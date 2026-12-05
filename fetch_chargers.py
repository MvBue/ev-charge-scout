"""Build a compact chargers.json from the Swiss federal open data (BFE / ich-tanke-strom.ch)."""
import argparse
import gzip
import html
import json
import os
import re
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone

BASE = "https://data.geo.admin.ch/ch.bfe.ladestellen-elektromobilitaet"
OICP_URL = f"{BASE}/data/oicp/ch.bfe.ladestellen-elektromobilitaet.json"
# Prices and the station grouping only exist in the HTML popups of the GeoJSON layer.
GEOJSON_URL = f"{BASE}/data/ch.bfe.ladestellen-elektromobilitaet_en.json"
NO_PRICE = "Please consult your provider"
MIN_PRICED_SHARE = 0.1
# Rate limited to 2 requests per day per IP.
CHARGEPRICE_URL = "https://api.chargeprice.app/v1/opendata/charging_prices_ch"

PLUGS = {
    "Type 2 Outlet": "Type 2",
    "Type 2 Connector (Cable Attached)": "Type 2 cable",
    "Type 1 Connector (Cable Attached)": "Type 1",
    "CCS Combo 2 Plug (Cable Attached)": "CCS",
    "CCS Combo 1 Plug (Cable Attached)": "CCS1",
    "CHAdeMO": "CHAdeMO",
    # Swiss Superchargers carry CCS2; the BFE feed labels them "Tesla Connector".
    "Tesla Connector": "CCS",
    "Type J Swiss Standard": "Type 13",
}


def get_json(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": "ev-charge-scout", "Accept-Encoding": "gzip", **(headers or {})})
    with urllib.request.urlopen(req, timeout=120) as r:
        raw = r.read()
    return json.loads(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)


def power_kw(f):
    try:
        p = float(f.get("power") or 0)
    except ValueError:
        p = 0
    if p <= 0:
        v, a = float(f.get("Voltage") or 0), float(f.get("Amperage") or 0)
        p = v * a * (3 if f.get("powertype") == "AC_3_PHASE" else 1) / 1000
    return round(p, 1) if p > 0 else None


def current_type(f, plug):
    t = f.get("powertype")
    if t:
        return "DC" if t == "DC" else "AC"
    return "DC" if plug in ("CCS", "CCS1", "CHAdeMO") else "AC"


def station_name(r):
    raw = r.get("ChargingStationNames") or []
    names = {n.get("lang"): n["value"] for n in (raw if isinstance(raw, list) else [raw]) if n.get("value")}
    name = names.get("de") or names.get("en") or next(iter(names.values()), "")
    return name or ("Tesla Supercharger" if r["_op"] == "Tesla" else "")


def address(r):
    a = r.get("Address") or {}
    street = str(a.get("Street") or "").strip()
    city = " ".join(str(x) for x in (a.get("PostalCode"), a.get("City")) if x)
    return ", ".join(x for x in (street, city) if x)


def popup_text(desc):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", desc))).strip()


def evse_key(evse_id):
    return evse_id.replace("*", "").upper()


def restriction_text(r):
    if not r:
        return ""
    parts = []
    if r.get("min_duration"):
        parts.append(f"> {r['min_duration'] / 3600:g}h")
    if r.get("max_duration"):
        parts.append(f"< {r['max_duration'] / 3600:g}h")
    if r.get("start_time") or r.get("end_time"):
        parts.append(f"{r.get('start_time') or '00:00'}–{r.get('end_time') or '24:00'}")
    return f" ({', '.join(parts)})" if parts else ""


# TIME is per minute in this feed (despite the OCPI docs saying per hour): it matches the BFE price texts.
UNITS = {"ENERGY": "CHF/kWh", "TIME": "CHF/min", "PARKING_TIME": "CHF/min parking", "FLAT": "CHF/session"}


def tariff(elements):
    parts, kwh = [], None
    for el in elements:
        for pc in el["price_components"]:
            if not pc["price"] or pc["type"] not in UNITS:
                continue
            parts.append(f"{pc['price']:g} {UNITS[pc['type']]}{restriction_text(el.get('restrictions'))}")
            if pc["type"] == "ENERGY":
                kwh = pc["price"] if kwh is None else min(kwh, pc["price"])
    return " + ".join(parts), kwh


def previous_tariffs(url):
    out = defaultdict(set)
    for s in get_json(url)["stations"]:
        for p in s["points"]:
            for t in p.get("tariffs", []):
                for i in p["ids"]:
                    out[evse_key(i)] |= {(label, t["price"], t["kwh"]) for label in t["by"]}
    return out


def get_tariffs():
    key = os.environ.get("CHARGEPRICE_API_KEY")
    if not key:
        return {}
    try:
        d = get_json(CHARGEPRICE_URL, {"API-Key": key, "Content-Type": "application/json"})
    except Exception as e:  # an outage or the rate limit must not block the BFE update
        prev = os.environ.get("PREVIOUS_DATA_URL")
        print(f"Chargeprice failed ({e}), {'reusing ' + prev if prev else 'no tariffs'}")
        try:
            return previous_tariffs(prev) if prev else {}
        except Exception as e2:
            print(f"Previous data unavailable: {e2}")
            return {}
    inc = {(x["type"], x["id"]): x["attributes"] for x in d.get("included", [])}
    out = defaultdict(set)
    for r in d["data"]:
        text, kwh = tariff(r["attributes"]["elements"])
        if not text:  # all-zero tariffs are placeholders, not free charging
            continue
        rel = r["relationships"]
        label = f"{inc[('company', rel['emp']['data']['id'])]['name']} {inc[('tariff', rel['tariff']['data']['id'])]['name']}"
        out[evse_key(r["attributes"]["evse_id"])].add((label, text, kwh))
    return out


def point_tariffs(ids, tariffs):
    by_price = {}
    for i in ids:
        for label, text, kwh in tariffs.get(evse_key(i), ()):
            by_price.setdefault((text, kwh), set()).add(label)
    return sorted(({"price": t, "kwh": k, "by": sorted(b)} for (t, k), b in by_price.items()),
                  key=lambda x: (x["kwh"] is None, x["kwh"] or 0))


def build(oicp, geo, tariffs=None):
    tariffs = tariffs or {}
    evses = {}
    for op in oicp["EVSEData"]:
        for r in op["EVSEDataRecord"]:
            r["_op"] = op.get("OperatorName") or ""
            evses[r["EvseID"]] = r

    groups, prices = [], {}
    for feat in geo["features"]:
        desc = feat["properties"].get("description", "")
        m = re.search(r"stationids=([^\"&]+)", desc)
        ids = [i for i in (m.group(1).split(",") if m else [feat["id"]]) if i in evses]
        if not ids:
            continue
        p = re.search(r" Price (.*?) Access ", popup_text(desc) + " Access ")
        price = p.group(1).strip() if p and not p.group(1).startswith(NO_PRICE) else None
        groups.append(ids)
        for i in ids:
            prices[i] = price
    grouped = {i for g in groups for i in g}
    groups += [[i] for i in evses if i not in grouped]

    stations = []
    for ids in groups:
        first = evses[ids[0]]
        lat, lon = (float(x) for x in first["GeoCoordinates"]["Google"].split())
        points = defaultdict(list)
        for i in ids:
            r = evses[i]
            plug = PLUGS.get((r.get("Plugs") or [""])[0], (r.get("Plugs") or ["?"])[0])
            facs = r.get("ChargingFacilities") or [{}]
            best = max(facs, key=lambda f: power_kw(f) or 0)
            points[(power_kw(best), current_type(best, plug), plug)].append(i)
        stations.append({
            "lat": round(lat, 6), "lon": round(lon, 6),
            "name": station_name(first), "addr": address(first), "op": first["_op"],
            "access": first.get("Accessibility"), "open24": first.get("IsOpen24Hours"),
            "price": next((prices[i] for i in ids if prices.get(i)), None),
            "points": [{"kw": k[0], "type": k[1], "plug": k[2], "ids": v,
                        **({"tariffs": t} if (t := point_tariffs(v, tariffs)) else {})} for k, v in points.items()],
        })
    return stations


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="site/chargers.json")
    args = ap.parse_args()
    stations = build(get_json(OICP_URL), get_json(GEOJSON_URL), get_tariffs())
    n_price = sum(1 for s in stations if s["price"] or any("tariffs" in p for p in s["points"]))
    # Failing keeps the previous deploy live instead of shipping a copy without prices.
    if n_price < MIN_PRICED_SHARE * len(stations):
        raise SystemExit(f"Only {n_price} of {len(stations)} stations have a price, refusing to write {args.out}")
    out = {"meta": {"fetchedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "source": "BFE / ich-tanke-strom.ch (data.geo.admin.ch)"},
           "stations": stations}
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    n_evse = sum(len(p["ids"]) for s in stations for p in s["points"])
    n_tariff = sum(1 for s in stations if any("tariffs" in p for p in s["points"]))
    print(f"{len(stations)} stations, {n_evse} charge points, {n_price} with price ({n_tariff} from Chargeprice) -> {args.out}")


if __name__ == "__main__":
    main()
