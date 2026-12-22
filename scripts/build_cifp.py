#!/usr/bin/env python3
"""Build per-airport approach data for index.html from the FAA CIFP (ARINC 424).

The FAA publishes the Coded Instrument Flight Procedures every 28 days at
https://aeronav.faa.gov/Upload_313-d/cifp/CIFP_YYMMDD.zip. This script reads
the FAACIFP18 file in that zip and writes:

  data/cifp/index.json        list of airports that have approaches or SIDs:
                              [ident, name, approach count, SID count]
  data/cifp/apt/<IDENT>.json  one file per airport: runways, localizers,
                              approaches and SIDs (legs as coded) and every fix
                              those legs reference, with lat/lon resolved.
  data/cifp/airways.json      enroute airways: fixes in order with the coded
                              minimum altitude of each segment.

The browser turns legs into a 3D path (see buildCifpPath in index.html), so
this script only extracts and resolves; it does not do geometry.

Usage:
  python scripts/build_cifp.py                  # download the current cycle
  python scripts/build_cifp.py --zip CIFP.zip   # use a local zip
  python scripts/build_cifp.py --file FAACIFP18 # use an extracted file
"""

import argparse
import datetime as dt
import io
import json
import re
import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

CIFP_DIR_URL = "https://aeronav.faa.gov/Upload_313-d/cifp/"
OUT_DIR = Path("data/cifp")

# Approach route types (ARINC 424 5.7, col 20) -> chart-style name prefix.
ROUTE_TYPE_NAMES = {
    "B": "LOC/DME BC",
    "D": "VOR/DME",
    "F": "FMS",
    "G": "IGS",
    "H": "RNAV (RNP)",
    "I": "ILS",
    "J": "GLS",
    "L": "LOC",
    "N": "NDB",
    "P": "GPS",
    "Q": "NDB/DME",
    "R": "RNAV (GPS)",
    "S": "VOR",  # VOR with DME required? FAA codes many plain VOR apps as S
    "T": "TACAN",
    "U": "SDF",
    "V": "VOR",
    "W": "MLS",
    "X": "LDA",
}


def col(line, a, b):
    """1-based inclusive column slice, as written in the ARINC 424 spec."""
    return line[a - 1:b]


def parse_lat(s):
    # N42124475 -> N 42 deg 12 min 44.75 sec
    if not s.strip() or s[0] not in "NS":
        return None
    v = int(s[1:3]) + int(s[3:5]) / 60 + int(s[5:9]) / 360000
    return round(-v if s[0] == "S" else v, 7)


def parse_lon(s):
    if not s.strip() or s[0] not in "EW":
        return None
    v = int(s[1:4]) + int(s[4:6]) / 60 + int(s[6:10]) / 360000
    return round(-v if s[0] == "W" else v, 7)


def parse_magvar(s):
    # W0070 -> -7.0 (west negative), E0040 -> 4.0
    s = s.strip()
    if len(s) != 5 or s[0] not in "EWT":
        return None
    if s[0] == "T":
        return 0.0
    v = int(s[1:]) / 10
    return -v if s[0] == "W" else v


def parse_int(s):
    s = s.strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def parse_alt(s):
    s = s.strip()
    if not s:
        return None
    if s.startswith("FL"):
        n = parse_int(s[2:])
        return n * 100 if n is not None else None
    return parse_int(s)


def parse_tenths(s):
    n = parse_int(s)
    return None if n is None else n / 10


def is_primary(line, cont_col):
    return line[cont_col - 1] in "01"


class Cifp:
    def __init__(self, lines):
        self.airports = {}      # ident -> airport ref record
        self.runways = {}       # (apt, RWxx) -> dict
        self.locs = {}          # (apt, ident) -> dict
        self.term_wpts = {}     # (apt, ident, icao) -> (lat, lon)
        self.term_ndbs = {}     # (apt, ident, icao) -> (lat, lon)
        self.enrt_wpts = {}     # (ident, icao) -> (lat, lon)
        self.vhf = {}           # (ident, icao) -> (lat, lon)
        self.ndb = {}           # (ident, icao) -> (lat, lon)
        self.procs = {}         # apt -> list of raw PF lines
        self.sids = {}          # apt -> list of raw PD lines
        self.airways = {}       # (area, route) -> list of raw ER lines
        self.cycle = None
        for line in lines:
            if line.startswith("HDR01"):
                # e.g. "HDR01FAACIFP18      001P013203974092612  05-NOV-2026..." -> 2612
                m = re.search(r"(\d{4})\s+\d{2}-[A-Z]{3}-\d{4}", line)
                if m:
                    self.cycle = m.group(1)
                continue
            if len(line) < 132 or line[0] != "S":
                continue
            self._ingest(line)

    def _ingest(self, l):
        sec = l[4]
        if sec == "P":
            apt = col(l, 7, 10).strip()
            sub6 = l[5]
            if sub6 == "N":  # terminal NDB
                if is_primary(l, 22):
                    self.term_ndbs[(apt, col(l, 14, 17).strip(), col(l, 20, 21))] = (
                        parse_lat(col(l, 33, 41)), parse_lon(col(l, 42, 51)))
                return
            sub = l[12]
            if sub == "A" and is_primary(l, 22):
                self.airports[apt] = {
                    "id": apt,
                    "name": col(l, 94, 123).strip(),
                    "lat": parse_lat(col(l, 33, 41)),
                    "lon": parse_lon(col(l, 42, 51)),
                    "magVar": parse_magvar(col(l, 52, 56)),
                    "elevFt": parse_int(col(l, 57, 61)),
                }
            elif sub == "G" and is_primary(l, 22):
                rw = col(l, 14, 18).strip()
                brg = parse_int(col(l, 28, 31))
                self.runways[(apt, rw)] = {
                    "lat": parse_lat(col(l, 33, 41)),
                    "lon": parse_lon(col(l, 42, 51)),
                    "lengthFt": parse_int(col(l, 23, 27)),
                    "magBrg": None if brg is None else brg / 10,
                    "thrElevFt": parse_int(col(l, 67, 71)),
                    "dispThrFt": parse_int(col(l, 72, 75)),
                    "tchFt": parse_int(col(l, 76, 77)),
                    "widthFt": parse_int(col(l, 78, 80)),
                    "loc": col(l, 82, 85).strip() or None,
                }
            elif sub == "I" and is_primary(l, 22):
                ident = col(l, 14, 17).strip()
                brg = parse_int(col(l, 52, 55))
                gs = parse_int(col(l, 88, 90))
                self.locs[(apt, ident)] = {
                    "rwy": col(l, 28, 32).strip(),
                    "lat": parse_lat(col(l, 33, 41)),
                    "lon": parse_lon(col(l, 42, 51)),
                    "magBrg": None if brg is None else brg / 10,
                    "gsLat": parse_lat(col(l, 56, 64)),
                    "gsLon": parse_lon(col(l, 65, 74)),
                    "gsAngle": None if not gs else gs / 100,
                    "gsTchFt": parse_int(col(l, 96, 97)),
                }
            elif sub == "C" and is_primary(l, 22):
                self.term_wpts[(apt, col(l, 14, 18).strip(), col(l, 20, 21))] = (
                    parse_lat(col(l, 33, 41)), parse_lon(col(l, 42, 51)))
            elif sub == "F" and is_primary(l, 39):
                self.procs.setdefault(apt, []).append(l)
            elif sub == "D" and is_primary(l, 39):
                self.sids.setdefault(apt, []).append(l)
        elif sec == "E" and l[5] == "R" and is_primary(l, 39):
            self.airways.setdefault((col(l, 2, 4), col(l, 14, 18).strip()), []).append(l)
        elif sec == "E" and l[5] == "A" and is_primary(l, 22):
            self.enrt_wpts[(col(l, 14, 18).strip(), col(l, 20, 21))] = (
                parse_lat(col(l, 33, 41)), parse_lon(col(l, 42, 51)))
        elif sec == "D" and is_primary(l, 22):
            ident = col(l, 14, 17).strip()
            icao = col(l, 20, 21)
            if l[5] == "B":
                self.ndb[(ident, icao)] = (parse_lat(col(l, 33, 41)), parse_lon(col(l, 42, 51)))
            elif l[5] == " ":
                lat, lon = parse_lat(col(l, 33, 41)), parse_lon(col(l, 42, 51))
                if lat is None:  # DME-only: use DME position
                    lat, lon = parse_lat(col(l, 56, 64)), parse_lon(col(l, 65, 74))
                self.vhf[(ident, icao)] = (lat, lon)

    def resolve(self, apt, ident, icao, sec):
        """Find a fix referenced from a procedure leg. Returns (lat, lon, kind) or None."""
        ident = ident.strip()
        if not ident:
            return None
        if sec == "PC":
            p = self.term_wpts.get((apt, ident, icao))
            return p and (*p, "wpt")
        if sec == "EA":
            p = self.enrt_wpts.get((ident, icao))
            return p and (*p, "wpt")
        if sec == "PG":
            r = self.runways.get((apt, ident))
            return r and (r["lat"], r["lon"], "rwy")
        if sec == "PI":
            loc = self.locs.get((apt, ident))
            return loc and (loc["lat"], loc["lon"], "loc")
        if sec == "PN":
            p = self.term_ndbs.get((apt, ident, icao))
            return p and (*p, "ndb")
        if sec == "D ":
            p = self.vhf.get((ident, icao))
            return p and (*p, "vor")
        if sec == "DB":
            p = self.ndb.get((ident, icao))
            return p and (*p, "ndb")
        return None


def approach_name(ident, route_type):
    """Best-effort chart-style title, e.g. I21L -> ILS RWY 21L, R04LY -> RNAV (GPS) Y RWY 04L.

    GUESS: CIFP has no chart title, so this is reconstructed from the ident.
    The FAA chart may combine types (e.g. "ILS OR LOC RWY 21L") or differ.
    """
    kind = ROUTE_TYPE_NAMES.get(route_type, route_type)
    body = ident[1:]
    m = re.match(r"^(\d{2}[LRCT]?)(?:-?([A-Z]))?$", body)
    if m:
        rwy, suffix = m.groups()
        return f"{kind}{' ' + suffix if suffix else ''} RWY {rwy}"
    # Circling-only approaches: e.g. VOR-A coded as "VDM-A" or "R-A"
    m = re.match(r"^[A-Z]*-?([A-Z])$", body)
    if m:
        return f"{kind}-{m.group(1)}"
    return f"{kind} {body}".strip()


def build_leg(c, apt, l, fixes):
    leg = {"pt": col(l, 48, 49).strip()}

    def add_fix(ident, icao, sec):
        ident = ident.strip()
        if not ident:
            return None
        r = c.resolve(apt, ident, icao, sec)
        if not r or r[0] is None:
            return None
        key = ident
        if key in fixes and (fixes[key][0], fixes[key][1]) != (r[0], r[1]):
            key = f"{ident}@{icao.strip() or sec.strip()}"
        fixes[key] = [r[0], r[1], r[2]]
        return key

    fix = add_fix(col(l, 30, 34), col(l, 35, 36), col(l, 37, 38))
    if fix:
        leg["fix"] = fix
    desc = col(l, 40, 43)
    if desc.strip():
        leg["desc"] = desc
    turn = l[43].strip()
    if turn:
        leg["turn"] = turn
    nav = add_fix(col(l, 51, 54), col(l, 55, 56), col(l, 79, 80))
    if nav:
        leg["nav"] = nav
    arc = parse_int(col(l, 57, 62))
    if arc:
        leg["arcNm"] = arc / 1000
    theta = parse_tenths(col(l, 63, 66))
    if theta is not None:
        leg["theta"] = theta
    rho = parse_tenths(col(l, 67, 70))
    if rho is not None:
        leg["rho"] = rho
    crs = col(l, 71, 74)
    if crs.strip():
        if crs.endswith("T"):
            leg["crsTrue"] = parse_int(crs[:3])
        else:
            leg["crs"] = parse_tenths(crs)
    d = col(l, 75, 78)
    if d.strip():
        if d.startswith("T"):
            leg["timeMin"] = parse_tenths(d[1:])
        else:
            leg["distNm"] = parse_tenths(d)
    alt_desc = l[82].strip()
    a1, a2 = parse_alt(col(l, 85, 89)), parse_alt(col(l, 90, 94))
    if a1 is not None or a2 is not None:
        leg["altDesc"] = alt_desc or "@"
        if a1 is not None:
            leg["alt1"] = a1
        if a2 is not None:
            leg["alt2"] = a2
    va = parse_int(col(l, 103, 106))
    if va:
        leg["vAngle"] = va / 100
    ctr = add_fix(col(l, 107, 111), col(l, 113, 114), col(l, 115, 116)) if leg["pt"] == "RF" else None
    if ctr:
        leg["center"] = ctr
    spd = parse_int(col(l, 100, 102))
    if spd:
        leg["speedKt"] = spd
    return leg


# SID route types (ARINC 424 5.7, col 20) -> part of the departure.
SID_PARTS = {
    "1": "runway", "4": "runway", "F": "runway", "T": "runway",
    "2": "common", "5": "common", "M": "common",
    "3": "enroute", "6": "enroute", "S": "enroute", "V": "enroute",
}


def build_sids(c, apt, fixes):
    """SIDs as {ident: {id, runway: {RWxx: legs}, common: {name: legs}, enroute: {name: legs}}}."""
    sids = {}
    for l in c.sids.get(apt, []):
        part = SID_PARTS.get(l[19])
        if not part:
            continue  # type 0: engine-out SID
        ident = col(l, 14, 19).strip()
        sid = sids.setdefault(ident, {"id": ident, "runway": {}, "common": {}, "enroute": {}})
        trans = col(l, 21, 25).strip() or "ALL"
        sid[part].setdefault(trans, []).append(build_leg(c, apt, l, fixes))
    return dict(sorted(sids.items()))


def build_airways(c):
    """All airways as runs of [point key, MEA, MEA opposite direction, MAA].

    Altitudes belong to the segment that starts at that point. A run ends where
    the coded route is discontinuous. Names reused outside the lower 48 (PAC,
    CAN, ...) get the area as a suffix, e.g. "V12 PAC".
    """
    points = {}
    airways = {}
    for (area, route), lines in sorted(c.airways.items()):
        name = route if (("USA", route) == (area, route) or ("USA", route) not in c.airways) else f"{route} {area}"
        if name in airways:
            name = f"{route} {area}"
        runs, run = [], []
        for l in sorted(lines, key=lambda x: col(x, 26, 29)):
            ident, icao = col(l, 30, 34).strip(), col(l, 35, 36)
            p = c.resolve("", ident, icao, col(l, 37, 38))
            if not p or p[0] is None:
                if len(run) > 1:
                    runs.append(run)
                run = []
                continue
            key = f"{ident}.{icao}.{p[2][0]}"
            points[key] = [round(p[0], 5), round(p[1], 5)]
            run.append([key, parse_alt(col(l, 84, 88)), parse_alt(col(l, 89, 93)), parse_alt(col(l, 94, 98))])
            if l[40] == "E":  # waypoint description: end of a continuous segment
                if len(run) > 1:
                    runs.append(run)
                run = []
        if len(run) > 1:
            runs.append(run)
        if runs:
            airways[name] = runs
    return {"points": points, "airways": airways}


def build_airport(c, apt):
    ref = c.airports.get(apt)
    if not ref or ref["lat"] is None:
        return None
    fixes = {}
    approaches = {}
    for l in c.procs.get(apt, []):
        ident = col(l, 14, 19).strip()
        rtype = l[19]
        trans = col(l, 21, 25).strip()
        ap = approaches.setdefault(ident, {"id": ident, "transitions": {}, "final": [], "missed": []})
        leg = build_leg(c, apt, l, fixes)
        if rtype == "A":
            ap["transitions"].setdefault(trans or "(none)", []).append(leg)
            continue
        ap["type"] = rtype
        if rtype in ROUTE_TYPE_NAMES or "name" not in ap:
            ap["name"] = approach_name(ident, rtype)
        # First missed approach leg has 'M' in waypoint description col 42.
        desc = col(l, 40, 43)
        if ap["missed"] or desc[2] == "M":
            ap["missed"].append(leg)
        else:
            ap["final"].append(leg)
    # Drop approaches that have only transitions (should not happen).
    approaches = {k: v for k, v in approaches.items() if v["final"]}
    sids = build_sids(c, apt, fixes)
    if not approaches and not sids:
        return None
    for ap in approaches.values():
        rw = re.match(r"^[A-Z](\d{2}[LRCT]?)", ap["id"])
        ap["runway"] = f"RW{rw.group(1)}" if rw else None
    runways = {rw: r for (a, rw), r in c.runways.items() if a == apt}
    locs = {i: loc for (a, i), loc in c.locs.items() if a == apt}
    return {
        **ref,
        "runways": runways,
        "localizers": locs,
        "fixes": fixes,
        "approaches": dict(sorted(approaches.items())),
        "sids": sids,
    }


def find_current_zip_url(today=None):
    today = today or dt.date.today()
    req = urllib.request.Request(CIFP_DIR_URL, headers={"User-Agent": "ifr-cifp-builder"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        html = resp.read().decode("utf-8", "ignore")
    best = None
    for name in set(re.findall(r"CIFP_(\d{6})\.zip", html)):
        eff = dt.datetime.strptime(name, "%y%m%d").date()
        if eff <= today and (best is None or eff > best):
            best = eff
    if not best:
        raise RuntimeError("No current CIFP_YYMMDD.zip found at " + CIFP_DIR_URL)
    return f"{CIFP_DIR_URL}CIFP_{best:%y%m%d}.zip", best


def read_lines(args):
    if args.file:
        return Path(args.file).read_text(encoding="latin-1").splitlines(), None
    if args.zip:
        data = Path(args.zip).read_bytes()
        m = re.search(r"CIFP_(\d{6})", Path(args.zip).name)
        eff = dt.datetime.strptime(m.group(1), "%y%m%d").date() if m else None
    else:
        url, eff = find_current_zip_url()
        print(f"Downloading {url}", file=sys.stderr)
        req = urllib.request.Request(url, headers={"User-Agent": "ifr-cifp-builder"})
        with urllib.request.urlopen(req, timeout=300) as resp:
            data = resp.read()
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        name = next(n for n in z.namelist() if n.upper().endswith("FAACIFP18"))
        return z.read(name).decode("latin-1").splitlines(), eff


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--zip")
    p.add_argument("--file")
    p.add_argument("--out", default=str(OUT_DIR))
    p.add_argument("--airports", help="comma-separated idents to build (default: all)")
    args = p.parse_args()

    lines, eff = read_lines(args)
    c = Cifp(lines)
    out = Path(args.out)
    apt_dir = out / "apt"
    if apt_dir.exists() and not args.airports:
        shutil.rmtree(apt_dir)
    apt_dir.mkdir(parents=True, exist_ok=True)

    wanted = sorted(set(c.procs) | set(c.sids)) if not args.airports else [a.strip().upper() for a in args.airports.split(",")]
    index = []
    for apt in wanted:
        data = build_airport(c, apt)
        if not data:
            continue
        (apt_dir / f"{apt}.json").write_text(json.dumps(data, separators=(",", ":")))
        index.append([apt, data["name"], len(data["approaches"]), len(data["sids"])])

    meta = {
        "source": "FAA CIFP (FAACIFP18)",
        "cycle": c.cycle,
        "effective": eff.isoformat() if eff else None,
        "airports": index,
    }
    (out / "index.json").write_text(json.dumps(meta, separators=(",", ":")))
    airways = {"cycle": c.cycle, **build_airways(c)}
    (out / "airways.json").write_text(json.dumps(airways, separators=(",", ":")))
    print(f"Wrote {len(airways['airways'])} airways", file=sys.stderr)
    print(f"Wrote {len(index)} airports to {out}", file=sys.stderr)


if __name__ == "__main__":
    main()
