"""Turn a Dehradun venue CSV into site/venues.js."""

import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMBINED = ROOT / "output_dehradun" / "dehradun_combined.csv"
ENRICHED = ROOT / "output_dehradun" / "dehradun_combined_enriched.csv"
OUT_PATH = Path(__file__).resolve().parent / "venues.js"


def pick_csv() -> Path:
    """Use enriched only when it covers at least as many rows as combined."""
    if not COMBINED.exists() and ENRICHED.exists():
        return ENRICHED
    if not COMBINED.exists():
        raise SystemExit(f"Missing {COMBINED}")
    if not ENRICHED.exists():
        return COMBINED
    with COMBINED.open(newline="", encoding="utf-8") as handle:
        combined_n = sum(1 for _ in csv.DictReader(handle))
    with ENRICHED.open(newline="", encoding="utf-8") as handle:
        enriched_n = sum(1 for _ in csv.DictReader(handle))
    if enriched_n >= combined_n:
        return ENRICHED
    print(
        f"Note: enriched has {enriched_n} rows < combined {combined_n}; "
        f"using combined until you finish enriching."
    )
    return COMBINED


CSV_PATH = pick_csv()


def number(value, cast):
    value = (value or "").strip()
    if not value:
        return None
    try:
        return cast(value)
    except ValueError:
        return None


def split_list(value):
    value = (value or "").strip()
    if not value:
        return []
    return [part.strip() for part in value.split("|") if part.strip()]


def main():
    with CSV_PATH.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    venues = []
    for index, row in enumerate(rows):
        venues.append(
            {
                "id": index,
                "name": (row.get("name") or "").strip(),
                "category": (row.get("category") or "").strip(),
                "address": (row.get("address") or "").strip(),
                "phone": (row.get("phone") or "").strip(),
                "website": (row.get("website") or "").strip(),
                "rating": number(row.get("rating"), float),
                "reviews": number(row.get("reviews_count"), int) or 0,
                "maps": (row.get("maps_url") or "").strip(),
                "lat": number(row.get("latitude"), float),
                "lng": number(row.get("longitude"), float),
                "area": (row.get("search_area") or "").strip(),
                "description": (row.get("description") or "").strip(),
                "plusCode": (row.get("plus_code") or "").strip(),
                "hours": (row.get("opening_hours") or "").strip(),
                "priceLevel": (row.get("price_level") or "").strip(),
                "estimatedCharges": (row.get("estimated_charges") or "").strip(),
                "attributes": split_list(row.get("attributes")),
                "venueSetting": (row.get("venue_setting") or "unknown").strip(),
                "hostsWeddings": (row.get("hosts_weddings") or "unknown").strip(),
                "weddingSignals": (row.get("wedding_signals") or "").strip(),
                "photos": split_list(row.get("photo_urls")),
                "reviewPhotos": split_list(row.get("review_photo_urls")),
                "bookingUrl": (row.get("menu_or_booking_url") or "").strip(),
            }
        )

    payload = json.dumps(venues, ensure_ascii=False, indent=2)
    OUT_PATH.write_text(f"window.VENUES = {payload};\n", encoding="utf-8")
    print(f"Wrote {len(venues)} venues from {CSV_PATH.name} → {OUT_PATH}")


if __name__ == "__main__":
    main()
