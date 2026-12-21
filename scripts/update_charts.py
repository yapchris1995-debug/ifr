import json
import xml.etree.ElementTree as ET
import urllib.request
from pathlib import Path

# Official FAA d-TPP Metafile XML URL (updated every 28 days)
METAFILE_URL = "https://aeronav.faa.gov/d-tpp/current/xml_data/d-TPP_Metafile.xml"
OUTPUT_PATH = Path("charts.json")

def main():
    print(f"Downloading {METAFILE_URL} ...")
    req = urllib.request.Request(METAFILE_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        xml_bytes = resp.read()

    root = ET.fromstring(xml_bytes)
    cycle = root.attrib.get("cycle", "")
    base_url = f"https://aeronav.faa.gov/d-tpp/{cycle}/" if cycle else "https://aeronav.faa.gov/d-tpp/current/"

    charts_by_apt = {}
    for airport in root.iter("airport_name"):
        apt_id = (airport.attrib.get("apt_ident") or "").strip().upper()
        if not apt_id:
            continue
        records = []
        for rec in airport.findall("record"):
            chart_code = (rec.findtext("chart_code") or "").strip()
            chart_name = (rec.findtext("chart_name") or "").strip()
            pdf_name = (rec.findtext("pdf_name") or "").strip()
            if not pdf_name:
                continue
            records.append({
                "faa_ident": apt_id,
                "chart_code": chart_code,
                "chart_name": chart_name,
                "pdf_path": base_url + pdf_name
            })
        if records:
            charts_by_apt[apt_id] = records

    OUTPUT_PATH.write_text(json.dumps(charts_by_apt, separators=(",", ":")), encoding="utf-8")
    print(f"Wrote {len(charts_by_apt)} airports (cycle {cycle}) to {OUTPUT_PATH}")

if __name__ == "__main__":
    main()
