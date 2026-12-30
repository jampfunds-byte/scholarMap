#!/usr/bin/env python3
"""
scholar_citation_map.py

Input : a Google Scholar page (URL or saved .html file). Supported pages:
          * an author profile      https://scholar.google.com/citations?user=XXXX
          * a single article page  https://scholar.google.com/citations?view_op=view_citation&...
          * a "Cited by" results page  https://scholar.google.com/scholar?cites=NNNN
Output: * a list of countries where institutions of authors who cite the
          work(s) are located (printed + written to CSV)
        * a list of the cities those institutions are in (CSV)
        * a PNG world map with a pin on each of those cities

Google Scholar has no API and gives no author affiliations, so the
program only takes paper titles from the Scholar page. It then looks up
the papers in OpenAlex (https://openalex.org, free and open), which lists
who cites each paper and which institution and country every author was
at.

  * Profile / article page -> the papers on the page are the CITED works.
    The program finds each one in OpenAlex and gets every work that cites it.
  * "Cited by" page        -> the papers listed ARE the CITING works.
    (Scholar shows only 10 per page; you can pass several saved pages.)
"""

from __future__ import annotations

import argparse
import csv
import difflib
import json
import os
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

OPENALEX = "https://api.openalex.org"
NE_GEOJSON_URL = ("https://raw.githubusercontent.com/nvkelso/natural-earth-vector/"
                  "master/geojson/ne_50m_admin_0_countries.geojson")
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "scholar_citation_map"
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# 1. Reading the Google Scholar page
# --------------------------------------------------------------------------

@dataclass
class ScholarPage:
    kind: str                      # "profile" | "article" | "cited_by"
    titles: list[str] = field(default_factory=list)
    author_name: str | None = None


def fetch_scholar_html(url: str) -> str:
    """Download a Scholar page. Scholar blocks bots often; when it does, the
    user should save the page from their browser and pass the .html file."""
    parsed = urlparse(url)
    # A profile shows only 20 papers by default; ask for up to 100.
    if parsed.path.startswith("/citations") and "user=" in parsed.query and "view_op" not in parsed.query:
        q = parse_qs(parsed.query)
        q.setdefault("pagesize", ["100"])
        q.setdefault("cstart", ["0"])
        url = urlunparse(parsed._replace(query=urlencode({k: v[0] for k, v in q.items()})))
    r = requests.get(url, headers={"User-Agent": BROWSER_UA, "Accept-Language": "en"}, timeout=30)
    blocked = (r.status_code in (403, 429) or "gs_captcha" in r.text
               or "unusual traffic" in r.text.lower() or "/sorry/" in r.url)
    if blocked:
        sys.exit("Google Scholar blocked the automatic download (CAPTCHA / rate limit).\n"
                 "Open the page in your browser, save it with File > Save Page As... (HTML only),\n"
                 "then run this program again with the saved .html file instead of the URL.")
    r.raise_for_status()
    return r.text


def parse_scholar_html(html: str) -> ScholarPage:
    soup = BeautifulSoup(html, "lxml")

    # Author profile: table rows of papers
    rows = soup.select("tr.gsc_a_tr")
    if rows:
        name_el = soup.select_one("#gsc_prf_in")
        titles = [a.get_text(" ", strip=True) for a in soup.select("tr.gsc_a_tr a.gsc_a_at")]
        return ScholarPage("profile", [t for t in titles if t],
                           name_el.get_text(strip=True) if name_el else None)

    # Single-article page from a profile
    t = soup.select_one("#gsc_oci_title")
    if t:
        return ScholarPage("article", [t.get_text(" ", strip=True)])

    # Search / "Cited by" results list
    results = soup.select("div.gs_ri h3.gs_rt")
    if results:
        titles = []
        for h3 in results:
            for tag in h3.select("span.gs_ctc, span.gs_ctu, span.gs_ct1, span.gs_ct2"):
                tag.decompose()          # drop "[PDF]", "[CITATION]" badges
            title = re.sub(r"^\[[A-Z]+\]\s*", "", h3.get_text(" ", strip=True))
            if title:
                titles.append(title)
        return ScholarPage("cited_by", titles)

    sys.exit("Could not recognise this Google Scholar page. Supported: an author profile, "
             "an article page or a 'Cited by' results page.")


def load_scholar_page(source: str) -> ScholarPage:
    if re.match(r"https?://", source):
        log(f"Downloading {source}")
        page = parse_scholar_html(fetch_scholar_html(source))
        if "cites=" in source:
            page.kind = "cited_by"
        return page
    return parse_scholar_html(Path(source).read_text(encoding="utf-8", errors="replace"))


# --------------------------------------------------------------------------
# 2. OpenAlex lookups
# --------------------------------------------------------------------------

class OpenAlex:
    def __init__(self, email: str | None, api_key: str | None):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "scholar-citation-map/1.0"
        self.base_params = {}
        if email:
            self.base_params["mailto"] = email
        if api_key:
            self.base_params["api_key"] = api_key

    def get(self, path: str, **params) -> dict:
        params = {**self.base_params, **params}
        for attempt in range(6):
            r = self.s.get(f"{OPENALEX}{path}", params=params, timeout=60)
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 ** attempt)
                continue
            r.raise_for_status()
            return r.json()
        r.raise_for_status()
        return {}

    def find_work(self, title: str, min_similarity: float = 0.85) -> dict | None:
        """Find the OpenAlex record whose title best matches `title`."""
        clean = re.sub(r"[^\w\s]", " ", title)
        clean = re.sub(r"\s+", " ", clean).strip()
        if not clean:
            return None
        data = self.get("/works", filter=f"title.search:{clean}", **{"per-page": 10},
                        select="id,display_name,cited_by_count,authorships,publication_year")
        best, best_score = None, 0.0
        for w in data.get("results", []):
            score = difflib.SequenceMatcher(None, norm(title), norm(w.get("display_name") or "")).ratio()
            # Tie-break on citations: the main record usually has the most.
            key = (round(score, 2), w.get("cited_by_count", 0))
            if best is None or key > (round(best_score, 2), best.get("cited_by_count", 0)):
                best, best_score = w, score
        return best if best and best_score >= min_similarity else None

    def citing_works(self, work_id: str, limit: int | None):
        """Yield every work that cites `work_id` (W-id), page by page."""
        wid = work_id.rsplit("/", 1)[-1]
        cursor, n = "*", 0
        while cursor:
            data = self.get("/works", filter=f"cites:{wid}", **{"per-page": 200}, cursor=cursor,
                            select="id,display_name,authorships")
            for w in data.get("results", []):
                yield w
                n += 1
                if limit and n >= limit:
                    return
            cursor = data.get("meta", {}).get("next_cursor")


    def institution_locations(self, inst_ids: list[str]) -> dict[str, dict]:
        """I-id -> {name, city, country_code, lat, lon}. Answers are cached on disk,
        since an institution's location rarely changes."""
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_path = CACHE_DIR / "institution_locations.json"
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cache = {}
        todo = [i for i in dict.fromkeys(inst_ids) if i not in cache]
        for start in range(0, len(todo), 50):        # OpenAlex accepts up to 50 ids per OR-filter
            batch = todo[start:start + 50]
            log(f"Looking up institution locations {start + 1}-{start + len(batch)} of {len(todo)}")
            data = self.get("/institutions", filter="openalex:" + "|".join(batch),
                            select="id,display_name,geo", **{"per-page": 50})
            for inst in data.get("results", []):
                g = inst.get("geo") or {}
                cache[short_id(inst["id"])] = {
                    "name": inst.get("display_name"), "city": g.get("city"),
                    "country_code": (g.get("country_code") or "").upper() or None,
                    "lat": g.get("latitude"), "lon": g.get("longitude")}
            for i in batch:                              # remember ids OpenAlex didn't return
                cache.setdefault(i, {})
        if todo:
            cache_path.write_text(json.dumps(cache), encoding="utf-8")
        return {i: cache.get(i, {}) for i in inst_ids}


def short_id(openalex_id: str) -> str:
    return openalex_id.rsplit("/", 1)[-1]


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


# --------------------------------------------------------------------------
# 3. Aggregate countries
# --------------------------------------------------------------------------

@dataclass
class CountryStats:
    works: set = field(default_factory=set)
    institutions: set = field(default_factory=set)


@dataclass
class Citations:
    countries: dict = field(default_factory=lambda: defaultdict(CountryStats))
    inst_works: dict = field(default_factory=lambda: defaultdict(set))   # I-id -> citing work ids
    inst_names: dict = field(default_factory=dict)                        # I-id -> name
    country_only: set = field(default_factory=set)   # countries known only without an institution

    def add_work(self, work: dict) -> None:
        for a in work.get("authorships") or []:
            insts = a.get("institutions") or []
            for inst in insts:
                cc = (inst.get("country_code") or "").upper()
                if cc:
                    self.countries[cc].works.add(work["id"])
                    if inst.get("display_name"):
                        self.countries[cc].institutions.add(inst["display_name"])
                if inst.get("id"):
                    iid = short_id(inst["id"])
                    self.inst_works[iid].add(work["id"])
                    self.inst_names[iid] = inst.get("display_name") or iid
            if not insts:   # some records give only the author's countries
                for cc in a.get("countries") or []:
                    self.countries[cc.upper()].works.add(work["id"])
                    self.country_only.add(cc.upper())


@dataclass
class City:
    name: str
    country_code: str
    lat: float
    lon: float
    works: set = field(default_factory=set)
    institutions: set = field(default_factory=set)


def group_by_city(cit: Citations, locations: dict[str, dict]) -> tuple[list[City], list[str]]:
    """One City per (city, country). Institutions in the same city share one pin,
    placed at the average of their coordinates. Returns (cities, institutions with no location)."""
    groups: dict[tuple, dict] = {}
    unlocated = []
    for iid, works in cit.inst_works.items():
        loc = locations.get(iid) or {}
        if loc.get("lat") is None or loc.get("lon") is None:
            unlocated.append(cit.inst_names.get(iid, iid))
            continue
        cc = loc.get("country_code") or "??"
        # Without a city name, the institution gets its own pin at its own coordinates.
        key = (loc["city"].strip().lower(), cc) if loc.get("city") else ("@" + iid, cc)
        g = groups.setdefault(key, {"name": loc.get("city") or loc.get("name") or iid, "cc": cc,
                                    "lats": [], "lons": [], "works": set(), "insts": set()})
        g["lats"].append(loc["lat"]); g["lons"].append(loc["lon"])
        g["works"] |= works
        g["insts"].add(loc.get("name") or cit.inst_names.get(iid, iid))
    cities = [City(g["name"], g["cc"], sum(g["lats"]) / len(g["lats"]), sum(g["lons"]) / len(g["lons"]),
                   g["works"], g["insts"]) for g in groups.values()]
    cities.sort(key=lambda c: (-len(c.works), c.country_code, c.name))
    return cities, sorted(unlocated)


# --------------------------------------------------------------------------
# 4. Map
# --------------------------------------------------------------------------

def load_world() -> dict:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = CACHE_DIR / "ne_50m_admin_0_countries.geojson"
    if not path.exists():
        log("Downloading world map outlines (one time, ~3 MB)...")
        r = requests.get(NE_GEOJSON_URL, timeout=120)
        r.raise_for_status()
        path.write_bytes(r.content)
    return json.loads(path.read_text(encoding="utf-8"))


def country_index(world: dict) -> dict[str, dict]:
    """ISO alpha-2 -> {name, lon, lat}. Prefers the main country over territories."""
    idx: dict[str, dict] = {}
    for f in world["features"]:
        p = f["properties"]
        code = p.get("ISO_A2_EH") or p.get("ISO_A2")
        if not code or code == "-99":
            continue
        is_main = p.get("ISO_A2") == code or code not in idx
        if code not in idx or is_main and idx[code].get("territory"):
            idx[code] = {"name": p.get("NAME_LONG") or p.get("NAME"),
                         "lon": p.get("LABEL_X"), "lat": p.get("LABEL_Y"),
                         "territory": p.get("ISO_A2") != code}
    return idx


def draw_map(world: dict, idx: dict, cities: list[City], countries: set[str], fallback: list[str],
             out_png: Path, title: str, pin_size: float = 15) -> None:
    """Shade `countries`, put a red pin on each city, and a grey pin at the centre of
    each country in `fallback` (countries known only without a located institution)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.collections import PatchCollection
    from matplotlib.lines import Line2D
    from matplotlib.patches import Polygon
    from matplotlib.path import Path as MPath

    fig, ax = plt.subplots(figsize=(16, 8.4), dpi=150)
    fig.patch.set_facecolor("#ffffff")
    ax.set_facecolor("#dde9f3")   # ocean

    hit, other = [], []
    for f in world["features"]:
        p = f["properties"]
        code = p.get("ISO_A2_EH") or p.get("ISO_A2")
        g = f["geometry"]
        polys = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]
        bucket = hit if code in countries else other
        for poly in polys:
            bucket.append(Polygon(poly[0], closed=True))
    ax.add_collection(PatchCollection(other, facecolor="#f4f1ea", edgecolor="#b8b3a7", linewidth=0.3))
    ax.add_collection(PatchCollection(hit, facecolor="#f7d9c4", edgecolor="#b8b3a7", linewidth=0.3))

    # Map-pin marker: round head with a point whose tip is at (0,0).
    # Matplotlib keeps (0,0) of a custom marker on the data point, so the tip marks the city.
    head = MPath.circle((0, 2.2), 1.0)
    point = MPath([(-0.86, 1.7), (0, 0), (0.86, 1.7), (-0.86, 1.7)],
                  [MPath.MOVETO, MPath.LINETO, MPath.LINETO, MPath.CLOSEPOLY])
    pin = MPath.make_compound_path(point, head)
    head_offset = 2.2 / 3.2 * 0.5 * pin_size / 72   # head centre above the tip, in inches
    dot = ax.transData + matplotlib.transforms.ScaledTranslation(0, head_offset, fig.dpi_scale_trans)

    # Northern pins first, so a pin further south is drawn over the stem of the one above it.
    pts = [(c.lon, c.lat, "city") for c in cities]
    pts += [(idx[cc]["lon"], idx[cc]["lat"], "country") for cc in fallback
            if cc in idx and idx[cc]["lon"] is not None]
    for z, (lon, lat, kind) in enumerate(sorted(pts, key=lambda t: -t[1])):
        if kind == "city":
            ax.plot(lon, lat, marker=pin, markersize=pin_size, color="#d1352b",
                    markeredgecolor="#7a1712", markeredgewidth=0.5, zorder=5 + z * 2e-4)
            ax.plot(lon, lat, marker="o", markersize=pin_size * 0.19, color="white",
                    markeredgewidth=0, zorder=5 + z * 2e-4 + 1e-4, transform=dot)
        else:
            ax.plot(lon, lat, marker=pin, markersize=pin_size, color="#9b9b9b",
                    markeredgecolor="#555555", markeredgewidth=0.5, zorder=5 + z * 2e-4)

    ax.set_xlim(-180, 180)
    ax.set_ylim(-58, 84)
    ax.set_aspect("equal")
    ax.set_xticks([]); ax.set_yticks([])
    for s in ax.spines.values():
        s.set_visible(False)
    ax.set_title(title, fontsize=15, loc="left", pad=12, color="#222")

    handles = [Line2D([], [], linestyle="none", marker=pin, markersize=11, color="#d1352b",
                      markeredgecolor="#7a1712", markeredgewidth=0.5, label="city with a citing institution")]
    if fallback:
        handles.append(Line2D([], [], linestyle="none", marker=pin, markersize=11, color="#9b9b9b",
                              markeredgecolor="#555555", label="country only, at its centre (no city known)"))
    ax.legend(handles=handles, loc="lower left", frameon=True, framealpha=0.9, fontsize=9)
    ax.text(0, -0.02, f"{len(cities)} cities in {len(countries)} countries · data: OpenAlex, Natural Earth",
            transform=ax.transAxes, fontsize=9, color="#666", va="top")
    fig.tight_layout()
    fig.savefig(out_png, bbox_inches="tight")
    plt.close(fig)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sources", nargs="+", help="Google Scholar URL(s) or saved .html file(s)")
    ap.add_argument("-o", "--out", default="citing_countries", help="output file prefix (default: citing_countries)")
    ap.add_argument("--email", default=os.environ.get("OPENALEX_EMAIL"),
                    help="your email, sent to OpenAlex for its faster 'polite pool' (optional)")
    ap.add_argument("--api-key", default=os.environ.get("OPENALEX_API_KEY"), help="OpenAlex API key (optional)")
    ap.add_argument("--max-papers", type=int, default=None, help="only use the first N papers from the page")
    ap.add_argument("--max-citations", type=int, default=None, help="max citing works fetched per paper")
    ap.add_argument("--title", default=None, help="title for the map image")
    ap.add_argument("--pin-size", type=float, default=15, help="pin size in points (default: 15)")
    args = ap.parse_args()

    pages = [load_scholar_page(s) for s in args.sources]
    kinds = {p.kind for p in pages}
    titles = [t for p in pages for t in p.titles]
    titles = list(dict.fromkeys(titles))[: args.max_papers]
    if not titles:
        sys.exit("No paper titles found on the page.")
    author = next((p.author_name for p in pages if p.author_name), None)
    log(f"Found {len(titles)} paper title(s) on a Scholar {'/'.join(sorted(kinds))} page.")

    oa = OpenAlex(args.email, args.api_key)
    cit = Citations()
    seen_citing: set[str] = set()
    unmatched: list[str] = []

    for i, title in enumerate(titles, 1):
        log(f"[{i}/{len(titles)}] {title[:90]}")
        work = oa.find_work(title)
        if not work:
            log("    not found in OpenAlex - skipped")
            unmatched.append(title)
            continue
        if "cited_by" in kinds:
            # The listed paper is itself a citing work.
            if work["id"] not in seen_citing:
                seen_citing.add(work["id"])
                cit.add_work(work)
            continue
        n = 0
        for cw in oa.citing_works(work["id"], args.max_citations):
            n += 1
            if cw["id"] in seen_citing:
                continue
            seen_citing.add(cw["id"])
            cit.add_work(cw)
        log(f"    {n} citing works")

    if not cit.countries:
        sys.exit("No countries found (no citing works with known affiliations).")

    locations = oa.institution_locations(list(cit.inst_works))
    cities, unlocated = group_by_city(cit, locations)

    world = load_world()
    idx = country_index(world)
    cname = lambda cc: idx.get(cc, {}).get("name", cc)
    rows = sorted(cit.countries.items(), key=lambda kv: (-len(kv[1].works), kv[0]))

    out_csv = Path(f"{args.out}.csv")
    with out_csv.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["country", "iso_code", "citing_works", "institutions"])
        for code, st in rows:
            w.writerow([cname(code), code, len(st.works), "; ".join(sorted(st.institutions))])

    cities_csv = Path(f"{args.out}_cities.csv")
    with cities_csv.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["city", "country", "iso_code", "latitude", "longitude", "citing_works", "institutions"])
        for c in cities:
            w.writerow([c.name, cname(c.country_code), c.country_code, round(c.lat, 4), round(c.lon, 4),
                        len(c.works), "; ".join(sorted(c.institutions))])

    print(f"\nCountries of institutions of citing authors ({len(rows)}), "
          f"from {len(seen_citing)} citing works:\n")
    for code, st in rows:
        print(f"  {cname(code):<40} {code}  {len(st.works):>6} works")

    print(f"\nCities ({len(cities)}):\n")
    for c in cities:
        print(f"  {c.name + ', ' + c.country_code:<40} {len(c.works):>6} works  ({len(c.institutions)} institutions)")

    # Countries with no city pin (author listed with a country only, or institution without
    # coordinates) get a grey pin at the country centre so they are still on the map.
    city_countries = {c.country_code for c in cities}
    fallback = sorted(cc for cc in cit.countries if cc not in city_countries)
    if unlocated:
        log(f"\n{len(unlocated)} institution(s) without a location in OpenAlex (not pinned by city): "
            + "; ".join(unlocated[:15]) + (" ..." if len(unlocated) > 15 else ""))
    missing = [c for c in fallback if c not in idx]
    if missing:
        log(f"\nNo map position for: {', '.join(missing)} (listed but not pinned)")
    if unmatched:
        log(f"\n{len(unmatched)} title(s) not found in OpenAlex:")
        for t in unmatched:
            log(f"  - {t}")

    out_png = Path(f"{args.out}.png")
    map_title = args.title or ("Cities of institutions citing " + (author if author else "this work"))
    draw_map(world, idx, cities, set(cit.countries), fallback, out_png, map_title, args.pin_size)
    print(f"\nWrote {out_csv}, {cities_csv} and {out_png}")

if __name__ == "__main__":
    main()
