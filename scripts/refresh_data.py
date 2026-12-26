#!/usr/bin/env python3
"""Refresh data.json for the Jersey City Apartment & Daycare Tracker.

Standard-library only, atomic file swaps with mode 0644 for nginx, and safe
fail-closed behavior (never clobbers data.json with partial or invalid output,
and never attempts to bypass HTTP 403 / CAPTCHA / anti-bot gates).

Usage on your Linux VPS:
  # 1. Inspect what each building page exposes from your VPS IP:
  /usr/bin/python3 scripts/refresh_data.py --discover

  # 2. Dry-run a refresh without modifying data.json:
  /usr/bin/python3 scripts/refresh_data.py --dry-run

  # 3. Run for real (e.g. from cron):
  /usr/bin/python3 scripts/refresh_data.py

  # 4. Optional per-building feed overrides (copy scripts/sources.example.json):
  /usr/bin/python3 scripts/refresh_data.py --config scripts/sources.json
"""

from __future__ import annotations

import argparse
import gzip
import html as html_lib
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_DATA_PATH = SCRIPT_DIR.parent / "data.json"
DEFAULT_CONFIG_PATH = SCRIPT_DIR / "sources.json"
SQFT_TO_M2 = 0.092903

USER_AGENT = (
    "Mozilla/5.0 (compatible; jc-apts-tracker/1.0; "
    "+https://github.com/ecsark/jc-apts)"
)

ALLOWED_REFRESH_FIELDS = {
    "rentMin",
    "rentMax",
    "concession",
    "hasConcession",
    "sizeMinM2",
    "sizeMaxM2",
    "sizeMinSqft",
    "sizeMaxSqft",
    "floorPlans",
    "lastChecked",
}

BOT_CHALLENGE_MARKERS = (
    "cf-browser-verification",
    "challenge-platform",
    "just a moment...",
    "attention required! | cloudflare",
    "g-recaptcha",
    "hcaptcha",
    "turnstile",
    "verify you are human",
    "access denied",
)

PLATFORM_PATTERNS: dict[str, re.Pattern[str]] = {
    "sightmap": re.compile(r"https?://(?:www\.)?sightmap\.com/(?:embed|app/api)/[^\s\"'<>)]+", re.I),
    "rentcafe": re.compile(r"https?://[a-z0-9.-]*rentcafe\.com[^\s\"'<>)]*", re.I),
    "realpage": re.compile(r"realpage\.com|onelite|activebuilding", re.I),
    "entrata": re.compile(r"entrata\.com|residentportal", re.I),
    "yardi": re.compile(r"yardi|rentcafe", re.I),
    "next_data": re.compile(r'<script[^>]+id=["\']__NEXT_DATA__["\']', re.I),
    "wp_json": re.compile(r"wp-json", re.I),
    "json_ld": re.compile(r'application/ld\+json', re.I),
}

JSON_LD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.I | re.S,
)
TWO_BR_NAME_RE = re.compile(r"\b(2\s*br|2\s*bed(?:room)?s?|two[\s-]*bed(?:room)?s?)\b", re.I)
CONCESSION_RE = re.compile(
    r"\b((?:\d+(?:\.\d+)?)\s*(?:months?|mos?\.?)\s*free(?:\s+on\s+[^.,;\n<]{1,40})?|"
    r"\$[\d,]{3,5}\s*(?:move[- ]?in|leasing|look[- ]?(?:and|&)[- ]?lease)\s*credit)\b",
    re.I,
)


def http_get(url: str, timeout: int = 20, accept: str = "text/html,application/json;q=0.9,*/*;q=0.8") -> tuple[int, str, str]:
    """Fetch a URL using stdlib urllib. Returns (status_code, content_type, text)."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Encoding": "gzip",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        encoding = (resp.headers.get("Content-Encoding") or "").lower()
        if "gzip" in encoding:
            raw = gzip.decompress(raw)
        ctype = (resp.headers.get("Content-Type") or "").lower()
        charset = resp.headers.get_content_charset() or "utf-8"
        text = raw.decode(charset, errors="replace")
        return resp.status, ctype, text


def is_bot_challenge(status: int, text: str) -> bool:
    if status in (401, 403, 429, 503):
        return True
    sample = text[:15000].lower()
    # Only flag challenge pages when it's clearly an interstitial/gate, not a normal page mentioning captcha.
    if len(text) < 25000:
        if any(marker in sample for marker in BOT_CHALLENGE_MARKERS):
            return True
    return any(
        marker in sample
        for marker in ("cf-browser-verification", "attention required! | cloudflare", "verify you are human")
    )


def strip_html(raw: str) -> str:
    cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.I | re.S)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html_lib.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def detect_platform_and_embeds(text: str) -> dict[str, Any]:
    hints: list[str] = []
    embeds: dict[str, list[str]] = {}
    for name, pattern in PLATFORM_PATTERNS.items():
        matches = pattern.findall(text)
        if not matches:
            continue
        hints.append(name)
        if name in ("sightmap", "rentcafe"):
            unique_urls: list[str] = []
            for m in matches:
                if isinstance(m, str) and m.startswith("http") and m not in unique_urls:
                    unique_urls.append(m)
            if unique_urls:
                embeds[name] = unique_urls[:5]
    return {"hints": sorted(set(hints)), "embeds": embeds}


def parse_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = re.sub(r"[^\d.]", "", value)
        if cleaned:
            try:
                return float(cleaned)
            except ValueError:
                return None
    return None


def normalize_plan(
    unit: str,
    price: float,
    sqft: float | None = None,
    move_in: str = "",
    note: str = "",
) -> dict[str, Any]:
    size_sqft = int(round(sqft)) if sqft and sqft > 0 else None
    size_m2 = int(round(size_sqft * SQFT_TO_M2)) if size_sqft else None
    plan: dict[str, Any] = {
        "unit": unit.strip(),
        "price": int(round(price)),
    }
    if size_m2 is not None:
        plan["sizeM2"] = size_m2
    if size_sqft is not None:
        plan["sizeSqft"] = size_sqft
    if move_in:
        plan["moveIn"] = str(move_in)[:10]
    if note:
        plan["note"] = note.strip()
    return plan


def build_update_from_plans(
    plans: list[dict[str, Any]],
    today: str,
    concession: str | None = None,
) -> dict[str, Any]:
    prices = [p["price"] for p in plans]
    update: dict[str, Any] = {
        "rentMin": min(prices),
        "rentMax": max(prices),
        "floorPlans": sorted(plans, key=lambda p: (p["price"], p["unit"])),
        "lastChecked": today,
    }
    sqfts = [p["sizeSqft"] for p in plans if p.get("sizeSqft")]
    if sqfts:
        update["sizeMinSqft"] = min(sqfts)
        update["sizeMaxSqft"] = max(sqfts)
        update["sizeMinM2"] = int(round(min(sqfts) * SQFT_TO_M2))
        update["sizeMaxM2"] = int(round(max(sqfts) * SQFT_TO_M2))
    if concession:
        update["concession"] = concession
        update["hasConcession"] = True
    return update


def parse_sightmap_json(payload: Any, min_rent: int, max_rent: int, today: str) -> dict[str, Any] | None:
    """Parse standard SightMap API JSON (`data.units` + optional `data.floor_plans`)."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None
    units = data.get("units")
    if not isinstance(units, list):
        return None

    fp_map: dict[str, dict[str, Any]] = {}
    raw_fps = data.get("floor_plans")
    if isinstance(raw_fps, list):
        for fp in raw_fps:
            if isinstance(fp, dict) and fp.get("id") is not None:
                fp_map[str(fp["id"])] = fp
    elif isinstance(raw_fps, dict):
        fp_map = {str(k): v for k, v in raw_fps.items() if isinstance(v, dict)}

    plans: list[dict[str, Any]] = []
    for u in units:
        if not isinstance(u, dict):
            continue
        fp = fp_map.get(str(u.get("floor_plan_id", "")), {})
        beds = parse_number(u.get("bedroom_count") if u.get("bedroom_count") is not None else fp.get("bedroom_count"))
        if beds != 2:
            continue
        price = parse_number(u.get("price") or u.get("min_price") or fp.get("min_price"))
        if price is None or not (min_rent <= price <= max_rent):
            continue
        sqft = parse_number(u.get("area") or u.get("sqft") or fp.get("area"))
        unit_label = str(u.get("unit_number") or u.get("name") or fp.get("name") or "2BR Unit")
        fp_name = str(fp.get("name") or "").strip()
        label = f"2BR {unit_label} ({fp_name})" if fp_name and fp_name not in unit_label else f"2BR {unit_label}"
        move_in = str(u.get("available_on") or "")
        plans.append(normalize_plan(label, price, sqft, move_in, "Synced from SightMap feed."))

    if not plans:
        return None
    return build_update_from_plans(plans, today)


def _iter_dicts(node: Any):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _iter_dicts(v)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_dicts(item)


def parse_generic_json_feed(payload: Any, min_rent: int, max_rent: int, today: str) -> dict[str, Any] | None:
    """Parse generic JSON apartment feeds containing 2-bedroom unit/floor-plan objects."""
    plans: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()

    for obj in _iter_dicts(payload):
        beds = parse_number(
            obj.get("bedrooms")
            if obj.get("bedrooms") is not None
            else (
                obj.get("bedroom_count")
                if obj.get("bedroom_count") is not None
                else obj.get("numberOfBedrooms")
            )
        )
        name = str(obj.get("unit") or obj.get("floorPlanName") or obj.get("name") or obj.get("title") or "").strip()
        if beds is None:
            if name and TWO_BR_NAME_RE.search(name):
                beds = 2
        if beds != 2:
            continue

        price = parse_number(
            obj.get("price")
            or obj.get("rent")
            or obj.get("minRent")
            or obj.get("minimumRent")
            or obj.get("lowPrice")
        )
        if price is None or not (min_rent <= price <= max_rent):
            continue

        sqft = parse_number(obj.get("sqft") or obj.get("sizeSqft") or obj.get("area") or obj.get("squareFeet"))
        move_in = str(obj.get("moveIn") or obj.get("available_on") or obj.get("availableDate") or "")
        label = name or "2BR Unit"
        key = (label.lower(), int(round(price)))
        if key in seen:
            continue
        seen.add(key)
        plans.append(normalize_plan(label, price, sqft, move_in, "Synced from JSON feed."))

    if not plans:
        return None
    return build_update_from_plans(plans, today)


def parse_jsonld_offers(html_text: str, min_rent: int, max_rent: int, today: str) -> dict[str, Any] | None:
    """Extract 2BR pricing from `<script type="application/ld+json">` blocks if present."""
    plans: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()

    for match in JSON_LD_RE.findall(html_text):
        raw = match.strip()
        if not raw:
            continue
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError:
            continue

        for obj in _iter_dicts(doc):
            obj_type = obj.get("@type")
            types = obj_type if isinstance(obj_type, list) else [obj_type]
            type_names = {str(t).lower() for t in types if t}
            if not type_names & {"apartment", "floorplan", "offer", "aggregateoffer", "product"}:
                continue

            name = str(obj.get("name") or obj.get("description") or "").strip()
            beds = parse_number(obj.get("numberOfBedrooms") or obj.get("numberOfRooms"))
            if beds is None and TWO_BR_NAME_RE.search(name):
                beds = 2
            if beds != 2:
                continue

            price = parse_number(obj.get("price") or obj.get("lowPrice"))
            offers = obj.get("offers")
            if price is None and isinstance(offers, dict):
                price = parse_number(offers.get("price") or offers.get("lowPrice"))
            if price is None or not (min_rent <= price <= max_rent):
                continue

            sqft: float | None = None
            floor_size = obj.get("floorSize")
            if isinstance(floor_size, dict):
                sqft = parse_number(floor_size.get("value"))
            elif floor_size is not None:
                sqft = parse_number(floor_size)

            label = name[:60] if name else "2BR Floor Plan"
            key = (label.lower(), int(round(price)))
            if key in seen:
                continue
            seen.add(key)
            plans.append(normalize_plan(label, price, sqft, "", "Extracted from structured JSON-LD."))

    if not plans:
        return None
    concession = extract_concession(html_text)
    return build_update_from_plans(plans, today, concession=concession)


def extract_concession(html_text: str) -> str | None:
    text = strip_html(html_text)
    m = CONCESSION_RE.search(text)
    if not m:
        return None
    return re.sub(r"\s+", " ", m.group(1)).strip()


def load_sources_config(path: Path | None) -> dict[str, dict[str, Any]]:
    if path is None or not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"sources config must be a JSON object: {path}")
    return {k: v for k, v in raw.items() if isinstance(v, dict)}


def fetch_building_update(
    building: dict[str, Any],
    source_cfg: dict[str, Any],
    min_rent: int,
    max_rent: int,
    timeout: int,
    today: str,
    now_iso: str,
) -> dict[str, Any] | None:
    """Fetch and parse live 2BR updates for a single building."""
    if source_cfg.get("enabled") is False or source_cfg.get("adapter") == "skip":
        return None

    adapter = str(source_cfg.get("adapter") or "auto").lower()
    url = str(source_cfg.get("url") or building.get("officialUrl") or "").strip()
    if not url or not url.startswith(("http://", "https://")):
        return None

    accept = "application/json" if adapter in ("sightmap", "json") else "text/html,application/json;q=0.9,*/*;q=0.8"
    try:
        status, ctype, body = http_get(url, timeout=timeout, accept=accept)
    except urllib.error.HTTPError as exc:
        print(f"[{now_iso}] SKIP: {building['id']} returned HTTP {exc.code} ({url})", file=sys.stderr)
        return None
    except urllib.error.URLError as exc:
        print(f"[{now_iso}] WARN: {building['id']} network error for {url}: {exc.reason}", file=sys.stderr)
        return None

    if is_bot_challenge(status, body):
        print(
            f"[{now_iso}] SKIP: {building['id']} appears access-restricted or bot-protected (status={status}, {url})",
            file=sys.stderr,
        )
        return None

    if adapter == "sightmap":
        payload = json.loads(body)
        return parse_sightmap_json(payload, min_rent, max_rent, today)

    if adapter == "json" or "application/json" in ctype:
        payload = json.loads(body)
        return parse_generic_json_feed(payload, min_rent, max_rent, today)

    # Default HTML mode: only trust structured JSON-LD offers to avoid false positives.
    update = parse_jsonld_offers(body, min_rent, max_rent, today)
    if update:
        return update

    info = detect_platform_and_embeds(body)
    hint_text = ", ".join(info["hints"]) if info["hints"] else "no structured feed detected"
    embed_hint = ""
    if info["embeds"]:
        first_key, first_vals = next(iter(info["embeds"].items()))
        embed_hint = f"; embed={first_key}:{first_vals[0]}"
    print(f"[{now_iso}] INFO: {building['id']} has no JSON-LD 2BR offers ({hint_text}{embed_hint})")
    return None


def discover_buildings(
    buildings: list[dict[str, Any]],
    sources: dict[str, dict[str, Any]],
    timeout: int,
    min_rent: int,
    max_rent: int,
    today: str,
    now_iso: str,
) -> int:
    print(f"[{now_iso}] Discovering endpoints for {len(buildings)} building(s)...")
    for b in buildings:
        b_id = b["id"]
        cfg = sources.get(b_id, {})
        url = str(cfg.get("url") or b.get("officialUrl") or "").strip()
        if not url:
            print(f"  - {b_id}: no URL")
            continue
        try:
            status, ctype, body = http_get(url, timeout=timeout)
        except urllib.error.HTTPError as exc:
            print(f"  - {b_id}: HTTP {exc.code} | {url}")
            continue
        except Exception as exc:
            print(f"  - {b_id}: ERROR {exc} | {url}")
            continue

        if is_bot_challenge(status, body):
            print(f"  - {b_id}: BLOCKED/CHALLENGE (HTTP {status}) | {url}")
            continue

        info = detect_platform_and_embeds(body)
        parsed = None
        if "application/json" in ctype:
            try:
                parsed = parse_generic_json_feed(json.loads(body), min_rent, max_rent, today)
            except json.JSONDecodeError:
                pass
        else:
            parsed = parse_jsonld_offers(body, min_rent, max_rent, today)

        offers_note = f"{len(parsed['floorPlans'])} 2BR offer(s) parsed" if parsed else "0 structured 2BR offers"
        concession = extract_concession(body) if "html" in ctype else None
        conc_note = f" | concession='{concession}'" if concession else ""
        print(f"  - {b_id}: HTTP {status} | {offers_note} | hints={info['hints']}{conc_note}")
        for platform, urls in info["embeds"].items():
            for embed_url in urls:
                print(f"      [{platform}] {embed_url}")
    return 0


def validate_payload(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        buildings = payload.get("buildings")
    elif isinstance(payload, list):
        buildings = payload
    else:
        raise ValueError("data.json must be a JSON object or array")

    if not isinstance(buildings, list) or len(buildings) == 0:
        raise ValueError("buildings must be a non-empty list")

    for i, item in enumerate(buildings):
        if not isinstance(item, dict) or not item.get("id") or not item.get("name"):
            raise ValueError(f"buildings[{i}] must be an object with non-empty 'id' and 'name'")
        if not isinstance(item.get("rentMin"), (int, float)) or not isinstance(item.get("rentMax"), (int, float)):
            raise ValueError(f"buildings[{i}] ({item['id']}) must have numeric rentMin and rentMax")

    return buildings


def merge_building_update(building: dict[str, Any], update: dict[str, Any]) -> bool:
    """Merge allowed fields into `building`. Return True if any field changed."""
    changed = False
    for key, value in update.items():
        if key not in ALLOWED_REFRESH_FIELDS:
            continue
        if building.get(key) != value:
            building[key] = value
            changed = True
    return changed


def write_json_atomic(path: Path, payload: Any) -> None:
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    json.loads(serialized)

    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".data.", suffix=".json.tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(serialized)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh data.json atomically for the JC apartment dashboard.")
    parser.add_argument("--data-path", type=Path, default=DEFAULT_DATA_PATH, help="Path to data.json")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Optional per-building sources JSON")
    parser.add_argument("--building", action="append", help="Limit run to specific building id(s)")
    parser.add_argument("--timeout", type=int, default=20, help="HTTP request timeout in seconds")
    parser.add_argument("--min-rent", type=int, default=2500, help="Sanity floor for parsed 2BR rent")
    parser.add_argument("--max-rent", type=int, default=12000, help="Sanity ceiling for parsed 2BR rent")
    parser.add_argument("--discover", action="store_true", help="Probe building URLs and report detected feeds")
    parser.add_argument("--dry-run", action="store_true", help="Validate and report changes without writing")
    parser.add_argument("--force-touch", action="store_true", help="Update lastUpdated even if no building fields changed")
    args = parser.parse_args()

    now = datetime.now(timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    today = now.strftime("%Y-%m-%d")
    data_path: Path = args.data_path

    if not data_path.is_file():
        print(f"[{now_iso}] ERROR: data file not found: {data_path}", file=sys.stderr)
        return 1

    try:
        payload = json.loads(data_path.read_text(encoding="utf-8"))
        buildings = validate_payload(payload)
        sources = load_sources_config(args.config)
    except Exception as exc:
        print(f"[{now_iso}] ERROR: invalid input: {exc}", file=sys.stderr)
        return 1

    target_buildings = buildings
    if args.building:
        allowed_ids = set(args.building)
        target_buildings = [b for b in buildings if b["id"] in allowed_ids]
        if not target_buildings:
            print(f"[{now_iso}] ERROR: no matching building id(s) found for {sorted(allowed_ids)}", file=sys.stderr)
            return 1

    if args.discover:
        return discover_buildings(target_buildings, sources, args.timeout, args.min_rent, args.max_rent, today, now_iso)

    updated_ids: list[str] = []
    errors = 0

    for building in target_buildings:
        b_id = building["id"]
        try:
            update = fetch_building_update(
                building,
                sources.get(b_id, {}),
                min_rent=args.min_rent,
                max_rent=args.max_rent,
                timeout=args.timeout,
                today=today,
                now_iso=now_iso,
            )
            if update and merge_building_update(building, update):
                updated_ids.append(b_id)
        except Exception as exc:
            errors += 1
            print(f"[{now_iso}] WARN: failed updating {b_id}: {exc}", file=sys.stderr)

    if not updated_ids and not args.force_touch:
        print(f"[{now_iso}] OK: checked {len(target_buildings)} building(s); no changes (errors={errors})")
        return 0 if errors == 0 else 2

    if isinstance(payload, dict):
        payload["lastUpdated"] = now_iso

    try:
        validate_payload(payload)
    except Exception as exc:
        print(f"[{now_iso}] ERROR: refusing to write invalid JSON: {exc}", file=sys.stderr)
        return 1

    if args.dry_run:
        print(f"[{now_iso}] DRY-RUN: would update {len(updated_ids)} building(s) {updated_ids} in {data_path}")
        return 0

    write_json_atomic(data_path, payload)
    print(f"[{now_iso}] OK: wrote {data_path} (updated={len(updated_ids)}, errors={errors})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
