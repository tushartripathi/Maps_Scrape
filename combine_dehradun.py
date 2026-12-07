"""Combine Dehradun venue CSVs and drop duplicate Google places.

Always keeps the current combined file, then merges any new scrape outputs
(event venues, wedding halls, banquet, marriage garden, etc.).
"""

from __future__ import annotations

import csv
import json
import math
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "output_dehradun"
OUT = OUT_DIR / "dehradun_combined.csv"

FIELDS = [
    "name",
    "category",
    "address",
    "phone",
    "website",
    "rating",
    "reviews_count",
    "maps_url",
    "latitude",
    "longitude",
    "search_area",
]

GENERIC_AREAS = {"dehradun, uttarakhand", "dehradun"}

# Prefer current combined first so prior curation is preserved, then new scrapes.
SOURCE_GLOBS = [
    "dehradun_combined.csv",
    "*event*venue*_multi.csv",
    "*event_venues*_multi.csv",
    "wedding*_multi.csv",
    "banquet*_multi.csv",
    "marriage*_multi.csv",
    "*_multi.csv",
]

# Also pull older single-query folders if still present
EXTRA_SOURCES = [
    ROOT / "output_dehradun_1" / "wedding_halls_Dehradun_Uttarakhand.csv",
    ROOT / "output_dehradun_2" / "banquet_hall_Dehradun_Uttarakhand.csv",
]


def discover_sources() -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for pattern in SOURCE_GLOBS:
        for path in sorted(OUT_DIR.glob(pattern)):
            if path.resolve() in seen:
                continue
            # Don't treat the enriched file as a source of basic rows
            if "enriched" in path.name:
                continue
            seen.add(path.resolve())
            found.append(path)
    for path in EXTRA_SOURCES:
        if path.exists() and path.resolve() not in seen:
            seen.add(path.resolve())
            found.append(path)
    return found


def place_key(row: dict) -> str:
    url = row.get("maps_url") or ""
    match = re.search(r"!1s(0x[0-9a-f]+:0x[0-9a-f]+)", url, re.I)
    if match:
        return match.group(1).lower()
    match = re.search(r"(ChIJ[\w-]+)", url)
    if match:
        return match.group(1)
    name = (row.get("name") or "").strip().lower()
    address = (row.get("address") or "").strip().lower()
    return f"{name}|{address}"


def area_rank(area: str) -> int:
    value = (area or "").strip().lower()
    if not value:
        return 0
    if value in GENERIC_AREAS:
        return 1
    return 2


def reviews(row: dict) -> int:
    try:
        return int(float(row.get("reviews_count") or 0))
    except ValueError:
        return 0


def richness(row: dict) -> int:
    return sum(
        1
        for field in ("category", "phone", "website", "address")
        if (row.get(field) or "").strip()
    )


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    radius = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lng = math.radians(lng2 - lng1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lng / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def load_centroids() -> list[tuple[str, float, float]]:
    path = OUT_DIR / "geocode.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    points: list[tuple[str, float, float]] = []
    if not isinstance(data, dict):
        return points
    for name, point in data.items():
        label = str(name).strip()
        if not label or label.lower() in GENERIC_AREAS:
            continue
        if not isinstance(point, dict):
            continue
        try:
            points.append((label, float(point["lat"]), float(point["lng"])))
        except (KeyError, TypeError, ValueError):
            continue
    return points


def as_float(value: str | None) -> float | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def nearest_area(lat: float, lng: float, points: list[tuple[str, float, float]]) -> str | None:
    best_name = None
    best_distance = None
    for name, area_lat, area_lng in points:
        distance = haversine_km(lat, lng, area_lat, area_lng)
        if best_distance is None or distance < best_distance:
            best_distance = distance
            best_name = name
    return best_name


def assign_nearest_areas(rows: list[dict]) -> int:
    """Label each place by the closest geocoded neighbourhood, not the query string."""
    points = load_centroids()
    if not points:
        print(f"No centroids in {OUT_DIR / 'geocode.json'} — search_area left as scraped.")
        return 0
    assigned = 0
    for row in rows:
        lat = as_float(row.get("latitude"))
        lng = as_float(row.get("longitude"))
        if lat is None or lng is None:
            continue
        nearest = nearest_area(lat, lng, points)
        if not nearest:
            continue
        row["search_area"] = nearest
        assigned += 1
    return assigned


def choose(group: list[dict]) -> dict:
    chosen = max(
        group,
        key=lambda row: (area_rank(row.get("search_area")), richness(row), reviews(row)),
    )
    merged = {field: (chosen.get(field) or "").strip() for field in FIELDS}
    best_area = max(
        group,
        key=lambda row: (
            area_rank(row.get("search_area")),
            len((row.get("search_area") or "").strip()),
        ),
    )
    merged["search_area"] = (best_area.get("search_area") or "").strip()
    fullest = max(group, key=reviews)
    merged["reviews_count"] = (fullest.get("reviews_count") or "").strip()
    # Prefer a non-empty category if the winner lacked one
    if not merged["category"]:
        for row in sorted(group, key=richness, reverse=True):
            if (row.get("category") or "").strip():
                merged["category"] = row["category"].strip()
                break
    if as_float(merged.get("latitude")) is None or as_float(merged.get("longitude")) is None:
        for row in group:
            if as_float(row.get("latitude")) is None or as_float(row.get("longitude")) is None:
                continue
            merged["latitude"] = (row.get("latitude") or "").strip()
            merged["longitude"] = (row.get("longitude") or "").strip()
            break
    return merged


def main() -> None:
    sources = discover_sources()
    if not sources:
        raise SystemExit(f"No source CSVs found under {OUT_DIR}")

    groups: dict[str, list[dict]] = {}
    order: list[str] = []
    incoming = 0
    for path in sources:
        with path.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                if not (row.get("name") or row.get("maps_url")):
                    continue
                incoming += 1
                key = place_key(row)
                if key not in groups:
                    groups[key] = []
                    order.append(key)
                groups[key].append(row)

    combined = [choose(groups[key]) for key in order]
    located = assign_nearest_areas(combined)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    # Write to temp then replace so a crash doesn't wipe the combined file
    tmp = OUT.with_suffix(".csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(combined)
    tmp.replace(OUT)

    removed = incoming - len(combined)
    print("Sources:")
    for path in sources:
        print(f"  - {path.relative_to(ROOT)}")
    print(f"Read {incoming} rows")
    print(f"Removed {removed} duplicates")
    print(f"Wrote {len(combined)} unique places → {OUT}")
    print(f"Assigned {located} places to the nearest neighbourhood")


if __name__ == "__main__":
    main()
