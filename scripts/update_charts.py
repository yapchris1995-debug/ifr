"""Build charts.json from the FAA d-TPP Metafile for the current AIRAC cycle.

The FAA d-TPP web page no longer exposes a stable link to the Metafile, so the
cycle is computed from the 28-day AIRAC schedule and the Metafile is fetched
straight from aeronav.faa.gov. Scraping the FAA page is kept only as a last
resort fallback.
"""

import datetime as dt
import json
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

AERONAV_BASE = "https://aeronav.faa.gov/d-tpp"
DTPP_PAGE_URL = "https://www.faa.gov/air_traffic/flight_info/aeronav/digital_products/dtpp/"
METAFILE_NAMES = ("d-tpp_Metafile.xml", "d-TPP_Metafile.xml")
OUTPUT_PATH = Path("charts.json")
USER_AGENT = "Mozilla/5.0 (compatible; ifr-chart-index/1.0)"

# AIRAC cycle 2001 became effective on 2020-01-02; every cycle lasts 28 days.
AIRAC_EPOCH = dt.date(2020, 1, 2)
AIRAC_DAYS = 28


def airac_effective_date(on: dt.date) -> dt.date:
    """Effective date of the AIRAC cycle in force on the given day."""
    steps = (on - AIRAC_EPOCH).days // AIRAC_DAYS
    return AIRAC_EPOCH + dt.timedelta(days=steps * AIRAC_DAYS)


def airac_ident(effective: dt.date) -> str:
    """YYNN ident, where NN counts the cycles that start in that calendar year."""
    first = effective
    while (first - dt.timedelta(days=AIRAC_DAYS)).year == effective.year:
        first -= dt.timedelta(days=AIRAC_DAYS)
    number = (effective - first).days // AIRAC_DAYS + 1
    return f"{effective.year % 100:02d}{number:02d}"


def candidate_cycles(today: dt.date):
    """Current cycle first, then the previous one in case the new one isn't posted yet."""
    current = airac_effective_date(today)
    for eff in (current, current - dt.timedelta(days=AIRAC_DAYS)):
        yield airac_ident(eff)


def http_get(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def scrape_metafile_url():
    """Fallback: look for any Metafile link on the FAA d-TPP product page."""
    try:
        html = http_get(DTPP_PAGE_URL, timeout=30).decode("utf-8", errors="ignore")
    except (urllib.error.URLError, TimeoutError) as exc:
        print(f"  FAA page fallback failed: {exc}")
        return None
    match = re.search(
        r"https?://aeronav\.faa\.gov/d-tpp/\d{4}/xml_data/d-tpp_Metafile\.xml",
        html,
        re.IGNORECASE,
    )
    return match.group(0) if match else None


def download_metafile(today: dt.date):
    for cycle in candidate_cycles(today):
        for name in METAFILE_NAMES:
            url = f"{AERONAV_BASE}/{cycle}/xml_data/{name}"
            print(f"Trying {url}")
            try:
                return url, http_get(url)
            except urllib.error.HTTPError as exc:
                print(f"  HTTP {exc.code}")
            except (urllib.error.URLError, TimeoutError) as exc:
                print(f"  {exc}")

    url = scrape_metafile_url()
    if url:
        print(f"Trying scraped link {url}")
        return url, http_get(url)

    raise RuntimeError("Could not download the d-TPP Metafile for the current or previous AIRAC cycle.")


def build_index(xml_bytes: bytes, fallback_cycle: str):
    root = ET.fromstring(xml_bytes)
    cycle = (root.attrib.get("cycle") or fallback_cycle).strip()

    airports = {}
    icao = {}
    for airport in root.iter("airport_name"):
        apt_id = (airport.attrib.get("apt_ident") or "").strip().upper()
        if not apt_id:
            continue
        records = []
        for rec in airport.findall("record"):
            # useraction "D" marks a chart deleted this cycle; its PDF is gone.
            if (rec.findtext("useraction") or "").strip().upper() == "D":
                continue
            pdf_name = (rec.findtext("pdf_name") or "").strip()
            if not pdf_name:
                continue
            row = [
                (rec.findtext("chart_code") or "").strip(),
                (rec.findtext("chart_name") or "").strip(),
                pdf_name,
            ]
            # Departures carry their computer code (e.g. "BARII3.BARII"), whose
            # first part is the SID ident used in the CIFP.
            if row[0] in ("DP", "ODP"):
                row.append((rec.findtext("faanfd18") or "").strip())
            records.append(row)
        if not records:
            continue
        airports[apt_id] = records
        icao_id = (airport.attrib.get("icao_ident") or "").strip().upper()
        if icao_id and icao_id != apt_id:
            icao[icao_id] = apt_id

    return {
        "cycle": cycle,
        "from_date": root.attrib.get("from_edate", ""),
        "to_date": root.attrib.get("to_edate", ""),
        "base_url": f"{AERONAV_BASE}/{cycle}/",
        "fields": ["chart_code", "chart_name", "pdf_name", "computer_code (DP/ODP only)"],
        "icao": icao,
        "airports": airports,
    }


def main():
    today = dt.datetime.now(dt.timezone.utc).date()
    url, xml_bytes = download_metafile(today)
    cycle_from_url = re.search(r"/d-tpp/(\d{4})/", url)
    index = build_index(xml_bytes, cycle_from_url.group(1) if cycle_from_url else "")

    if len(index["airports"]) < 100:
        raise RuntimeError(f"Metafile parsed to only {len(index['airports'])} airports; refusing to overwrite charts.json.")

    OUTPUT_PATH.write_text(json.dumps(index, separators=(",", ":")), encoding="utf-8")
    total = sum(len(v) for v in index["airports"].values())
    print(f"Wrote {len(index['airports'])} airports, {total} charts (cycle {index['cycle']}) to {OUTPUT_PATH}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # surface a clear message in the Actions log
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
