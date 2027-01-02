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
import hashlib
import html as html_lib
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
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
TWO_BR_NAME_RE = re.compile(r"\b(2\s*br|2\s*bd|2\s*bed(?:room)?s?|two[\s-]*bed(?:room)?s?)\b", re.I)
CONCESSION_RE = re.compile(
    r"\b((?:\d+(?:\.\d+)?)\s*(?:months?|mos?\.?)\s*free(?:\s+on\s+[^.,;\n<]{1,40})?|"
    r"\$[\d,]{3,5}\s*(?:move[- ]?in|leasing|look[- ]?(?:and|&)[- ]?lease)\s*credit)\b",
    re.I,
)
FEE_CALC_TAG_RE = re.compile(
    r"<a\b[^>]*\bdata-fp-name=[\"'][^\"']+[\"'][^>]*>",
    re.I,
)
DATA_ATTR_RE = re.compile(r"\b(data-[a-z-]+)=[\"']([^\"']*)[\"']", re.I)
FLOORPLANS_LIST_RE = re.compile(r"\bfloorplansList\s*=\s*(\[.*?\]);", re.I | re.S)
RENTCAFE_MODAL_START_RE = re.compile(r'id=["\']modal-body-[^"\']+["\'][^>]*>', re.I)
DATE_MMDDYYYY_RE = re.compile(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})")
DATE_ISO_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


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


def normalize_move_in(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.lower().endswith("now"):
        return "Now"
    iso = DATE_ISO_RE.search(text)
    if iso:
        return iso.group(1)
    mdy = DATE_MMDDYYYY_RE.search(text)
    if mdy:
        mm, dd, yyyy = mdy.groups()
        return f"{yyyy}-{int(mm):02d}-{int(dd):02d}"
    return text[:10]


IMG_SRC_RE = re.compile(
    r'<img\b[^>]*\bsrc=["\']([^"\']+)["\'][^>]*>',
    re.I,
)
SRCSET_URL_RE = re.compile(r'\bsrcset=["\']([^"\'\s,]+)', re.I)


def clean_plan_image_url(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("url") or value.get("contentUrl") or ""
    elif isinstance(value, list):
        value = value[0] if value else ""
    url = html_lib.unescape(str(value or "")).strip()
    if not url:
        return ""
    if url.startswith(("https://", "http://", "./", "/")):
        if "data:image" in url.lower() or url.lower().endswith("placeholder.png"):
            return ""
        return url
    return ""


def normalize_plan(
    unit: str,
    price: float,
    sqft: float | None = None,
    move_in: str = "",
    note: str = "",
    plan_image_url: str = "",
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
    norm_move_in = normalize_move_in(move_in)
    if norm_move_in:
        plan["moveIn"] = norm_move_in
    if note:
        plan["note"] = note.strip()
    clean_img = clean_plan_image_url(plan_image_url)
    if clean_img:
        plan["planImageUrl"] = clean_img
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
        img_url = clean_plan_image_url(fp.get("image_url") or u.get("image_url"))
        plans.append(normalize_plan(label, price, sqft, move_in, "Synced from SightMap feed.", img_url))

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
            raw_beds = obj.get("numberOfBedrooms")
            if raw_beds is None:
                raw_beds = obj.get("numberOfRooms")
            # Skip QuantitativeValue bedroom ranges (e.g., 0..3 building summaries).
            if isinstance(raw_beds, dict):
                continue
            beds = parse_number(raw_beds)
            if beds is None and TWO_BR_NAME_RE.search(name):
                beds = 2
            if beds != 2:
                continue

            price = parse_number(obj.get("price") or obj.get("lowPrice"))
            offers = obj.get("offers")
            if price is None and isinstance(offers, dict):
                price = parse_number(offers.get("price") or offers.get("lowPrice"))
            if price is None and isinstance(obj.get("jonah:price"), dict):
                price = parse_number(obj["jonah:price"].get("price"))
            if price is None or not (min_rent <= price <= max_rent):
                continue

            sqft: float | None = None
            floor_size = obj.get("floorSize")
            if isinstance(floor_size, dict):
                sqft = parse_number(floor_size.get("value") or floor_size.get("minValue"))
            elif floor_size is not None:
                sqft = parse_number(floor_size)

            label = name[:60] if name else "2BR Floor Plan"
            key = (label.lower(), int(round(price)))
            if key in seen:
                continue
            seen.add(key)
            img_url = clean_plan_image_url(obj.get("layoutImage") or obj.get("image"))
            plans.append(normalize_plan(label, price, sqft, "", "Extracted from structured JSON-LD.", img_url))

    if not plans:
        return None
    concession = extract_concession(html_text)
    return build_update_from_plans(plans, today, concession=concession)


def parse_fee_calculator_units(html_text: str, min_rent: int, max_rent: int, today: str) -> dict[str, Any] | None:
    """Parse unit anchors carrying data-fp-name/data-unit/data-price/data-area attributes."""
    plans: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()

    for match in FEE_CALC_TAG_RE.finditer(html_text):
        attrs = {k.lower(): html_lib.unescape(v).strip() for k, v in DATA_ATTR_RE.findall(match.group(0))}
        fp_name = attrs.get("data-fp-name") or ""
        unit = attrs.get("data-unit") or ""
        price = parse_number(attrs.get("data-price") or attrs.get("data-monthly-price"))
        if price is None or not (min_rent <= price <= max_rent):
            continue

        # Check nearby preceding itemprop="numberOfBedrooms" first (e.g., The Morgan).
        pre = html_text[max(0, match.start() - 1400):match.start()]
        bed_matches = re.findall(r'itemprop=["\']numberOfBedrooms["\'][^>]*>([^<]+)<', pre, re.I)
        is_2br = False
        if bed_matches:
            bed_text = html_lib.unescape(bed_matches[-1]).strip()
            if TWO_BR_NAME_RE.search(bed_text):
                is_2br = True
        elif TWO_BR_NAME_RE.search(fp_name):
            is_2br = True
        if not is_2br:
            continue

        sqft = parse_number(attrs.get("data-area"))
        move_in = attrs.get("data-available") or ""
        label = f"2BR Unit {unit} ({fp_name})" if unit and fp_name else f"2BR {unit or fp_name}"
        monthly = attrs.get("data-monthly-price")
        note = "Synced from property floor plans."
        if monthly and parse_number(monthly) and int(round(parse_number(monthly) or 0)) != int(round(price)):
            note = f"Base rent; est. total monthly leasing price {monthly}."
        img_url = ""
        img_candidates = [u for u in IMG_SRC_RE.findall(pre) if clean_plan_image_url(u)]
        if img_candidates:
            fp_imgs = [u for u in img_candidates if "floorplan" in u.lower() or "floor_plan" in u.lower()]
            img_url = fp_imgs[-1] if fp_imgs else img_candidates[-1]
        key = (label.lower(), int(round(price)))
        if key in seen:
            continue
        seen.add(key)
        plans.append(normalize_plan(label, price, sqft, move_in, note, img_url))

    if not plans:
        return None
    concession = extract_concession(html_text)
    return build_update_from_plans(plans, today, concession=concession)


def parse_rentcafe_floorplans_list(html_text: str, min_rent: int, max_rent: int, today: str) -> dict[str, Any] | None:
    """Parse RentCafe inline `floorplansList = [...]` JSON arrays."""
    m = FLOORPLANS_LIST_RE.search(html_text)
    if not m:
        return None
    try:
        items = json.loads(m.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(items, list):
        return None

    plans: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for item in items:
        if not isinstance(item, dict) or item.get("isCommercial"):
            continue
        beds = parse_number(item.get("Beds"))
        if beds != 2:
            continue
        price = parse_number(item.get("MinRent"))
        if price is None or not (min_rent <= price <= max_rent):
            continue
        max_price = parse_number(item.get("MaxRent"))
        sqft = parse_number(item.get("MinSqFt"))
        baths = parse_number(item.get("Baths"))
        bath_str = f"{int(baths) if baths and baths.is_integer() else baths}BA" if baths else "2BA"
        avail_count = parse_number(item.get("AvailableCount"))
        if avail_count is not None and avail_count <= 0:
            continue
        unit_label = f"2BR/{bath_str}"
        if sqft:
            unit_label += f" ({int(round(sqft))} sqft)"
        if max_price and max_price > price:
            note = f"RentCafe range ${int(round(price)):,}–${int(round(max_price)):,}/mo."
        else:
            note = "Synced from RentCafe floorplansList."
        img_url = clean_plan_image_url(
            item.get("FloorPlanImage")
            or item.get("FloorplanImage")
            or item.get("ImageUrl")
            or item.get("ImageURL")
        )
        key = (unit_label.lower(), int(round(price)))
        if key in seen:
            continue
        seen.add(key)
        plans.append(normalize_plan(unit_label, price, sqft, item.get("AvailableDate") or "", note, img_url))

    if not plans:
        return None
    concession = extract_concession(html_text)
    return build_update_from_plans(plans, today, concession=concession)


def parse_rentcafe_modal_cards(html_text: str, min_rent: int, max_rent: int, today: str) -> dict[str, Any] | None:
    """Parse server-rendered RentCafe modal bodies (`id="modal-body-..."`)."""
    plans: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    starts = list(RENTCAFE_MODAL_START_RE.finditer(html_text))
    for i, m in enumerate(starts):
        end = min(
            len(html_text),
            m.end() + 1400,
            starts[i + 1].start() if i + 1 < len(starts) else len(html_text),
        )
        raw_body = html_text[m.end():end]
        footer_idx = raw_body.lower().find("modal-footer")
        if footer_idx != -1:
            raw_body = raw_body[:footer_idx]
        text = strip_html(raw_body)
        if not TWO_BR_NAME_RE.search(text):
            continue
        price_matches = [parse_number(p) for p in re.findall(r"\$[\d,]+(?:\.\d{2})?", text)]
        prices = [p for p in price_matches if p is not None and min_rent <= p <= max_rent]
        if not prices:
            continue
        sqft_m = re.search(r"([\d,]{3,5})\s*(?:-\s*(?:to\s*)?[\d,]{3,5}\s*)?sq\.?\s*ft\.?", text, re.I)
        sqft = parse_number(sqft_m.group(1)) if sqft_m else None
        bath_m = re.search(r"(\d+(?:\.\d+)?)\s*baths?", text, re.I)
        bath_str = f"{bath_m.group(1).rstrip('0').rstrip('.')}BA" if bath_m else "2BA"
        price = min(prices)
        max_price = max(prices)
        label = f"2BR/{bath_str}"
        if sqft:
            label += f" ({int(round(sqft))} sqft)"
        note = (
            f"RentCafe range ${int(round(price)):,}–${int(round(max_price)):,}/mo."
            if max_price > price
            else "Synced from RentCafe floor plan page."
        )
        card_pre = html_text[max(0, m.start() - 1600):m.start()]
        img_url = ""
        srcset_hits = [u for u in SRCSET_URL_RE.findall(card_pre) if "floorplan" in u.lower()]
        if srcset_hits:
            img_url = srcset_hits[-1]
        else:
            img_hits = [u for u in IMG_SRC_RE.findall(card_pre) if "floorplan" in u.lower()]
            if img_hits:
                img_url = img_hits[-1]
        key = (label.lower(), int(round(price)))
        if key in seen:
            continue
        seen.add(key)
        plans.append(normalize_plan(label, price, sqft, "", note, img_url))

    if not plans:
        return None
    concession = extract_concession(html_text)
    return build_update_from_plans(plans, today, concession=concession)


def parse_html_offers(html_text: str, min_rent: int, max_rent: int, today: str) -> tuple[dict[str, Any] | None, str]:
    """Try structured HTML parsers in order of fidelity."""
    for name, parser_fn in (
        ("json-ld", parse_jsonld_offers),
        ("fee-calculator", parse_fee_calculator_units),
        ("rentcafe-list", parse_rentcafe_floorplans_list),
        ("rentcafe-modals", parse_rentcafe_modal_cards),
    ):
        update = parser_fn(html_text, min_rent, max_rent, today)
        if update:
            return update, name
    return None, ""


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

    # Default HTML mode: try structured parsers only to avoid false positives.
    update, parser_name = parse_html_offers(body, min_rent, max_rent, today)
    if update:
        print(f"[{now_iso}] UPDATE: {building['id']} parsed {len(update['floorPlans'])} 2BR offer(s) via {parser_name}")
        return update

    info = detect_platform_and_embeds(body)
    hint_text = ", ".join(info["hints"]) if info["hints"] else "no structured feed detected"
    embed_hint = ""
    if info["embeds"]:
        first_key, first_vals = next(iter(info["embeds"].items()))
        embed_hint = f"; embed={first_key}:{first_vals[0]}"
    print(f"[{now_iso}] INFO: {building['id']} has no structured 2BR offers ({hint_text}{embed_hint})")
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
        parser_name = ""
        if "application/json" in ctype:
            try:
                parsed = parse_generic_json_feed(json.loads(body), min_rent, max_rent, today)
                parser_name = "json"
            except json.JSONDecodeError:
                pass
        else:
            parsed, parser_name = parse_html_offers(body, min_rent, max_rent, today)

        offers_note = (
            f"{len(parsed['floorPlans'])} 2BR offer(s) parsed via {parser_name}"
            if parsed
            else "0 structured 2BR offers"
        )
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


MAX_FLOORPLAN_BYTES = 15 * 1024 * 1024
FLOORPLAN_CONTENT_TYPES: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/svg+xml": ".svg",
    "application/pdf": ".pdf",
}
FLOORPLAN_ALLOWED_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".pdf")


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return slug[:40] or "building"


def url_extension_hint(url: str) -> str:
    path = urllib.parse.urlparse(url).path.lower()
    for ext in FLOORPLAN_ALLOWED_EXTS:
        if path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ""


def floorplan_rel_path(floorplans_dir: Path, data_dir: Path, filename: str) -> str:
    target = (floorplans_dir / filename).resolve()
    try:
        rel = target.relative_to(data_dir.resolve())
        return f"./{rel.as_posix()}"
    except ValueError:
        return f"./floorplans/{filename}"


def find_cached_floorplan(floorplans_dir: Path, stem: str) -> str | None:
    if not floorplans_dir.is_dir():
        return None
    for ext in (".jpg", ".png", ".webp", ".pdf", ".gif", ".svg"):
        candidate = floorplans_dir / f"{stem}{ext}"
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate.name
    return None


def download_floorplan_asset(
    building_id: str,
    url: str,
    floorplans_dir: Path,
    data_dir: Path,
    timeout: int,
    dry_run: bool,
    now_iso: str,
) -> str | None:
    """Download a remote floor plan image/PDF atomically and return its local relative path."""
    if not url.startswith(("https://", "http://")):
        return None

    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:10]
    stem = f"{slugify(building_id)}-{digest}"
    cached = find_cached_floorplan(floorplans_dir, stem)
    if cached:
        return floorplan_rel_path(floorplans_dir, data_dir, cached)

    ext_hint = url_extension_hint(url)
    if dry_run:
        print(f"[{now_iso}] DRY-RUN: would download floor plan for {building_id}: {url}")
        return None

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "image/avif,image/webp,image/apng,image/*,application/pdf;q=0.9,*/*;q=0.8",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            ext = FLOORPLAN_CONTENT_TYPES.get(ctype) or ext_hint
            if not ext or (ctype and ctype not in FLOORPLAN_CONTENT_TYPES and not ctype.startswith("application/octet-stream")):
                print(
                    f"[{now_iso}] WARN: skipping floor plan for {building_id} (unsupported Content-Type={ctype!r}): {url}",
                    file=sys.stderr,
                )
                return None
            raw = resp.read(MAX_FLOORPLAN_BYTES + 1)
    except urllib.error.HTTPError as exc:
        print(f"[{now_iso}] WARN: floor plan download skipped for {building_id} (HTTP {exc.code}): {url}", file=sys.stderr)
        return None
    except urllib.error.URLError as exc:
        print(f"[{now_iso}] WARN: floor plan download error for {building_id}: {exc.reason} ({url})", file=sys.stderr)
        return None

    if not raw:
        print(f"[{now_iso}] WARN: empty floor plan response for {building_id}: {url}", file=sys.stderr)
        return None
    if len(raw) > MAX_FLOORPLAN_BYTES:
        print(f"[{now_iso}] WARN: floor plan too large (>{MAX_FLOORPLAN_BYTES} bytes) for {building_id}: {url}", file=sys.stderr)
        return None

    floorplans_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(floorplans_dir, 0o755)
    filename = f"{stem}{ext}"
    dest = floorplans_dir / filename
    fd, tmp_name = tempfile.mkstemp(dir=floorplans_dir, prefix=".fp.", suffix=ext + ".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise

    rel = floorplan_rel_path(floorplans_dir, data_dir, filename)
    print(f"[{now_iso}] SAVED: floor plan for {building_id} -> {rel} ({len(raw)} bytes)")
    return rel


def localize_floorplan_images(
    building_id: str,
    plans: list[dict[str, Any]],
    floorplans_dir: Path,
    data_dir: Path,
    timeout: int,
    dry_run: bool,
    now_iso: str,
) -> bool:
    """Download any remote http(s) planImageUrl entries and rewrite them to local relative paths."""
    changed = False
    for fp in plans:
        if not isinstance(fp, dict):
            continue
        url = str(fp.get("planImageUrl") or "").strip()
        if not url.startswith(("https://", "http://")):
            continue
        local_rel = download_floorplan_asset(
            building_id=building_id,
            url=url,
            floorplans_dir=floorplans_dir,
            data_dir=data_dir,
            timeout=timeout,
            dry_run=dry_run,
            now_iso=now_iso,
        )
        if local_rel and fp.get("planImageUrl") != local_rel:
            fp["planImageUrl"] = local_rel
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
    parser.add_argument(
        "--floorplans-dir",
        type=Path,
        default=None,
        help="Directory to save downloaded floor plan images/PDFs (default: <data-path dir>/floorplans)",
    )
    parser.add_argument(
        "--no-download-floorplans",
        action="store_true",
        help="Keep remote floor plan image URLs instead of downloading them locally",
    )
    args = parser.parse_args()

    now = datetime.now(timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    today = now.strftime("%Y-%m-%d")
    data_path: Path = args.data_path
    floorplans_dir: Path = args.floorplans_dir or (data_path.resolve().parent / "floorplans")
    download_floorplans = not args.no_download_floorplans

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
            if update:
                if download_floorplans and isinstance(update.get("floorPlans"), list):
                    localize_floorplan_images(
                        b_id,
                        update["floorPlans"],
                        floorplans_dir=floorplans_dir,
                        data_dir=data_path.resolve().parent,
                        timeout=args.timeout,
                        dry_run=args.dry_run,
                        now_iso=now_iso,
                    )
                if merge_building_update(building, update):
                    updated_ids.append(b_id)
            elif download_floorplans and isinstance(building.get("floorPlans"), list):
                if localize_floorplan_images(
                    b_id,
                    building["floorPlans"],
                    floorplans_dir=floorplans_dir,
                    data_dir=data_path.resolve().parent,
                    timeout=args.timeout,
                    dry_run=args.dry_run,
                    now_iso=now_iso,
                ):
                    if b_id not in updated_ids:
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
