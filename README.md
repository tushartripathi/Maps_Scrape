# Local Google Maps Scraper (no Apify)

Scrapes restaurant / hotel listings from Google Maps **on your machine** with [Playwright](https://playwright.dev/). No Apify account, no API key, no cloud Actor fees.

## What you get

For each place:

- name, category, address, phone, website  
- rating, review count, maps URL, lat/lng  
- **Wedding enrichment:** description, hours, plus code, attributes  
- `venue_setting` (indoor / outdoor / both / unknown)  
- `hosts_weddings` (yes / likely / unknown) + signals  
- photo URLs + review photo URLs  
- estimated charges when Maps mentions them (often **not listed** — quoted by venue)  

### Enrich an existing CSV (recommended for Dehradun list)

```bash
# Test first 5
python scrape_maps.py -q "wedding halls" \
  --enrich-csv output_dehradun/dehradun_combined.csv \
  --enrich-limit 5 --photos 8 --delay 2.5 \
  -o output_dehradun

# Full list (~3–8s per venue)
python scrape_maps.py -q "wedding halls" \
  --enrich-csv output_dehradun/dehradun_combined.csv \
  --photos 8 --delay 2.5 \
  -o output_dehradun
```

Writes `output_dehradun/dehradun_combined_enriched.csv`. Then refresh the site:

```bash
python site/build_data.py
```

## Setup

```bash
cd Maps_Scrape
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

## Usage

```bash
# Small single-area test
python scrape_maps.py -q restaurants -l "Bandra West, Mumbai" -m 20

# 500–1000 unique places (multi-neighborhood — required)
python scrape_maps.py -q restaurants \
  --areas-file areas/mumbai.txt \
  --per-area 50 \
  --target 800 \
  --delay 2.5 \
  --area-pause 45
```

Progress is saved after **each area** to `output/restaurants_multi.csv` so you can stop/resume-ish without losing data.

### Why not ` -l "Mumbai" -m 1000`?

Google Maps returns ~**120 results max per search**. One city query cannot fill 500–1000. You must split into neighborhoods (that's what `areas/mumbai.txt` does), then **dedupe** overlaps.

### Time & risk for 500–1000 on home Wi‑Fi

| Target | Rough time (`--delay 2.5`) | Home Wi‑Fi note |
|---|---|---|
| ~500 | ~4–8 hours (spread over areas) | Doable if paced; expect some captchas |
| ~1000 | ~8–16 hours | Higher chance of soft IP blocks — split across days |

Safer plan without a proxy:
1. Day 1: `--target 200` → saves `output/restaurants_multi.csv`
2. Day 2: `--target 400` → **resumes**, skips yesterday’s places, adds until 400
3. Day 3: `--target 600` … up to 800/1000

Resume is **on by default**. Use `--fresh` only if you want to wipe and start over.

For a single overnight 800–1000 run, use a **residential proxy**.

```bash
python scrape_maps.py -q restaurants \
  --areas-file areas/mumbai.txt \
  --per-area 50 \
  --target 800 \
  --proxy "http://USER:PASS@gate.provider.com:7000" \
  --rotate-every 25 \
  --delay 2.0 \
  --area-pause 20
```


## How it works

1. Opens Chromium via Playwright  
2. Searches `https://www.google.com/maps/search/{query}+in+{location}`  
3. Scrolls the results feed and collects place URLs  
4. Opens each place and reads name / address / phone / website from the panel  

Google Maps caps a single search view around ~120 results. Use `--areas-file` for city-wide coverage past that cap.

## Professional anti-block (how Apify-scale scrapers survive)

`--delay` alone is amateur. Production scrapers combine:

1. **Residential proxies** (not datacenter) — IP looks like a home user  
2. **Sticky sessions** — one IP for one browser journey; rotate between batches  
3. **Low concurrency** — 1–3 browsers per IP, never blast Maps  
4. **Jittered delays** — random waits, not a fixed timer  
5. **Block detection + backoff** — pause / rotate IP when captcha appears  
6. **Geo match** — India search → India residential exit IP  

### Proxy usage (this scraper)

```bash
# Bright Data / Oxylabs / IPRoyal / Smartproxy style gateway:
python scrape_maps.py -q restaurants -l "Mumbai, India" -m 50 \
  --proxy "http://USER:PASS@gate.provider.com:7000" \
  --rotate-every 15 \
  --delay 2.5
```

`--rotate-every 15` closes the browser context every 15 places and opens a fresh sticky session (new IP on most residential gateways).

Providers to evaluate: Bright Data, Oxylabs, Smartproxy, IPRoyal, DecSecure. Budget roughly **$8–15 / GB** residential — Maps is heavy because it's a full browser.

### What still costs money (even without Apify)

| Layer | Why you pay |
|---|---|
| Residential proxies | Real ISP IPs Google trusts more |
| Captcha solvers (optional) | CapSolver / 2Captcha when soft-blocked |
| Servers / workers | Parallel neighborhood jobs |
| Your time | Selector maintenance when Maps UI changes |

Apify's fee is mostly these same costs + their maintenance. Building yourself replaces their markup with your ops work.

## Optional next steps

- Resume from an existing CSV (skip already-scraped place IDs)  
- Job queue + multiple workers  
- Simple web UI to kick off jobs
