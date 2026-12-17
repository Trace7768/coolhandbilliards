"""Convert NAPA printable schedules into data/sessions.json.

Usage (from the repo root):
    python tools/napa_import.py monday-singles=14360 tuesday-etown-metro=14269 wednesday-bardstown=14465

Each argument is <division key>=<NAPA division ID>. The key is our permanent
name for that league night; teams in players/teams.json point at it. Each new
session, keep the key and change only the number.

Reads https://paper.poolshooters.com/print_schedule_web.php?did=<ID> for each
division and rewrites data/sessions.json with all of them, in the order given.

    python tools/napa_import.py --refresh

re-reads the divisions already in data/sessions.json (picks up new scores and
schedule changes). Used by the scheduled GitHub workflow.

The file is only rewritten when something actually changed.
"""

import html
import json
import re
import sys
import time
import urllib.request
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

# NAPA moved from playpool.io to poolshooters.com (Dec 2026). The old paper.playpool.io
# addresses forward to plain http://, which phones refuse from a link: use the new
# https address directly. SOURCE is also the "NAPA division page" link on team pages.
SOURCE = "https://paper.poolshooters.com/print_schedule_web.php?did={}"
SCRATCH = "https://paper.poolshooters.com/scratch.php?division={}&mastersDivision=N&mastersRace="
OUT = Path(__file__).resolve().parent.parent / "data" / "sessions.json"
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
HEADER_BG = {"#dddddd", "#eeeeee", "dddddd", "eeeeee"}


class RowParser(HTMLParser):
    """Collects every table row as a list of (tag, attrs, text) cells, plus H5 lines."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self.h5 = [], []
        self._row = None
        self._cell = None
        self._in_h5 = False
        self._h5_text = ""

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = [tag, dict(attrs), ""]
        elif tag == "br" and self._cell is not None:
            self._cell[2] += "\n"
        elif tag == "h5":
            self._in_h5, self._h5_text = True, ""

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            self._row.append(tuple(self._cell))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None
        elif tag == "h5":
            self._in_h5 = False
            self.h5.append(" ".join(self._h5_text.split()))

    def handle_data(self, data):
        if self._cell is not None:
            self._cell[2] += data
        if self._in_h5:
            self._h5_text += data


def clean(text):
    return " ".join(html.unescape(text).split())


def parse_date(text):
    m = re.search(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),\s*(\d{4})", text)
    return date(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2))).isoformat()


def fetch(url, tries=3, fatal=True):
    """NAPA's site occasionally refuses or drops a request; wait and retry.
    With fatal=False, return None instead of stopping when it never works."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (coolhandbilliards.com schedule sync)"})
    for attempt in range(1, tries + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                page = r.read().decode("utf-8", errors="replace")
        except Exception as e:
            if attempt == tries:
                if not fatal:
                    print(f"{url}: failed after {tries} tries ({e}); skipping")
                    return None
                sys.exit(f"{url}: failed after {tries} tries ({e})")
            print(f"{url}: {e}; retrying in {20 * attempt}s")
            time.sleep(20 * attempt)
            continue
        # Since Dec 2026 NAPA sometimes answers automated reads with a
        # "VERIFY THAT YOU ARE HUMAN" page instead of the schedule. Retrying
        # doesn't help, so stop now (nothing is changed) with a clear message.
        if "VERIFY THAT YOU ARE HUMAN" in page.upper():
            sys.exit(f"{url}: NAPA showed its 'verify that you are human' page "
                     "instead of the schedule. Nothing updated. NAPA needs to allow "
                     "automated reads for this to work again.")
        return page


class UnreadablePage(Exception):
    """NAPA answered, but not with a schedule we can read (error or holding page)."""


def parse_division(key, did):
    page = fetch(SOURCE.format(did))
    p = RowParser()
    p.feed(page)

    title = next((h for h in p.h5 if re.match(r"^\w+day\s+\"", h)), "")
    tm = re.match(r'^(\w+day)\s+"([^"]+)"\s+(.*?)\s*League$', title)
    if not tm:
        raise UnreadablePage(f"{did}: could not read the division title (got {title!r})")
    night, name, fmt = tm.groups()

    weeks, week = [], None
    for row in p.rows:
        first_tag, attrs, text = row[0]
        if first_tag == "th":
            wm = re.search(r"Week:\s*(\d+)", text)
            if wm:
                week = {"week": int(wm.group(1)), "date": parse_date(text), "notes": [], "matches": []}
                weeks.append(week)
            elif week and attrs.get("bgcolor", "").lower() not in HEADER_BG and clean(text):
                week["notes"].append(clean(text).capitalize())
            continue
        if week is None or len(row) < 5:
            continue
        home, status, away, venue_cell, score_cell = (c[2] for c in row[:5])
        venue_lines = [clean(v) for v in venue_cell.split("\n") if clean(v)]
        match = {"home": clean(home), "away": clean(away),
                 "venue": venue_lines[0] if venue_lines else ""}
        tbl = next((re.sub(r"(?i)^table\s*", "", v) for v in venue_lines[1:] if v.lower().startswith("table")), None)
        if tbl:
            match["table"] = tbl
        sm = re.fullmatch(r"(\d+)\s*-\s*(\d+)", clean(score_cell))
        if "PLAYED" in status.upper() and sm:
            match["score"] = [int(sm.group(1)), int(sm.group(2))]
        week["matches"].append(match)

    for w in weeks:
        if not w["notes"]:
            del w["notes"]

    if not weeks:
        raise UnreadablePage(f"{did}: no weeks found on the NAPA page")
    venues = sorted({m["venue"] for w in weeks for m in w["matches"] if m["venue"]})
    return {
        "id": key,
        "name": name,
        "night": night,
        "format": fmt,
        "napa_division_id": str(did),
        "start": weeks[0]["date"],
        "end": weeks[-1]["date"],
        "venues": venues,
        "source": SOURCE.format(did),
        "weeks": weeks,
    }


def parse_scratch(did):
    """NAPA's weekly scratch sheet: official standings and player averages.

    Returns {"standings": ..., "leaders": ...} (either may be missing while a
    new session has no results), or None if the sheet couldn't be read.
      standings = {"round": N, "rows": [{"place", "name", "points"}]}
      leaders   = {"min_matches": N, "rows": [{"name", "gender", "matches", "avg"}]}
    Standings are NAPA's, not summed from match scores: singles divisions
    record makeups in ways that make summed scores disagree with NAPA.
    NAPA lists the top players by average (about 20), in order.
    """
    page = fetch(SCRATCH.format(did), fatal=False)
    if page is None:
        return None
    p = RowParser()
    p.feed(page)
    text = clean(re.sub(r"<[^>]+>", " ", page))
    out = {}

    rows, started = [], False
    for row in p.rows:
        cells = [clean(c[2]) for c in row]
        if not started:
            started = any("CURRENT STANDINGS" in c.upper() for c in cells)
            continue
        if len(cells) == 3 and cells[0].isdigit() and re.fullmatch(r"-?\d+", cells[2]):
            rows.append({"place": int(cells[0]), "name": cells[1], "points": int(cells[2])})
        elif rows or (cells and cells[0].upper() != "PLACE"):
            break
    if rows:
        rm = re.search(r"Matches from:.*?Round:\s*(\d+)", text)
        out["standings"] = {"round": int(rm.group(1)) if rm else None, "rows": rows}

    # Player rows: "Name (handicaps) M|F", AP, MP, FF20, FF14, ADJ AP, ADJ MP, AVG.
    # A bracketed ADJ MP ("[ 3 ]") means under the division's minimum.
    leaders = []
    for row in p.rows:
        cells = [clean(c[2]) for c in row]
        if len(cells) != 8 or not re.fullmatch(r"\d+\.\d+", cells[7]):
            continue
        nm = re.match(r"^(.*?)\s*\(.*\)\s*([MF])?$", cells[0])
        mp = re.search(r"\d+", cells[6])
        if not (nm and mp):
            continue
        leaders.append({"name": nm.group(1), "gender": nm.group(2) or "",
                        "matches": int(mp.group()), "avg": float(cells[7])})
    if leaders:
        mm = re.search(r"MINIMUM MATCHES REQUIRED:\s*(\d+)", text)
        out["leaders"] = {"min_matches": int(mm.group(1)) if mm else None, "rows": leaders}
    return out


def read_division(key, did, previous, tries=3):
    """parse_division, retrying when NAPA serves a page we can't read.

    Returns (division, kept_previous). If the page stays unreadable, keeps the
    last good copy of that division (when there is one) so one bad page
    doesn't stop the others from updating.
    """
    for attempt in range(1, tries + 1):
        try:
            return parse_division(key, did), False
        except UnreadablePage as e:
            if attempt < tries:
                print(f"{e}; retrying in {30 * attempt}s")
                time.sleep(30 * attempt)
            elif previous:
                print(f"{e}; keeping the last good copy of {key}")
                return previous, True
            else:
                sys.exit(str(e))


def main(args):
    if not args:
        sys.exit(__doc__)
    old = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    if args == ["--refresh"]:
        args = [f"{d['id']}={d['napa_division_id']}" for d in old.get("divisions", [])]
        if not args:
            sys.exit(f"--refresh: no divisions in {OUT}")
    divisions, kept = [], 0
    for arg in args:
        key, _, did = arg.partition("=")
        if not (key and did.isdigit()):
            sys.exit(f"Bad argument {arg!r}; expected key=ID, e.g. tuesday-etown-metro=14269")
        prev = next((o for o in old.get("divisions", []) if o.get("napa_division_id") == str(did)), None)
        d, stale = read_division(key, did, prev)
        if stale:
            kept += 1
            divisions.append(d)
            continue
        sc = parse_scratch(did)
        if sc is None:  # couldn't read NAPA's sheet: keep the last good copy
            prev = next((o for o in old.get("divisions", []) if o.get("napa_division_id") == str(did)), {})
            sc = {k: prev[k] for k in ("standings", "leaders") if k in prev}
        d.update(sc)
        matches = sum(len(w["matches"]) for w in d["weeks"])
        print(f"{key}: {d['night']} {d['name']} ({did}) - {len(d['weeks'])} weeks, {matches} matches, {d['start']} to {d['end']}")
        divisions.append(d)
    if kept == len(divisions):
        # Every page unreadable: something is really wrong. Fail so the owner gets an email.
        sys.exit("No NAPA schedule page could be read; nothing updated.")
    if divisions == old.get("divisions"):
        print("No changes.")
        return
    OUT.parent.mkdir(exist_ok=True)
    data = {"updated": date.today().isoformat(), "divisions": divisions}
    OUT.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {OUT}")


if __name__ == "__main__":
    main(sys.argv[1:])
