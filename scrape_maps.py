#!/usr/bin/env python3
"""
Local Google Maps scraper (no Apify).

Professional anti-block basics:
  - residential/HTTP proxy support
  - sticky browser context (one IP per session)
  - optional context rotation (new IP between batches)
  - human-like jittered delays
  - captcha / soft-block detection + exponential backoff
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import re
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import quote_plus, urlparse

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Page,
    TimeoutError as PlaywrightTimeout,
    sync_playwright,
)

EXPORT_FIELDS = [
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
    # Wedding / venue enrichment
    "description",
    "plus_code",
    "opening_hours",
    "price_level",
    "estimated_charges",
    "attributes",
    "venue_setting",  # indoor | outdoor | both | unknown
    "hosts_weddings",  # yes | likely | unknown
    "wedding_signals",
    "photo_urls",
    "review_photo_urls",
    "menu_or_booking_url",
]

BLOCK_HINTS = (
    "unusual traffic",
    "detected unusual traffic",
    "sorry, we have detected",
    "our systems have detected",
    "/sorry/",
    "recaptcha",
    "captcha",
    "please show you're not a robot",
)

# One Maps camera returns at most ~120 places. At zoom 16 a 1440px window
# covers about 3.4km; 100+ results means the cell is still too wide.
DEFAULT_QUERIES = "banquet hall,marriage garden,wedding venue,party lawn"
CELL_CAP = 120
SATURATION = 100
EMPTY_SCROLL_LIMIT = 8
CAMERA_JUMP_KM = 1.0
VIEWPORT_PX = 1440


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Scrape restaurants/hotels from Google Maps locally with Playwright."
    )
    p.add_argument("-q", "--query", default="restaurants", help='What to search (default: "restaurants")')
    p.add_argument(
        "-l",
        "--location",
        default=None,
        help='Single area, e.g. "Bandra West, Mumbai". Or use --areas-file for 500–1000 scale.',
    )
    p.add_argument(
        "--areas-file",
        default=None,
        help="Text file with one neighborhood/area per line (see areas/mumbai.txt)",
    )
    p.add_argument(
        "-m",
        "--max",
        type=int,
        default=20,
        help="Max places for a single -l run (default: 20)",
    )
    p.add_argument(
        "--per-area",
        type=int,
        default=50,
        help="Raises the per-camera cap when set above 120. Does not limit how many cameras are searched.",
    )
    p.add_argument(
        "--zoom",
        type=int,
        default=16,
        help="Starting map zoom for each neighbourhood camera (default: 16)",
    )
    p.add_argument(
        "--max-zoom",
        type=int,
        default=17,
        help="Deepest zoom when a camera is saturated (default: 17)",
    )
    p.add_argument(
        "--queries",
        default=DEFAULT_QUERIES,
        help="Comma-separated searches run at every camera",
    )
    p.add_argument(
        "--discover-only",
        action="store_true",
        help="Zoom and collect place URLs only; do not open each place",
    )
    p.add_argument(
        "--target",
        type=int,
        default=0,
        help="Stop after this many unique places (e.g. 800). 0 = scrape all areas.",
    )
    p.add_argument(
        "--area-pause",
        type=float,
        default=45.0,
        help="Seconds to rest between neighborhoods on home Wi-Fi (default: 45)",
    )
    p.add_argument(
        "-f",
        "--format",
        choices=["json", "csv", "both"],
        default="both",
        help="Output format (default: both)",
    )
    p.add_argument("-o", "--out", default="output", help="Output directory")
    p.add_argument(
        "--headless",
        action="store_true",
        help="Run browser hidden (default: visible — easier to debug blocks)",
    )
    p.add_argument(
        "--delay",
        type=float,
        default=2.5,
        help="Base seconds between place opens (default: 2.5). Actual wait uses jitter.",
    )
    p.add_argument(
        "--proxy",
        default=None,
        help=(
            "HTTP(S) proxy URL. Examples:\n"
            "  http://user:pass@host:port\n"
            "  http://user-country-in-session-ABC:pass@gate.provider.com:7000"
        ),
    )
    p.add_argument(
        "--rotate-every",
        type=int,
        default=0,
        help=(
            "After N place visits, close the browser context and open a fresh one "
            "(forces a new sticky session / IP on most residential gateways). 0 = never."
        ),
    )
    p.add_argument(
        "--max-backoff",
        type=float,
        default=120.0,
        help="Max seconds to sleep after a detected block (default: 120)",
    )
    p.add_argument(
        "--fresh",
        action="store_true",
        help="Ignore existing output files and start from scratch (default: resume & dedupe)",
    )
    p.add_argument(
        "--photos",
        type=int,
        default=8,
        help="Max place photos + review photos to collect each (default: 8)",
    )
    p.add_argument(
        "--enrich-csv",
        default=None,
        help="Re-visit maps_url rows in an existing CSV and fill wedding-rich fields",
    )
    p.add_argument(
        "--enrich-limit",
        type=int,
        default=0,
        help="Only enrich first N rows (0 = all). Useful for testing.",
    )
    args = p.parse_args()
    if not args.enrich_csv and not args.location and not args.areas_file:
        p.error("Provide -l/--location, --areas-file, or --enrich-csv")
    return args


def load_areas(args: argparse.Namespace) -> list[str]:
    if args.areas_file:
        path = Path(args.areas_file)
        lines = path.read_text(encoding="utf-8").splitlines()
        areas = [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]
        if not areas:
            raise SystemExit(f"No areas found in {path}")
        return areas
    return [args.location]


def place_key(row: dict) -> str:
    """Stable dedupe key across overlapping neighborhood searches."""
    url = row.get("maps_url") or ""
    m = re.search(r"!1s(0x[0-9a-f]+:0x[0-9a-f]+)", url, re.I)
    if m:
        return m.group(1).lower()
    m = re.search(r"(ChIJ[\w-]+)", url)
    if m:
        return m.group(1)
    name = (row.get("name") or "").strip().lower()
    addr = (row.get("address") or "").strip().lower()
    return f"{name}|{addr}"


def load_existing(csv_path: Path, json_path: Path) -> list[dict]:
    """Load previously saved places so multi-day runs can resume without duplicates."""
    rows: list[dict] = []
    if csv_path.exists():
        with csv_path.open(newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for raw in reader:
                row = {k: (v if v != "" else None) for k, v in raw.items()}
                for num in ("rating", "latitude", "longitude"):
                    if row.get(num) not in (None, ""):
                        try:
                            row[num] = float(row[num])
                        except ValueError:
                            pass
                if row.get("reviews_count") not in (None, ""):
                    try:
                        row["reviews_count"] = int(float(str(row["reviews_count"])))
                    except ValueError:
                        pass
                rows.append(row)
        return rows
    if json_path.exists():
        data = json.loads(json_path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    return []


def order_areas_for_resume(areas: list[str], existing: list[dict]) -> list[str]:
    """Visit new neighborhoods first; revisit old ones later for leftovers."""
    done = {str(r.get("search_area") or "").strip() for r in existing if r.get("search_area")}
    fresh = [a for a in areas if a not in done]
    revisit = [a for a in areas if a in done]
    return fresh + revisit


def parse_proxy(proxy_url: str | None) -> dict | None:
    """Convert http://user:pass@host:port into Playwright proxy dict."""
    if not proxy_url:
        return None
    parsed = urlparse(proxy_url)
    if not parsed.hostname or not parsed.port:
        raise ValueError(f"Invalid --proxy URL: {proxy_url}")
    server = f"{parsed.scheme or 'http'}://{parsed.hostname}:{parsed.port}"
    cfg: dict = {"server": server}
    if parsed.username:
        cfg["username"] = parsed.username
    if parsed.password:
        cfg["password"] = parsed.password
    return cfg


def with_fresh_session(proxy_url: str | None) -> str | None:
    """
    If the username contains 'session-' (common residential gateway pattern),
    replace it with a new session id so the next context gets a new sticky IP.
    """
    if not proxy_url:
        return None
    parsed = urlparse(proxy_url)
    user = parsed.username or ""
    if "session-" not in user and "-session-" not in user.lower():
        # Inject a session token many providers accept: user-session-XXXX
        if user:
            new_user = f"{user}-session-{uuid.uuid4().hex[:10]}"
        else:
            return proxy_url
    else:
        new_user = re.sub(
            r"(session[-_])[A-Za-z0-9]+",
            rf"\1{uuid.uuid4().hex[:10]}",
            user,
            count=1,
            flags=re.I,
        )
    password = parsed.password or ""
    auth = f"{new_user}:{password}@" if new_user else ""
    return f"{parsed.scheme}://{auth}{parsed.hostname}:{parsed.port}"


def human_pause(base: float, spread: float = 0.45) -> None:
    """Sleep base ± spread% — looks less robotic than a fixed delay."""
    low = max(0.3, base * (1 - spread))
    high = base * (1 + spread)
    time.sleep(random.uniform(low, high))


def dismiss_consent(page: Page) -> None:
    candidates = [
        'button:has-text("Accept all")',
        'button:has-text("I agree")',
        'button:has-text("Reject all")',
        'button:has-text("Accept")',
        'form[action*="consent"] button',
    ]
    for sel in candidates:
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=1200):
                btn.click(timeout=2000)
                page.wait_for_timeout(600)
                return
        except Exception:
            continue


def is_blocked(page: Page) -> bool:
    """Detect Google soft-blocks / captcha interstitial."""
    try:
        url = (page.url or "").lower()
        if "/sorry/" in url or "recaptcha" in url:
            return True
        body = page.locator("body").inner_text(timeout=3000).lower()
        return any(h in body for h in BLOCK_HINTS)
    except Exception:
        return False


def parse_lat_lng(url: str) -> tuple[float | None, float | None]:
    m = re.search(r"@(-?\d+\.\d+),(-?\d+\.\d+)", url)
    if m:
        return float(m.group(1)), float(m.group(2))
    m = re.search(r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)", url)
    if m:
        return float(m.group(1)), float(m.group(2))
    return None, None


def parse_query_list(raw: str) -> list[str]:
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


def viewport_span_deg(zoom: int, width_px: int = VIEWPORT_PX) -> float:
    """Longitude degrees across the browser window at this zoom."""
    return 360.0 * width_px / (256.0 * (2**zoom))


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    radius = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lng = math.radians(lng2 - lng1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lng / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def child_centers(lat: float, lng: float, zoom: int) -> list[tuple[float, float]]:
    """Four tighter cameras, each stepped a quarter of the parent view."""
    span = viewport_span_deg(zoom)
    d_lat = span / 4
    d_lng = (span / 4) / max(0.2, math.cos(math.radians(lat)))
    return [
        (lat + d_lat, lng + d_lng),
        (lat + d_lat, lng - d_lng),
        (lat - d_lat, lng + d_lng),
        (lat - d_lat, lng - d_lng),
    ]


def camera_key(query: str, lat: float, lng: float, zoom: int) -> str:
    return f"{query.strip().lower()}|{lat:.5f}|{lng:.5f}|{int(zoom)}"


def load_geocode_cache(path: Path) -> dict[str, tuple[float, float]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    cache: dict[str, tuple[float, float]] = {}
    if not isinstance(data, dict):
        return cache
    for name, point in data.items():
        if not isinstance(point, dict):
            continue
        try:
            cache[str(name)] = (float(point["lat"]), float(point["lng"]))
        except (KeyError, TypeError, ValueError):
            continue
    return cache


def save_geocode_cache(path: Path, cache: dict[str, tuple[float, float]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {name: {"lat": lat, "lng": lng} for name, (lat, lng) in cache.items()}
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_discovery(path: Path) -> dict[str, dict]:
    done: dict[str, dict] = {}
    if not path.exists():
        return done
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        try:
            key = camera_key(
                str(record.get("query") or ""),
                float(record["lat"]),
                float(record["lng"]),
                int(record["zoom"]),
            )
        except (KeyError, TypeError, ValueError):
            continue
        done[key] = record
    return done


def append_discovery(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def camera_search_url(query: str, lat: float, lng: float, zoom: int) -> str:
    return (
        f"https://www.google.com/maps/search/{quote_plus(query)}"
        f"/@{lat:.6f},{lng:.6f},{zoom}z/data=!3m1!4b1"
    )


def clean_website(href: str | None) -> str | None:
    if not href:
        return None
    if "google." in href and "url?q=" in href:
        m = re.search(r"[?&]q=([^&]+)", href)
        if m:
            from urllib.parse import unquote

            return unquote(m.group(1))
    return href


def text_or_none(page: Page, selector: str) -> str | None:
    try:
        loc = page.locator(selector).first
        if loc.count() == 0:
            return None
        t = loc.inner_text(timeout=2000).strip()
        return t or None
    except Exception:
        return None


def attr_or_none(page: Page, selector: str, attr: str) -> str | None:
    try:
        loc = page.locator(selector).first
        if loc.count() == 0:
            return None
        v = loc.get_attribute(attr, timeout=2000)
        return v.strip() if v else None
    except Exception:
        return None


def click_tab(page: Page, labels: tuple[str, ...]) -> bool:
    for label in labels:
        try:
            tab = page.locator(f'button[role="tab"]:has-text("{label}")').first
            if tab.count() and tab.is_visible(timeout=1200):
                tab.click(timeout=2500)
                page.wait_for_timeout(900)
                return True
        except Exception:
            continue
    return False


def collect_photo_urls(page: Page, limit: int) -> list[str]:
    """Gather image URLs from the current Maps panel / photo viewer."""
    if limit <= 0:
        return []
    try:
        urls = page.evaluate(
            """(limit) => {
              const out = [];
              const seen = new Set();
              const push = (u) => {
                if (!u || typeof u !== 'string') return;
                // Prefer full-size googleusercontent links; drop tiny icons
                if (!u.includes('googleusercontent.com') && !u.includes('ggpht.com')) return;
                if (u.includes('=w44') || u.includes('=w72') || u.includes('=s40')) return;
                const clean = u.split('=')[0] + '=s1200';
                if (seen.has(clean)) return;
                seen.add(clean);
                out.push(clean);
              };
              document.querySelectorAll('img').forEach((img) => push(img.src || img.getAttribute('data-src')));
              document.querySelectorAll('[style*="background-image"]').forEach((el) => {
                const m = (el.getAttribute('style') || '').match(/url\\(["']?(.*?)["']?\\)/);
                if (m) push(m[1]);
              });
              return out.slice(0, limit);
            }""",
            limit,
        )
        return list(urls or [])
    except Exception:
        return []


def collect_attributes(page: Page) -> list[str]:
    """Read About-tab style amenity / attribute chips."""
    try:
        attrs = page.evaluate(
            """() => {
              const noise = /^(about|overview|reviews|photos|update|suggest|owned by|google maps|back|search|close|menu|directions|save|share|nearby|send to phone|add label|your timeline|app|sign in|next page|previous|see photos|learn more|more info|collapse|expand|available search)/i;
              const out = [];
              const seen = new Set();
              const push = (t) => {
                const s = (t || '').replace(/\\s+/g, ' ').trim();
                if (!s || s.length < 3 || s.length > 60) return;
                const low = s.toLowerCase();
                if (seen.has(low)) return;
                if (noise.test(s)) return;
                if (/^\\d+(\\.\\d+)?$/.test(s)) return;
                // Prefer amenity-like phrases
                if (!/[a-z]/i.test(s)) return;
                seen.add(low);
                out.push(s);
              };
              // Prefer list items inside the About panel when present
              const roots = [
                ...document.querySelectorAll('[role="region"]'),
                document.body,
              ];
              for (const root of roots) {
                root.querySelectorAll('[role="listitem"]').forEach((el) => {
                  push(el.getAttribute('aria-label') || el.textContent || '');
                });
              }
              // Fallback: common amenity buttons with useful aria-labels
              document.querySelectorAll('button[aria-label], div[aria-label]').forEach((el) => {
                const label = (el.getAttribute('aria-label') || '').trim();
                if (/outdoor|indoor|seating|parking|wifi|wheelchair|restroom|toilet|wedding|banquet|air.?condition|valet|live music|alcohol|vegetarian|reservation|dress code|good for|crowd|groups/i.test(label)) {
                  push(label);
                }
              });
              return out.slice(0, 40);
            }"""
        )
        return list(attrs or [])
    except Exception:
        return []


def extract_hours(page: Page) -> str | None:
    try:
        label = attr_or_none(page, 'button[data-item-id="oh"]', "aria-label")
        if label:
            return re.sub(r"(?i)^hours?:\s*", "", label).strip() or None
        # Table under About / Overview
        rows = page.evaluate(
            """() => {
              const rows = [];
              document.querySelectorAll('table tr').forEach((tr) => {
                const cells = [...tr.querySelectorAll('td')].map(td => td.innerText.trim()).filter(Boolean);
                if (cells.length >= 2) rows.push(cells.join(': '));
              });
              return rows.slice(0, 7);
            }"""
        )
        if rows:
            return "; ".join(rows)
    except Exception:
        pass
    return None


def extract_price_bits(page: Page, description: str | None, attributes: list[str]) -> tuple[str | None, str | None]:
    """Maps rarely lists wedding package ₹ amounts — capture whatever price signal exists."""
    blob = " ".join(
        [
            description or "",
            " ".join(attributes),
            text_or_none(page, "body") or "",
        ]
    )
    # ₹₹ style levels
    level = None
    m = re.search(r"(₹{1,4}|\${1,4}|€{1,4})", blob)
    if m:
        level = m.group(1)
    # Explicit amounts e.g. ₹50,000 / Rs 1.5 lakh / starting from 80000
    amounts = re.findall(
        r"(?:₹|Rs\.?\s*|INR\s*)([\d,]+(?:\.\d+)?)\s*(?:/-)?(?:\s*(?:lakh|lac|L|crore|Cr))?",
        blob,
        flags=re.I,
    )
    # Also "starting from 50000"
    amounts += re.findall(
        r"(?:starting\s+(?:from|at)|from|packages?\s+(?:from|at)|charges?\s+(?:from|at))\s*(?:₹|Rs\.?\s*)?([\d,]+)",
        blob,
        flags=re.I,
    )
    cleaned = []
    for a in amounts:
        n = a.replace(",", "")
        # Wedding packages are rarely under ~₹10k; skip small/noisy numbers
        if n.isdigit() and int(n) >= 10000:
            cleaned.append(a)
    estimated = None
    if cleaned:
        uniq = list(dict.fromkeys(cleaned))[:5]
        estimated = "text mentions on Maps: " + "; ".join(f"₹{u}" for u in uniq)
        estimated += " (verify with venue — Maps packages are often incomplete)"
    elif level:
        estimated = f"Maps price level: {level} (exact wedding package usually not listed — ask venue)"
    else:
        estimated = "not listed on Google Maps — usually quoted on call / website"
    return level, estimated


def infer_venue_setting(name: str | None, category: str | None, description: str | None, attributes: list[str]) -> str:
    text = " ".join(
        [
            name or "",
            category or "",
            description or "",
            " ".join(attributes),
        ]
    ).lower()
    outdoor_hits = any(
        k in text
        for k in (
            "garden",
            "lawn",
            "outdoor",
            "open air",
            "open-air",
            "farmhouse",
            "farm house",
            "terrace",
            "rooftop",
            "resort lawn",
        )
    )
    indoor_hits = any(
        k in text
        for k in (
            "banquet",
            "indoor",
            "ballroom",
            "convention",
            "conference hall",
            "air conditioned",
            "air-conditioned",
            "a/c hall",
            "ac hall",
        )
    )
    if outdoor_hits and indoor_hits:
        return "both"
    if outdoor_hits:
        return "outdoor"
    if indoor_hits:
        return "indoor"
    return "unknown"


def infer_hosts_weddings(
    name: str | None, category: str | None, description: str | None, attributes: list[str], query_hint: str = ""
) -> tuple[str, str]:
    text = " ".join(
        [
            name or "",
            category or "",
            description or "",
            " ".join(attributes),
            query_hint,
        ]
    ).lower()
    strong = [
        "wedding venue",
        "wedding hall",
        "marriage hall",
        "marriage garden",
        "banquet",
        "mandap",
        "shaadi",
        "vivah",
        "wedding lawn",
        "wedding resort",
    ]
    soft = ["reception", "party hall", "event venue", "function hall", "party plot"]
    hits = [k for k in strong if k in text]
    soft_hits = [k for k in soft if k in text]
    if hits:
        return "yes", "; ".join(hits[:6])
    if soft_hits:
        return "likely", "; ".join(soft_hits[:6])
    # Category alone often enough
    cat = (category or "").lower()
    if any(k in cat for k in ("wedding", "banquet", "marriage")):
        return "yes", category or "category match"
    return "unknown", ""


def _is_noise_description(text: str | None) -> bool:
    if not text:
        return True
    low = text.lower()
    junk = (
        "find local businesses",
        "view maps and get driving directions",
        "google maps",
        "cookie",
        "before you continue",
        "closed ·",
        "opens ",
        "at this place",
        "your timeline",
    )
    if any(j in low for j in junk):
        return True
    # Reject panel chrome that is mostly rating / category lines
    if re.search(r"\d\.\d\s*\(\d+\)", text) and len(text) < 120:
        return True
    return False

def extract_description(page: Page) -> str | None:
    candidates = [
        'div[data-attrid="description"]',
        'button[jsaction*="pane.attributes.expand"]',
        'div.PYvSYb',  # common Maps editorial/description class (may drift)
    ]
    for sel in candidates:
        try:
            v = text_or_none(page, sel)
            if v and len(v) > 20 and not _is_noise_description(v):
                return v.strip()
        except Exception:
            continue
    # Fallback: business blurb mentioning venue keywords
    try:
        v = page.evaluate(
            """() => {
              const junk = /find local businesses|driving directions|google maps|cookie|before you continue/i;
              const nodes = [...document.querySelectorAll('div, span')];
              for (const n of nodes) {
                const t = (n.innerText || '').trim();
                if (junk.test(t)) continue;
                if (t.length > 60 && t.length < 600 && /wedding|banquet|garden|lawn|hall|party|event|venue|reception/i.test(t)) {
                  if (n.children.length <= 3) return t;
                }
              }
              return null;
            }"""
        )
        if v and not _is_noise_description(v):
            return v
    except Exception:
        pass
    return None


def extract_place(page: Page, maps_url: str, max_photos: int = 8, query_hint: str = "") -> dict:
    name = text_or_none(page, "h1")
    category = text_or_none(page, 'button[jsaction*="category"]') or text_or_none(
        page, 'button[jsaction*="pane.rating.category"]'
    )

    address = attr_or_none(page, 'button[data-item-id="address"]', "aria-label")
    if address and address.lower().startswith("address:"):
        address = address.split(":", 1)[1].strip()
    if not address:
        address = text_or_none(page, 'button[data-item-id="address"]')

    phone_label = attr_or_none(page, 'button[data-item-id^="phone:"]', "aria-label")
    phone = None
    if phone_label:
        phone = re.sub(r"(?i)^phone:\s*", "", phone_label).strip()
    if not phone:
        phone = text_or_none(page, 'button[data-item-id^="phone:"]')

    website = clean_website(attr_or_none(page, 'a[data-item-id="authority"]', "href"))
    if not website:
        website = clean_website(attr_or_none(page, 'a[aria-label^="Website"]', "href"))

    menu_or_booking = clean_website(
        attr_or_none(page, 'a[data-item-id="menu"]', "href")
    ) or clean_website(attr_or_none(page, 'a[aria-label*="Menu" i]', "href"))
    if not menu_or_booking:
        menu_or_booking = clean_website(
            attr_or_none(page, 'a[data-item-id="authority"]', "href")
        )

    plus_code = attr_or_none(page, 'button[data-item-id="oloc"]', "aria-label")
    if plus_code and ":" in plus_code:
        plus_code = plus_code.split(":", 1)[1].strip()

    rating_raw = text_or_none(page, 'div.F7nice span[aria-hidden="true"]') or text_or_none(
        page, 'span[aria-label*="stars"]'
    )
    rating = None
    if rating_raw:
        m = re.search(r"(\d+[.,]\d+|\d+)", rating_raw.replace(",", "."))
        if m:
            rating = float(m.group(1))

    reviews_raw = text_or_none(page, 'div.F7nice span[aria-label*="review"]') or attr_or_none(
        page, 'button[jsaction*="review"]', "aria-label"
    )
    reviews_count = None
    if reviews_raw:
        digits = re.sub(r"[^\d]", "", reviews_raw)
        if digits:
            reviews_count = int(digits)

    lat, lng = parse_lat_lng(page.url) if page.url else parse_lat_lng(maps_url)
    description = extract_description(page)
    opening_hours = extract_hours(page)

    # About tab → attributes (amenities / accessibility / offerings)
    attributes: list[str] = []
    if click_tab(page, ("About", "Overview")):
        human_pause(0.6, spread=0.2)
        attributes = collect_attributes(page)
        if not description:
            description = extract_description(page)
        if not opening_hours:
            opening_hours = extract_hours(page)

    price_level, estimated_charges = extract_price_bits(page, description, attributes)
    venue_setting = infer_venue_setting(name, category, description, attributes)
    hosts_weddings, wedding_signals = infer_hosts_weddings(
        name, category, description, attributes, query_hint=query_hint
    )

    # Place photos — try Photos tab, else click the hero image strip
    photo_urls: list[str] = []
    if max_photos > 0:
        opened_photos = click_tab(page, ("Photos", "Photo"))
        if not opened_photos:
            for sel in (
                'button[jsaction*="pane.heroHeaderImage"]',
                'button[aria-label*="Photo"]',
                'img[src*="googleusercontent.com"]',
            ):
                try:
                    loc = page.locator(sel).first
                    if loc.count() and loc.is_visible(timeout=1000):
                        loc.click(timeout=2500)
                        opened_photos = True
                        break
                except Exception:
                    continue
        if opened_photos:
            human_pause(0.9, spread=0.2)
            try:
                page.mouse.wheel(0, 1400)
                page.wait_for_timeout(800)
            except Exception:
                pass
            photo_urls = collect_photo_urls(page, max_photos)

    # Review photos
    review_photo_urls: list[str] = []
    if max_photos > 0 and click_tab(page, ("Reviews", "Review")):
        human_pause(0.8, spread=0.2)
        try:
            page.mouse.wheel(0, 1600)
            page.wait_for_timeout(800)
        except Exception:
            pass
        review_photo_urls = collect_photo_urls(page, max_photos)
        # If place photos failed, reuse review photos as gallery fallback later in consumers
        if not photo_urls and review_photo_urls:
            photo_urls = list(review_photo_urls)
    return {
        "name": name,
        "category": category,
        "address": address,
        "phone": phone,
        "website": website,
        "rating": rating,
        "reviews_count": reviews_count,
        "maps_url": maps_url or page.url,
        "latitude": lat,
        "longitude": lng,
        "description": description,
        "plus_code": plus_code,
        "opening_hours": opening_hours,
        "price_level": price_level,
        "estimated_charges": estimated_charges,
        "attributes": " | ".join(attributes) if attributes else None,
        "venue_setting": venue_setting,
        "hosts_weddings": hosts_weddings,
        "wedding_signals": wedding_signals or None,
        "photo_urls": " | ".join(photo_urls) if photo_urls else None,
        "review_photo_urls": " | ".join(review_photo_urls) if review_photo_urls else None,
        "menu_or_booking_url": menu_or_booking if menu_or_booking != website else None,
    }


def clean_place_href(href: str | None) -> str | None:
    if not href or "/maps/place/" not in href:
        return None
    clean = href.split("&")[0]
    if clean.startswith("/"):
        clean = "https://www.google.com" + clean
    return clean


def harvest_place_urls(page: Page, seen: list[str], max_results: int) -> None:
    links = page.locator('a[href*="/maps/place/"]')
    try:
        count = links.count()
    except Exception:
        return
    for i in range(count):
        if len(seen) >= max_results:
            return
        try:
            href = links.nth(i).get_attribute("href")
        except Exception:
            continue
        clean = clean_place_href(href)
        if clean and clean not in seen:
            seen.append(clean)


def feed_reached_end(page: Page) -> bool:
    try:
        feed = page.locator('div[role="feed"]')
        if feed.count() == 0:
            return False
        text = feed.inner_text(timeout=2000).lower()
        return "reached the end of the list" in text
    except Exception:
        return False


def collect_result_urls(page: Page, max_results: int) -> list[str]:
    """Scroll the results feed until Maps says the list is finished."""
    feed = page.locator('div[role="feed"]')
    try:
        feed.wait_for(state="visible", timeout=20000)
    except PlaywrightTimeout:
        seen: list[str] = []
        harvest_place_urls(page, seen, max_results)
        return seen

    seen = []
    stagnant = 0
    while len(seen) < max_results and stagnant < EMPTY_SCROLL_LIMIT:
        before = len(seen)
        harvest_place_urls(page, seen, max_results)
        if feed_reached_end(page) or len(seen) >= max_results:
            break
        if len(seen) == before:
            stagnant += 1
        else:
            stagnant = 0
        try:
            feed.evaluate("el => { el.scrollTop = el.scrollHeight; }")
        except Exception:
            page.mouse.wheel(0, 2000)
        page.wait_for_timeout(int(random.uniform(1200, 2000)))

    return seen[:max_results]


def open_context(browser: Browser, proxy_url: str | None) -> tuple[BrowserContext, Page]:
    proxy = parse_proxy(proxy_url)
    context = browser.new_context(
        viewport={"width": 1440, "height": 900},
        locale="en-US",
        timezone_id="Asia/Kolkata",
        user_agent=(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/122.0.0.0 Safari/537.36"
        ),
        proxy=proxy,
    )
    # Light stealth: hide navigator.webdriver
    context.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
    )
    page = context.new_page()
    return context, page


def handle_block(page: Page, attempt: int, max_backoff: float) -> None:
    wait = min(max_backoff, (2**attempt) * 5 + random.uniform(1, 4))
    print(
        f"  ! Block/captcha detected — backing off {wait:.0f}s "
        f"(attempt {attempt}). Solve captcha in the window if visible.",
        file=sys.stderr,
    )
    time.sleep(wait)
    try:
        page.reload(wait_until="domcontentloaded", timeout=45000)
        dismiss_consent(page)
    except Exception:
        pass


def click_search_this_area(page: Page) -> bool:
    """Rebind the result list to the current camera. Maps does not do this on zoom alone."""
    try:
        button = page.get_by_role("button", name=re.compile(r"search this area", re.I))
        if button.count() and button.first.is_visible(timeout=2000):
            button.first.click(timeout=3000)
            page.wait_for_timeout(1500)
            return True
    except Exception:
        pass
    try:
        label = page.locator('[aria-label*="Search this area" i]').first
        if label.count() and label.is_visible(timeout=1000):
            label.click(timeout=3000)
            page.wait_for_timeout(1500)
            return True
    except Exception:
        return False
    return False


def camera_jumped(page: Page, lat: float, lng: float) -> bool:
    got_lat, got_lng = parse_lat_lng(page.url)
    if got_lat is None or got_lng is None:
        return True
    return haversine_km(lat, lng, got_lat, got_lng) > CAMERA_JUMP_KM


def lock_camera(page: Page, query: str, lat: float, lng: float, zoom: int) -> None:
    url = camera_search_url(query, lat, lng, zoom)
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    dismiss_consent(page)
    human_pause(1.2, spread=0.25)
    click_search_this_area(page)
    if camera_jumped(page, lat, lng):
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        dismiss_consent(page)
        human_pause(1.0, spread=0.2)
        click_search_this_area(page)


def geocode_area(page: Page, location: str) -> tuple[float, float] | None:
    page.goto(
        f"https://www.google.com/maps/search/{quote_plus(location)}",
        wait_until="domcontentloaded",
        timeout=60000,
    )
    dismiss_consent(page)
    for _ in range(24):
        lat, lng = parse_lat_lng(page.url)
        if lat is not None and lng is not None:
            return lat, lng
        page.wait_for_timeout(500)
    return None


def discover_cell(
    page: Page,
    query: str,
    area: str,
    lat: float,
    lng: float,
    zoom: int,
    max_zoom: int,
    cell_cap: int,
    discovery_path: Path | None,
    done: dict[str, dict],
    max_backoff: float,
    delay: float,
) -> list[str]:
    """Search one camera. Split into four tighter cameras when the feed is full."""
    key = camera_key(query, lat, lng, zoom)
    if key in done:
        urls = [u for u in (done[key].get("urls") or []) if isinstance(u, str)]
        print(f"  · {query} @{lat:.4f},{lng:.4f} z{zoom} — {len(urls)} cached")
    else:
        print(f"  · {query} @{lat:.4f},{lng:.4f} z{zoom}")
        try:
            lock_camera(page, query, lat, lng, zoom)
            if is_blocked(page):
                handle_block(page, attempt=1, max_backoff=max_backoff)
                if is_blocked(page):
                    print("    blocked — camera not saved", file=sys.stderr)
                    return []
            urls = collect_result_urls(page, cell_cap)
        except Exception as exc:
            print(f"    camera failed: {exc}", file=sys.stderr)
            return []
        record = {
            "area": area,
            "query": query,
            "lat": lat,
            "lng": lng,
            "zoom": zoom,
            "urls": urls,
        }
        if discovery_path is not None:
            append_discovery(discovery_path, record)
        done[key] = record
        print(f"    {len(urls)} listings")
        human_pause(max(0.8, delay * 0.4))

    found = list(urls)
    if len(urls) >= SATURATION and zoom < max_zoom:
        print(f"    saturated ({len(urls)}) — zoom {zoom + 1}")
        for child_lat, child_lng in child_centers(lat, lng, zoom):
            found.extend(
                discover_cell(
                    page,
                    query,
                    area,
                    child_lat,
                    child_lng,
                    zoom + 1,
                    max_zoom,
                    cell_cap,
                    discovery_path,
                    done,
                    max_backoff,
                    delay,
                )
            )
    return list(dict.fromkeys(found))


def scrape_area(
    browser: Browser,
    query: str,
    location: str,
    max_results: int,
    delay: float,
    proxy_url: str | None,
    rotate_every: int,
    max_backoff: float,
    known_keys: set[str],
    remaining: int | None,
    max_photos: int = 8,
    queries: list[str] | None = None,
    zoom: int = 16,
    max_zoom: int = 17,
    geocode_cache: dict[str, tuple[float, float]] | None = None,
    geocode_path: Path | None = None,
    discovery_path: Path | None = None,
    discover_only: bool = False,
) -> tuple[list[dict], str | None]:
    """
    Scrape one neighborhood by zooming a camera grid, then opening new places.
    Each camera collects up to max(CELL_CAP, max_results) listings.
    remaining: stop after this many NEW unique rows (None = no extra cap).
    Returns (new_rows, last_proxy_url_used).
    """
    query_list = [q for q in (queries or [query]) if q.strip()] or [query]
    hint = query_list[0]
    # Neighbourhood size no longer truncates the feed. A camera still stops at
    # the Maps ceiling, unless the caller explicitly asks for more.
    cell_cap = max(CELL_CAP, max_results)
    current_proxy = proxy_url
    results: list[dict] = []
    cache = geocode_cache if geocode_cache is not None else {}

    context, page = open_context(browser, current_proxy)
    try:
        if location in cache:
            lat, lng = cache[location]
            print(f"Geocode cache: {location} @ {lat:.5f},{lng:.5f}")
        else:
            print(f"Geocoding {location}")
            try:
                point = geocode_area(page, location)
            except Exception as exc:
                print(f"  Geocode failed for {location}: {exc}", file=sys.stderr)
                return results, current_proxy
            if is_blocked(page):
                handle_block(page, attempt=1, max_backoff=max_backoff)
                if is_blocked(page):
                    print(
                        f"  Blocked while geocoding {location}. Skipping area.",
                        file=sys.stderr,
                    )
                    return results, current_proxy
                point = geocode_area(page, location)
            if point is None:
                print(f"  No coordinates for {location}. Skipping area.", file=sys.stderr)
                return results, current_proxy
            lat, lng = point
            cache[location] = (lat, lng)
            if geocode_path is not None:
                save_geocode_cache(geocode_path, cache)
            print(f"  {location} @ {lat:.5f},{lng:.5f}")

        done = load_discovery(discovery_path) if discovery_path is not None else {}
        place_urls: list[str] = []
        seen_urls: set[str] = set()
        for area_query in query_list:
            for url in discover_cell(
                page,
                area_query,
                location,
                lat,
                lng,
                zoom,
                max_zoom,
                cell_cap,
                discovery_path,
                done,
                max_backoff,
                delay,
            ):
                if url not in seen_urls:
                    seen_urls.add(url)
                    place_urls.append(url)
        print(f"  {len(place_urls)} unique listings across {len(query_list)} queries")

        if discover_only:
            print("  Discover-only — not opening place pages")
            return results, current_proxy

        block_streak = 0
        since_rotate = 0

        for idx, place_url in enumerate(place_urls, start=1):
            if remaining is not None and len(results) >= remaining:
                break

            # Cheap URL-level skip before opening the page
            url_key = place_key({"maps_url": place_url, "name": "", "address": ""})
            if url_key in known_keys and (url_key.startswith("0x") or url_key.startswith("ChIJ")):
                print(f"  [{idx}/{len(place_urls)}] skip (already have)")
                continue

            if rotate_every > 0 and since_rotate >= rotate_every:
                print("  → Rotating browser session / proxy identity...")
                context.close()
                current_proxy = with_fresh_session(proxy_url) if proxy_url else None
                context, page = open_context(browser, current_proxy)
                since_rotate = 0
                human_pause(delay)

            try:
                page.goto(place_url, wait_until="domcontentloaded", timeout=45000)
                dismiss_consent(page)

                if is_blocked(page):
                    block_streak += 1
                    handle_block(page, attempt=block_streak, max_backoff=max_backoff)
                    if is_blocked(page):
                        print("  → Rotating after unresolved block...", file=sys.stderr)
                        context.close()
                        current_proxy = with_fresh_session(proxy_url) if proxy_url else None
                        context, page = open_context(browser, current_proxy)
                        page.goto(place_url, wait_until="domcontentloaded", timeout=45000)
                        dismiss_consent(page)
                        if is_blocked(page):
                            print(f"  [{idx}/{len(place_urls)}] skipped (blocked)", file=sys.stderr)
                            continue
                    block_streak = 0
                else:
                    block_streak = 0

                try:
                    page.locator("h1").first.wait_for(state="visible", timeout=15000)
                except PlaywrightTimeout:
                    pass
                human_pause(0.8, spread=0.3)

                row = extract_place(
                    page, place_url, max_photos=max_photos, query_hint=hint
                )
                row["search_area"] = location
                key = place_key(row)
                if key in known_keys:
                    print(f"  [{idx}/{len(place_urls)}] skip dup: {row.get('name')}")
                    continue

                known_keys.add(key)
                results.append(row)
                print(
                    f"  [{idx}/{len(place_urls)}] +{row.get('name') or '(unknown)'} "
                    f"[{row.get('venue_setting')}/{row.get('hosts_weddings')}] "
                    f"(unique {len(known_keys)})"
                )
                since_rotate += 1
                human_pause(delay)
            except Exception as exc:
                print(f"  [{idx}/{len(place_urls)}] failed: {exc}", file=sys.stderr)
                continue
    finally:
        context.close()

    return results, current_proxy


def enrich_csv(
    csv_path: Path,
    out_csv: Path,
    out_json: Path | None,
    headless: bool,
    delay: float,
    proxy_url: str | None,
    rotate_every: int,
    max_backoff: float,
    max_photos: int,
    limit: int,
    query_hint: str,
) -> list[dict]:
    """Re-open each maps_url and fill wedding-rich columns onto existing rows."""
    rows = load_existing(csv_path, Path("__none__.json"))
    if not rows:
        raise SystemExit(f"No rows found in {csv_path}")
    if limit > 0:
        rows = rows[:limit]

    current_proxy = proxy_url
    since_rotate = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=headless,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context, page = open_context(browser, current_proxy)
        try:
            for idx, row in enumerate(rows, start=1):
                url = (row.get("maps_url") or "").strip()
                if not url:
                    print(f"  [{idx}/{len(rows)}] skip (no maps_url)")
                    continue

                if rotate_every > 0 and since_rotate >= rotate_every:
                    print("  → Rotating browser session / proxy identity...")
                    context.close()
                    current_proxy = with_fresh_session(proxy_url) if proxy_url else None
                    context, page = open_context(browser, current_proxy)
                    since_rotate = 0
                    human_pause(delay)

                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    dismiss_consent(page)
                    if is_blocked(page):
                        handle_block(page, attempt=1, max_backoff=max_backoff)
                        if is_blocked(page):
                            print(f"  [{idx}/{len(rows)}] blocked — skipped", file=sys.stderr)
                            continue
                    try:
                        page.locator("h1").first.wait_for(state="visible", timeout=15000)
                    except PlaywrightTimeout:
                        pass
                    human_pause(0.7, spread=0.25)

                    rich = extract_place(
                        page,
                        url,
                        max_photos=max_photos,
                        query_hint=query_hint or row.get("category") or "wedding",
                    )
                    # Keep original identity fields if enrichment misses them
                    for key, value in rich.items():
                        if value not in (None, ""):
                            row[key] = value

                    print(
                        f"  [{idx}/{len(rows)}] {row.get('name')} "
                        f"→ {row.get('venue_setting')}/{row.get('hosts_weddings')} "
                        f"photos={len(str(row.get('photo_urls') or '').split(' | ')) if row.get('photo_urls') else 0}"
                    )
                    since_rotate += 1
                    human_pause(delay)

                    # Checkpoint every 5 rows
                    if idx % 5 == 0 or idx == len(rows):
                        save_csv(rows, out_csv)
                        if out_json:
                            save_json(rows, out_json)
                except Exception as exc:
                    print(f"  [{idx}/{len(rows)}] failed: {exc}", file=sys.stderr)
                    continue
        finally:
            context.close()
            browser.close()

    save_csv(rows, out_csv)
    if out_json:
        save_json(rows, out_json)
    return rows


def scrape_many(
    query: str,
    areas: list[str],
    per_area: int,
    target: int,
    headless: bool,
    delay: float,
    proxy_url: str | None,
    rotate_every: int,
    max_backoff: float,
    area_pause: float,
    save_cb,
    existing: list[dict] | None = None,
    max_photos: int = 8,
    queries: list[str] | None = None,
    zoom: int = 16,
    max_zoom: int = 17,
    geocode_cache: dict[str, tuple[float, float]] | None = None,
    geocode_path: Path | None = None,
    discovery_path: Path | None = None,
    discover_only: bool = False,
) -> list[dict]:
    all_rows: list[dict] = list(existing or [])
    known: set[str] = set()
    for r in all_rows:
        key = place_key(r)
        if key and key != "|":
            known.add(key)
    current_proxy = proxy_url

    if all_rows:
        print(f"Resuming with {len(all_rows)} existing unique places (duplicates will be skipped).")

    if target and len(all_rows) >= target:
        print(f"Already have {len(all_rows)} places ≥ target {target}. Nothing to do.")
        return all_rows

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=headless,
            args=["--disable-blink-features=AutomationControlled"],
        )
        if current_proxy:
            print(f"Proxy enabled: {urlparse(current_proxy).hostname}")

        for i, area in enumerate(areas, start=1):
            if target and len(all_rows) >= target:
                break

            remaining = (target - len(all_rows)) if target else None
            print(f"\n=== Area {i}/{len(areas)}: {area}  (have {len(all_rows)}"
                  f"{f'/{target}' if target else ''} unique) ===")

            new_rows, current_proxy = scrape_area(
                browser=browser,
                query=query,
                location=area,
                max_results=per_area,
                delay=delay,
                proxy_url=current_proxy or proxy_url,
                rotate_every=rotate_every,
                max_backoff=max_backoff,
                known_keys=known,
                remaining=remaining,
                max_photos=max_photos,
                queries=queries,
                zoom=zoom,
                max_zoom=max_zoom,
                geocode_cache=geocode_cache,
                geocode_path=geocode_path,
                discovery_path=discovery_path,
                discover_only=discover_only,
            )
            all_rows.extend(new_rows)
            save_cb(all_rows)
            print(f"  Area done — +{len(new_rows)} new, {len(all_rows)} total unique. Saved.")

            if target and len(all_rows) >= target:
                print(f"\nReached target of {target} unique places.")
                break

            if i < len(areas):
                pause = area_pause + random.uniform(0, 15)
                print(f"  Resting {pause:.0f}s before next area (home Wi-Fi safety)...")
                time.sleep(pause)

        browser.close()

    return all_rows


def save_json(rows: list[dict], path: Path) -> None:
    path.write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")


def save_csv(rows: list[dict], path: Path) -> None:
    fields = EXPORT_FIELDS + ["search_area"]
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    args = parse_args()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.enrich_csv:
        src = Path(args.enrich_csv)
        out_csv = out_dir / f"{src.stem}_enriched.csv"
        out_json = (
            out_dir / f"{src.stem}_enriched.json"
            if args.format in ("json", "both")
            else None
        )
        print(f"Enriching {src} → {out_csv}")
        rows = enrich_csv(
            csv_path=src,
            out_csv=out_csv,
            out_json=out_json,
            headless=args.headless,
            delay=args.delay,
            proxy_url=args.proxy,
            rotate_every=args.rotate_every or (25 if args.proxy else 0),
            max_backoff=args.max_backoff,
            max_photos=args.photos,
            limit=args.enrich_limit,
            query_hint=args.query,
        )
        print(f"\nDone — enriched {len(rows)} places.")
        print(f"  → {out_csv}")
        if out_json:
            print(f"  → {out_json}")
        return 0 if rows else 1

    areas = load_areas(args)
    multi = len(areas) > 1 or bool(args.areas_file)
    per_area = args.per_area if multi else args.max
    target = args.target

    if multi:
        slug = f"{args.query}_multi"
    else:
        slug = f"{args.query}_{areas[0]}".replace(" ", "_").replace(",", "")
    json_path = out_dir / f"{slug}.json"
    csv_path = out_dir / f"{slug}.csv"

    def save_cb(rows: list[dict]) -> None:
        if args.format in ("json", "both"):
            save_json(rows, json_path)
        if args.format in ("csv", "both"):
            save_csv(rows, csv_path)

    existing: list[dict] = []
    if multi and not args.fresh:
        existing = load_existing(csv_path, json_path)
        if existing:
            areas = order_areas_for_resume(areas, existing)

    queries = parse_query_list(args.queries) or [args.query]
    geocode_path = out_dir / "geocode.json"
    discovery_path = out_dir / "discovery.jsonl"
    geocode_cache = load_geocode_cache(geocode_path)
    if args.discover_only:
        print("Discover-only: cameras will be saved to", discovery_path)

    if multi:
        print(
            f"Multi-area run: {len(areas)} areas, zoom {args.zoom}–{args.max_zoom}, "
            f"{len(queries)} queries"
            f"{f', target {target}' if target else ''} "
            f"(each camera is capped at {CELL_CAP}; full cells split until z{args.max_zoom})"
        )
        rotate = args.rotate_every or (25 if args.proxy else 0)
        rows = scrape_many(
            query=args.query,
            areas=areas,
            per_area=per_area,
            target=target,
            headless=args.headless,
            delay=args.delay,
            proxy_url=args.proxy,
            rotate_every=rotate,
            max_backoff=args.max_backoff,
            area_pause=args.area_pause,
            save_cb=save_cb,
            existing=existing,
            max_photos=args.photos,
            queries=queries,
            zoom=args.zoom,
            max_zoom=args.max_zoom,
            geocode_cache=geocode_cache,
            geocode_path=geocode_path,
            discovery_path=discovery_path,
            discover_only=args.discover_only,
        )
    else:
        known: set[str] = set()
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=args.headless,
                args=["--disable-blink-features=AutomationControlled"],
            )
            rows, _ = scrape_area(
                browser=browser,
                query=args.query,
                location=areas[0],
                max_results=per_area,
                delay=args.delay,
                proxy_url=args.proxy,
                rotate_every=args.rotate_every,
                max_backoff=args.max_backoff,
                known_keys=known,
                remaining=per_area,
                max_photos=args.photos,
                queries=queries,
                zoom=args.zoom,
                max_zoom=args.max_zoom,
                geocode_cache=geocode_cache,
                geocode_path=geocode_path,
                discovery_path=discovery_path,
                discover_only=args.discover_only,
            )
            browser.close()
        save_cb(rows)

    if args.discover_only:
        cameras = load_discovery(discovery_path)
        print(f"\nDiscovery saved — {len(cameras)} cameras → {discovery_path}")
        return 0 if cameras else 1

    print(f"\nDone — {len(rows)} unique places.")
    if args.format in ("json", "both"):
        print(f"  → {json_path}")
    if args.format in ("csv", "both"):
        print(f"  → {csv_path}")
    return 0 if rows else 1


if __name__ == "__main__":
    raise SystemExit(main())