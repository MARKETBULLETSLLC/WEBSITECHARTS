"""
build_archive.py
────────────────
Builds commentary/archive.json, the data behind docs/commentary-archive.html.

For every published commentary (commentary/YYYY-MM-DD.md) it records:
  - the call, quoted from the report, and the Box-o-Rox signal
  - Chicago and Kansas City settlements when the report was written, one week
    later, one month later, and latest: always the SAME contract month, so a
    contract roll never shows up as a price move
  - which git version of each chart was live that morning. Chart files are
    overwritten in place, so without this an October report would show
    today's charts.

tools/word_commentary.py and tools/commentary_watcher.py run this on every
publish. By hand:  python tools/build_archive.py
Needs full git history (not a shallow clone). No third-party libraries.
"""

import json
import re
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DATED_MD = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")
CHART_TAG = re.compile(r"\[chart:\s*([^\]|]+?)\s*(?:\|[^\]]*)?\]", re.I)
CHART_LINK = re.compile(r"/main/charts/([\w-]+)\.png", re.I)
SETTLE = re.compile(r"\b(ZW|KE) ([A-Z]{3}\d{2})\s+(\d+\.\d+)")
MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
FRACTIONS = {"¼": .25, "½": .5, "¾": .75}

# A report tracks the nearest contract with at least this long left to trade,
# so there is room for "what happened next" before the contract goes away.
MIN_DAYS_LEFT = 70


# ─── TIME ─────────────────────────────────────────────────────────────────────

def pacific(d: date, hour: int, minute: int = 0) -> float:
    """Epoch seconds for a Pacific wall-clock time (Windows Python has no tz database)."""
    def sunday(month, nth):
        first = date(d.year, month, 1)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))
    dst = sunday(3, 2) <= d < sunday(11, 1)
    tz = timezone(timedelta(hours=-7 if dst else -8))
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=tz).timestamp()


# ─── SETTLEMENTS ──────────────────────────────────────────────────────────────

def load_holidays(root: Path) -> set:
    """delay_updater.py owns the holiday list; read it rather than keep a second one."""
    try:
        src = (root / "tools" / "delay_updater.py").read_text(encoding="utf-8")
    except OSError:
        return set()
    return {date(*map(int, m)) for m in re.findall(r"date\((\d{4}),\s*(\d+),\s*(\d+)\)", src)}


def load_tapes(root: Path) -> dict:
    """{'MAR27': {date: {'ZW': cents, 'KE': cents}}} from tools/eod_reports, trading days only."""
    holidays, tapes = load_holidays(root), {}
    for p in sorted((root / "tools" / "eod_reports").glob("eod_????????.txt")):
        d = datetime.strptime(p.stem[4:], "%Y%m%d").date()
        if d.weekday() > 4 or d in holidays:
            continue
        for market, contract, px in SETTLE.findall(p.read_text(encoding="utf-8", errors="replace")):
            tapes.setdefault(contract, {}).setdefault(d, {})[market] = float(px)
    return tapes


def cents(text: str):
    m = re.fullmatch(r"\s*(\d+)\.(\d{2})([¼½¾]?)\s*", text or "")
    return int(m[1]) * 100 + int(m[2]) + FRACTIONS.get(m[3], 0) if m else None


def add_report_prices(tapes: dict, src: dict):
    """Fill a day the EOD reports missed with the closes printed in the commentary."""
    try:
        d = datetime.strptime((src.get("bor") or {}).get("date", ""), "%b %d, %Y").date()
    except ValueError:
        return
    for row in src.get("prices") or []:
        # "Chicago SRW (Mar) · Thu": the weekday, when given, must match the settlement date
        m = re.search(r"\((\w{3})\)(?:\s*·\s*(\w{3}))?", row.get("contract", ""))
        px = cents(row.get("close"))
        if not m or px is None or row.get("ticker") not in ("ZW", "KE") or m[1].upper() not in MONTHS:
            continue
        if m[2] and m[2] != d.strftime("%a"):
            continue
        month = MONTHS.index(m[1].upper()) + 1
        contract = f"{m[1].upper()}{(d.year + (month < d.month)) % 100:02d}"
        if contract in tapes:
            tapes[contract].setdefault(d, {}).setdefault(row["ticker"], px)


def expiry(contract: str) -> date:
    return date(2000 + int(contract[3:]), MONTHS.index(contract[:3]) + 1, 14)


def track(tapes: dict, session: date, post_close: bool):
    """Contract, settlements at filing, and what the market did afterward."""
    def before(d):
        return d <= session if post_close else d < session
    live = [c for c, t in tapes.items()
            if any(before(d) and (session - d).days <= 5 and "ZW" in px for d, px in t.items())]
    live.sort(key=expiry)
    if not live:
        return None
    contract = next((c for c in live if (expiry(c) - session).days >= MIN_DAYS_LEFT), live[-1])
    tape = sorted((d, px) for d, px in tapes[contract].items() if "ZW" in px)
    filed = [t for t in tape if before(t[0])][-1]
    later = [t for t in tape if t[0] > filed[0]]

    def point(t):
        return {"date": t[0].isoformat(), "zw": t[1]["ZW"], "ke": t[1].get("KE")}

    out = {"contract": contract, "filed": point(filed), "week": None, "month": None,
           "latest": None, "high": None, "low": None}
    if later:
        out["latest"] = point(later[-1])
        out["high"] = point(max(later, key=lambda t: t[1]["ZW"]))
        out["low"] = point(min(later, key=lambda t: t[1]["ZW"]))
        for key, days in (("week", 7), ("month", 30)):
            target = filed[0] + timedelta(days=days)
            if later[-1][0] >= target:
                out[key] = point([t for t in later if t[0] <= target][-1])
    return out


# ─── CHART VERSIONS ───────────────────────────────────────────────────────────

def git(root: Path, *args) -> str:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                       encoding="utf-8", creationflags=flags)
    if r.returncode:
        raise RuntimeError(f"git {args[0]} failed: {r.stderr.strip()}")
    return r.stdout


def git_history(root: Path, pathspec: str) -> dict:
    """{path: [(epoch, sha), ...]} newest first."""
    out, sha, when = {}, None, 0
    log = git(root, "-c", "core.quotepath=off", "log", "--no-renames", "--diff-filter=AM",
              "--format=@%H %ct", "--name-only", "--", pathspec)
    for line in log.splitlines():
        if line.startswith("@"):
            sha, when = line[1:].split()
        elif line:
            out.setdefault(line, []).append((int(when), sha))
    return out


def chart_cutoff(session: date, post_close: bool, commits: list) -> float:
    """The moment a report's charts are frozen: before the open for a pre-dawn
    report, the last nearby save for a post-close one."""
    if not post_close:
        return pacific(session, 6, 30)
    limit = pacific(session + timedelta(days=3), 0)
    near = [when for when, _ in commits if when <= limit]
    return max(near) if near else pacific(session, 23, 59)


# ─── THE REPORT ITSELF ────────────────────────────────────────────────────────

def plain(md: str) -> str:
    md = CHART_TAG.sub("", md)
    md = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", md)
    return re.sub(r"\s+", " ", re.sub(r"[*_]{1,3}", "", md)).strip()


def find_call(md: str) -> str:
    """The report's own marketing advice, verbatim. Blank if it doesn't state one."""
    m = re.search(r"\*\*(?:Stance|Marketing posture)[^:*]*:\s*([^*]+)\*\*", md, re.I)
    if not m:
        m = re.search(r"\*\*For your call to the elevator[^*]*\*\*\s*(.+?[.?!])(?:\s|$)", md, re.I)
    call = plain(m[1]) if m else ""
    return call[:1].upper() + call[1:]


def find_signal(md: str, src: dict) -> str:
    status = str((src.get("bor") or {}).get("status", "")).split("-")[0].upper()
    if status in ("EXECUTE", "SUSPEND"):
        return status
    m = re.search(r"Box-o-Rox:\s*\**\s*(EXECUTE|SUSPEND)", md, re.I)
    return m[1].upper() if m else ""


def build(root: Path = REPO_ROOT) -> dict:
    if git(root, "rev-parse", "--is-shallow-repository").strip() == "true":
        raise RuntimeError("shallow clone: chart versions would be wrong. Run: git fetch --unshallow")
    reports = []
    for p in sorted((root / "commentary").glob("*.md"), reverse=True):
        m = DATED_MD.match(p.name)
        if m:
            js = p.with_suffix(".json")
            src = json.loads(js.read_text(encoding="utf-8")) if js.exists() else {}
            reports.append((date.fromisoformat(m[1]), p, p.read_text(encoding="utf-8"), src))

    tapes = load_tapes(root)
    for _, _, _, src in reports:
        add_report_prices(tapes, src)
    charts = {}
    for path, versions in git_history(root, "charts/*.png").items():
        if path.count("/") == 1:                     # skip charts/10daydelay/
            charts.setdefault(Path(path).stem.lower(), []).extend((w, s, path) for w, s in versions)
    saves = git_history(root, "commentary/*.md")

    entries = []
    for session, p, md, src in reports:
        dateline = src.get("dateline") or ""
        post_close = "post-close" in dateline.lower() or session.weekday() > 4
        cutoff = chart_cutoff(session, post_close, saves.get(f"commentary/{p.name}", []))
        pinned = {}
        for name in sorted(set(CHART_TAG.findall(md)) | set(CHART_LINK.findall(md))):
            name = re.sub(r"\.png$", "", name, flags=re.I)
            live = [v for v in charts.get(name.lower(), []) if v[0] <= cutoff]
            if live:
                when, sha, path = max(live)
                pinned[name] = f"{sha}/{path}"
        headline = next((l.strip().lstrip("#").strip() for l in md.splitlines() if l.strip()), "")
        entries.append({
            "date": session.isoformat(), "file": p.name, "headline": headline,
            "edition": "Weekend" if session.weekday() > 4 else "Post-close" if post_close else "Pre-dawn",
            "signal": find_signal(md, src), "call": find_call(md),
            "words": len(plain(md).split()),
            "market": track(tapes, session, post_close), "charts": pinned,
        })

    used = {e["market"]["contract"] for e in entries if e["market"]}
    return {"entries": entries, "tapes": {
        c: [[d.isoformat(), px["ZW"], px.get("KE")] for d, px in sorted(tapes[c].items()) if "ZW" in px]
        for c in sorted(used, key=expiry)}}


def write_archive(root: Path = REPO_ROOT) -> Path:
    out = root / "commentary" / "archive.json"
    out.write_text(json.dumps(build(root), ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return out


if __name__ == "__main__":
    path = write_archive()
    data = json.loads(path.read_text(encoding="utf-8"))
    print(f"{path.name}: {len(data['entries'])} reports, contracts {', '.join(data['tapes']) or 'none'}")
