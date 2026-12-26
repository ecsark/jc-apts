#!/usr/bin/env python3
"""Safely refresh data.json for the Jersey City Apartment & Daycare Tracker.

Uses only the Python standard library and writes atomically with mode 0644 so
nginx always reads a complete, world-readable JSON file.

Replace `fetch_building_update()` with your data-source logic (API/feed/parser).
Until that returns updates, running this script is a safe no-op that only
validates the existing data.json (use --force-touch to test cron end-to-end).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DATA_PATH = Path(__file__).resolve().parent.parent / "data.json"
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


def fetch_building_update(building: dict[str, Any]) -> dict[str, Any] | None:
    """Return updated fields for a building, or None if unchanged/unavailable.

    Implement your lookup here (respecting each site's API/terms of service).
    Only keys in ALLOWED_REFRESH_FIELDS are merged, so user-managed fields like
    `status`, `notes`, and `daycares` are preserved.

    Example return value:
        {
            "rentMin": 4700,
            "rentMax": 5300,
            "concession": "1 mo free on 13-mo lease",
            "hasConcession": True,
            "lastChecked": "2026-12-26",
            "floorPlans": [...],
        }
    """
    _ = building
    return None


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
    # Verify round-trip before swapping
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
    parser.add_argument("--dry-run", action="store_true", help="Validate and report changes without writing")
    parser.add_argument("--force-touch", action="store_true", help="Update lastUpdated even if no building fields changed")
    args = parser.parse_args()

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data_path: Path = args.data_path

    if not data_path.is_file():
        print(f"[{now_iso}] ERROR: data file not found: {data_path}", file=sys.stderr)
        return 1

    try:
        payload = json.loads(data_path.read_text(encoding="utf-8"))
        buildings = validate_payload(payload)
    except Exception as exc:
        print(f"[{now_iso}] ERROR: invalid existing JSON: {exc}", file=sys.stderr)
        return 1

    updated_ids: list[str] = []
    errors = 0

    for building in buildings:
        b_id = building["id"]
        try:
            update = fetch_building_update(building)
            if update and merge_building_update(building, update):
                updated_ids.append(b_id)
        except Exception as exc:
            errors += 1
            print(f"[{now_iso}] WARN: failed updating {b_id}: {exc}", file=sys.stderr)

    if not updated_ids and not args.force_touch:
        print(f"[{now_iso}] OK: validated {len(buildings)} buildings; no changes (errors={errors})")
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
