#!/usr/bin/env python3
"""Rebuild GovConCEO machine-readable feeds from the published HTML.

Run from the repository root:
    python3 src/build_feeds.py --date YYYY-MM-DD [--check]

Writes:
    assets/summary-feed.json   JSON summary feed (reports + deadlines block)
    feed.xml                   RSS 2.0 feed of reports
    assets/deadlines.json      deadlines tracker as JSON
    assets/deadlines.ics       deadlines tracker as iCalendar (all-day events)

Rules:
  * Report entries keep their original `date` (the report's publish date).
    A report with a dated "Update, <date>" box gets `updated` (latest update date).
  * `shortLabel` comes from src/ticker-headlines.json. It is the only label key:
    any legacy `short_label` key is dropped, and the build fails if `short_label`
    appears anywhere in the output.
  * Each deadline item gets `shortLabel` from src/deadline-short-labels.json
    (keyed by "<date>|<full title>"). The build fails if an item has no label, a label
    is longer than 48 characters or 7 words, or a key matches no entry.
  * Descriptions come from each report's own meta description (minus "Not legal advice.").
    Dated update notes live in src/feed-updates.json and are appended as
    "Update, <Mon D>: ..." sentences. Nothing is cut by length, and the build fails
    if any description ends inside a clause or section number (FAR 52., GSAR 552.,
    P.L., U.S., No., Sec., DFARS 252., ...).
  * Deadlines are read from deadlines.html, so the feeds always match the page.
    Each deadline <li> gets id="deadline-<date>-<slug of shortLabel>", and each item
    in the JSON gets the same value as `anchor`. The build writes the ids; --check
    reports them if they are stale, missing or duplicated.
  * A closing curly quote used as an opening quote (”Word) is turned into “Word
    in feed descriptions and takeaways.
  * --check builds in memory and reports whether the files on disk are current.
    It also checks the deadline ticker on every page (src/apply_ticker.py --check)
    and every report card on index.html and sections/*.html: the card date must equal
    the report's publish date in the feed, the description must be present and not
    end mid-sentence, and no text may open a quote with a closing curly quote.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html as H
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SITE = "https://govconceo.org"
MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MONL = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
        "October", "November", "December"]
MONNUM = {m: i for i, m in enumerate(MON, 1)}
MONNUM.update({m: i for i, m in enumerate(MONL, 1)})
MONNUM["Sept"] = 9

# ---------------------------------------------------------------- sentence safety
ABBR = re.compile(
    r"(?:\b(?:FAR|GSAR|DFARS|P\.L|U\.S|U\.S\.C|No|Nos|Sec|Secs|CFR|H\.R|S|E\.O|Pub|L|Rev|Inc|Co|Corp|Ltd|"
    r"St|vs|etc|al|SP|para|Dept|approx|est|Jan|Feb|Aug|Sept|Oct|Nov|Dec)|\b[A-Z]|(?:FAR|GSAR|DFARS)\s+\d{1,3})\.$"
)


def split_sentences(text: str) -> list[str]:
    """Split text into sentences without breaking inside clause/section numbers or abbreviations."""
    text = re.sub(r"\s+", " ", text).strip()
    out, start = [], 0
    for m in re.finditer(r"[.!?]+[”’\"')]*(?=\s|$)", text):
        end = m.end()
        chunk = text[start:end]
        if ABBR.search(text[start:m.start() + 1]) and m.group(0).startswith("."):
            continue  # e.g. "FAR 52." "P.L." "U.S." "No." - not a sentence end
        nxt = text[end:].lstrip()
        if nxt and not re.match(r"[A-Z0-9“\"'(]", nxt):
            continue  # next word starts lower-case: not a sentence end
        out.append(chunk.strip())
        start = end
    tail = text[start:].strip()
    if tail:
        out.append(tail)
    return out


def ends_mid_sentence(text: str) -> bool:
    t = re.sub(r"\s+", " ", text).strip()
    t = re.sub(r"\s*Not legal advice\.$", "", t)
    if not t:
        return True
    if not re.search(r"[.!?][”’\"')\]]*$", t):
        return True
    return bool(ABBR.search(t))


# ---------------------------------------------------------------- reports
def text_of(fragment: str) -> str:
    return re.sub(r"\s+", " ", H.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def report_meta(path: Path) -> dict:
    t = path.read_text()
    m = re.search(r'<meta name="description" content="([^"]*)"', t)
    desc = H.unescape(m.group(1)) if m else ""
    desc = re.sub(r"\s*Not legal advice\.\s*$", "", desc).strip()
    ups = sorted({dt.date(2026, MONNUM[a], int(b)) for a, b in re.findall(r"Update, ([A-Z][a-z]+\.?) (\d+), 2026", t)})
    title = H.unescape(re.search(r"<title>(.*?)</title>", t, re.S).group(1)).strip()
    title = re.sub(r"\s+—\s+GovConCEO$", "", title)
    return {"description": desc, "updates": ups, "title": title, "html": t}


def short_date(d: dt.date) -> str:
    return f"{MON[d.month - 1]} {d.day}"


def rfc822(d: dt.date) -> str:
    return d.strftime("%a, %d %b %Y") + " 00:00:00 +0000"


OPEN_QUOTE = re.compile(r"(^|[\s(\[{])”(?=\w)")


def fix_open_quotes(s: str) -> str:
    return OPEN_QUOTE.sub(r"\1“", s)


def base_dek(slug: str, meta: dict, current: str) -> str:
    """Keep the description already in the feed unless it is missing or ends mid-sentence;
    in that case use the report page's meta description."""
    cur = (current or "").strip()
    if cur and not ends_mid_sentence(cur):
        return cur
    return meta["description"]


def build_reports(feed: dict, updates: dict, labels: dict) -> list[dict]:
    problems = []
    for sec in feed["sections"]:
        for r in sec["reports"]:
            slug = r["url"].rsplit("/", 1)[-1][:-5]
            meta = report_meta(ROOT / r["url"])
            desc = base_dek(slug, meta, r.get("dek", ""))
            for u in updates.get(slug, []):
                if f"Update, {u['label']}:" in desc:
                    continue
                desc = f"{desc} Update, {u['label']}: {u['text']}"
            r["dek"] = fix_open_quotes(desc)
            if isinstance(r.get("takeaways"), list):
                r["takeaways"] = [fix_open_quotes(x) if isinstance(x, str) else x for x in r["takeaways"]]
            if slug not in labels:
                problems.append(f"no short label for {slug}")
            r.pop("short_label", None)
            r["shortLabel"] = labels.get(slug, "")
            if meta["updates"]:
                r["updated"] = meta["updates"][-1].isoformat()
            elif "updated" in r:
                del r["updated"]
    return problems


def xml_escape(s: str) -> str:
    return H.escape(s, quote=False)


def build_rss(feed: dict, old_rss: str, build_date: dt.date) -> str:
    deks = {r["url"].rsplit("/", 1)[-1][:-5]: r["dek"] for s in feed["sections"] for r in s["reports"]}
    seen = []

    def repl(m):
        block = m.group(0)
        slug = re.search(r"<link>[^<]*/reports/([^<]+)\.html</link>", block).group(1)
        seen.append(slug)
        cur = re.search(r"<description>(.*?)</description>", block, re.S).group(1)
        if H.unescape(cur) == deks[slug]:
            return block
        return re.sub(r"<description>.*?</description>", lambda _m: f"<description>{xml_escape(deks[slug])}</description>", block, count=1, flags=re.S)

    out = re.sub(r"    <item>.*?</item>\n", repl, old_rss, flags=re.S)
    missing = set(deks) - set(seen)
    if missing:
        raise SystemExit(f"reports missing from feed.xml: {sorted(missing)}")
    out = re.sub(r"<lastBuildDate>[^<]*</lastBuildDate>", f"<lastBuildDate>{rfc822(build_date)}</lastBuildDate>", out)
    return out


# ---------------------------------------------------------------- deadlines
DL_LI = re.compile(r'<li class="dl-item ([^"]*)" data-date="([^"]*)"([^>]*)>')


def deadline_anchor(date: str, label: str) -> str:
    """Stable id for a deadline entry: deadline-<date>-<slug of its shortLabel>."""
    slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
    return f"deadline-{date}-{slug}"


def sync_deadline_anchors(dl_labels: dict) -> tuple[str, list[str]]:
    """Return deadlines.html with each deadline <li> carrying its anchor id, plus problems."""
    t = (ROOT / "deadlines.html").read_text()
    problems = []
    out, pos, used = [], 0, set()
    for m in DL_LI.finditer(t):
        cls, date, rest = m.group(1), m.group(2), m.group(3)
        end = t.find("</li>", m.end())
        b = t[m.end():end]
        title = text_of(re.search(r'<h3 class="dl-title">(.*?)</h3>', b, re.S).group(1))
        label = dl_labels.get(f"{date}|{title}", "")
        if not label:
            continue
        anchor = deadline_anchor(date, label)
        if anchor in used:
            problems.append(f"duplicate deadline anchor: {anchor}")
        used.add(anchor)
        rest = re.sub(r'\s+id="[^"]*"', "", rest)
        out.append(t[pos:m.start()])
        out.append(f'<li class="dl-item {cls}" data-date="{date}" id="{anchor}"{rest}>')
        pos = m.end()
    out.append(t[pos:])
    return "".join(out), problems


def parse_deadlines(as_of: dt.date, dl_labels: dict) -> dict:
    t = (ROOT / "deadlines.html").read_text()
    lc = re.search(r"<strong>Last checked:</strong> <time datetime=\"([^\"]+)\"", t).group(1)
    counts = re.search(r"· (\d+) upcoming, (\d+) passed", t)
    items = []
    for m in re.finditer(r'<li class="dl-item ([^"]*)" data-date="([^"]*)"([^>]*)>(.*?)</li>', t, re.S):
        cls, date, attrs, b = m.group(1), m.group(2), m.group(3), m.group(4)
        id_m = re.search(r'\sid="([^"]*)"', attrs)
        d = dt.date.fromisoformat(date)
        sec = H.unescape(re.search(r'<span class="dl-chip">([^<]*)</span>', b).group(1))
        kind_m = re.search(r'<span class="dl-kind">([^<]*)</span>', b)
        status = "passed" if ("is-passed" in cls or d < as_of) else ("today" if d == as_of else "upcoming")
        links_m = re.search(r'<p class="dl-links">(.*?)</p>', b, re.S)
        links_html = links_m.group(1) if links_m else ""
        anchors = [(h, text_of(x)) for h, x in re.findall(r'<a href="([^"]+)"[^>]*>(.*?)</a>', links_html, re.S)]
        reports = [{"title": tx, "url": h} for h, tx in anchors if not h.startswith("http")]
        sources = []
        for h, tx in anchors:
            if h.startswith("http"):
                pos = links_html.find(f'href="{h}"')
                tail = links_html[pos:].split("</a>", 1)[1] if "</a>" in links_html[pos:] else ""
                tail = re.split(r'<a |;|·', tail, maxsplit=1)[0]
                dm = re.search(r'<time datetime="([^"]+)"', tail)
                sd = dm.group(1) if dm else None
                if not sd:
                    before = links_html[:pos]
                    before = re.split(r';|</a>', before)[-1] if before else ""
                    tm = re.search(r'\b(' + "|".join(MONL) + r') (\d{1,2}), (\d{4})\b', text_of(tail)) \
                        or re.search(r'\b(' + "|".join(MONL) + r') (\d{1,2}), (\d{4})\b', text_of(before))
                    if tm:
                        sd = dt.date(int(tm.group(3)), MONNUM[tm.group(1)], int(tm.group(2))).isoformat()
                sources.append({"title": tx, "url": H.unescape(h), "date": sd})
        todo_m = re.search(r'<p class="dl-todo">(.*?)</p>', b, re.S)
        note_m = re.search(r'<p class="dl-note">(.*?)</p>', b, re.S)
        todo = re.sub(r"^What to do:\s*", "", text_of(todo_m.group(1))) if todo_m else ""
        title = text_of(re.search(r'<h3 class="dl-title">(.*?)</h3>', b, re.S).group(1))
        items.append({
            "date": date,
            "title": title,
            "shortLabel": dl_labels.get(f"{date}|{title}", ""),
            "anchor": deadline_anchor(date, dl_labels.get(f"{date}|{title}", "")),
            "section": sec,
            "kind": H.unescape(kind_m.group(1)) if kind_m else "",
            "status": status,
            "what_to_do": todo,
            "note": text_of(note_m.group(1)) if note_m else "",
            "source_url": sources[0]["url"] if sources else None,
            "sources": sources,
            "related_report_url": reports[0]["url"] if reports else None,
            "related_reports": reports,
        })
    passed = sum(1 for i in items if i["status"] == "passed")
    today = sum(1 for i in items if i["status"] == "today")
    upcoming = sum(1 for i in items if i["status"] == "upcoming")
    return {
        "title": "GovConCEO Federal Contractor Deadlines Tracker",
        "url": "deadlines.html",
        "last_checked": lc,
        "as_of": as_of.isoformat(),
        "counts": {"total": len(items), "upcoming": upcoming, "today": today, "passed": passed,
                   "page_label": f"{counts.group(1)} upcoming, {counts.group(2)} passed" if counts else None},
        "status_rule": "passed = date before as_of; today = date equals as_of; upcoming = date after as_of. "
                       "The page label counts today's entries as upcoming.",
        "items": items,
    }


def ics_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def ics_fold(line: str) -> list[str]:
    b = line.encode("utf-8")
    if len(b) <= 75:
        return [line]
    out, cur, cur_len, limit = [], "", 0, 75
    for ch in line:
        n = len(ch.encode("utf-8"))
        if cur_len + n > limit:
            out.append(cur)
            cur, cur_len, limit = " " + ch, 1 + n, 75
        else:
            cur += ch
            cur_len += n
    out.append(cur)
    return out


def build_ics(dl: dict, stamp: dt.date) -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//GovConCEO//Deadlines Tracker//EN", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", "X-WR-CALNAME:GovConCEO Federal Contractor Deadlines",
             f"X-WR-CALDESC:Deadlines from {SITE}/deadlines.html. Last checked {dl['last_checked']}. Not legal advice."]
    seen = {}
    for it in dl["items"]:
        d = dt.date.fromisoformat(it["date"])
        base = f"{it['date']}-" + re.sub(r"[^a-z0-9]+", "-", it["title"].lower()).strip("-")[:50]
        seen[base] = seen.get(base, 0) + 1
        uid = f"{base}{'' if seen[base] == 1 else '-' + str(seen[base])}@govconceo.org"
        desc = []
        if it["what_to_do"]:
            desc.append("What to do: " + it["what_to_do"])
        if it["note"]:
            desc.append(it["note"])
        for s in it["sources"]:
            desc.append(f"Source: {s['title']} {s['url']}" + (f" ({s['date']})" if s["date"] else ""))
        for r in it["related_reports"]:
            desc.append(f"Our report: {r['title']} {SITE}/{r['url']}")
        desc.append(f"Status at last check ({dl['last_checked']}): {it['status']}. Not legal advice.")
        lines += ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{stamp.strftime('%Y%m%d')}T000000Z",
                  f"DTSTART;VALUE=DATE:{d.strftime('%Y%m%d')}",
                  f"DTEND;VALUE=DATE:{(d + dt.timedelta(days=1)).strftime('%Y%m%d')}",
                  f"SUMMARY:{ics_escape(it['title'])}",
                  f"DESCRIPTION:{ics_escape(chr(10).join(desc))}",
                  f"URL:{SITE}/deadlines.html",
                  f"CATEGORIES:{ics_escape(it['section'])}",
                  "TRANSP:TRANSPARENT", "END:VEVENT"]
    lines.append("END:VCALENDAR")
    folded = [f for ln in lines for f in ics_fold(ln)]
    return "\r\n".join(folded) + "\r\n"


# ---------------------------------------------------------------- card consistency
CARD_PAGES = ["index.html"] + sorted(str(p.relative_to(ROOT)) for p in (ROOT / "sections").glob("*.html"))
CARD_P = re.compile(r'<p class="font-sans text-\[15px\][^"]*">(.*?)</p>', re.S)


def check_cards(feed: dict) -> tuple[list[str], int]:
    reports = {r["url"]: r for s in feed["sections"] for r in s["reports"]}
    problems, count, seen = [], 0, set()
    for page in CARD_PAGES:
        t = (ROOT / page).read_text()
        for art in re.findall(r"<article\b.*?</article>", t, re.S):
            h = re.search(r"<h[23][^>]*>(.*?)</h[23]>", art, re.S)
            href = re.search(r'href="([^"]+)"', h.group(1)) if h else None
            if not href or "reports/" not in href.group(1):
                continue
            url = href.group(1).replace("../", "")
            count += 1
            seen.add(url)
            r = reports.get(url)
            if not r:
                problems.append(f"{page}: card links to a report not in the feed: {url}")
                continue
            where = f"{page}: {url}"
            tm = re.search(r'<time class="text-slate-700" datetime="([^"]+)"', art)
            if not tm or tm.group(1) != r["date"]:
                problems.append(f"{where}: card date {tm.group(1) if tm else None} != publish date {r['date']}")
            upd = re.search(r'Updated <time datetime="([^"]+)"', art)
            if (upd.group(1) if upd else None) != r.get("updated"):
                problems.append(f"{where}: card Updated badge {upd.group(1) if upd else None} != feed updated {r.get('updated')}")
            pm = CARD_P.search(art)
            desc = text_of(pm.group(1)) if pm else ""
            if not desc:
                problems.append(f"{where}: card description is empty")
            elif ends_mid_sentence(desc):
                problems.append(f"{where}: card description ends mid-sentence: ...{desc[-50:]}")
            head = text_of(h.group(1))
            for label, txt in (("description", desc), ("headline", head)):
                if OPEN_QUOTE.search(txt):
                    problems.append(f"{where}: card {label} opens a quote with a closing curly quote")
            m = re.match(r"([A-Z][a-z]{2}) (\d{1,2}), (\d{4}):", desc)
            if m and m.group(1) in MON:
                dd = dt.date(int(m.group(3)), MON.index(m.group(1)) + 1, int(m.group(2))).isoformat()
                if dd != r["date"]:
                    problems.append(f"{where}: card description starts with {m.group(0)} but publish date is {r['date']}")
    for url in sorted(set(reports) - seen):
        problems.append(f"report has no card on index.html or section pages: {url}")
    return problems, count



# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="feed date / as-of date, YYYY-MM-DD")
    ap.add_argument("--check", action="store_true", help="report stale files without writing")
    a = ap.parse_args()
    as_of = dt.date.fromisoformat(a.date)

    feed_path = ROOT / "assets/summary-feed.json"
    feed = json.loads(feed_path.read_text())
    labels = json.loads((ROOT / "src/ticker-headlines.json").read_text())["headlines"]
    updates = json.loads((ROOT / "src/feed-updates.json").read_text())["updates"]
    problems = build_reports(feed, updates, labels)
    feed["date"] = a.date
    dl_labels = json.loads((ROOT / "src/deadline-short-labels.json").read_text())["labels"]
    dl_html_new, anchor_problems = sync_deadline_anchors(dl_labels)
    dl_html_path = ROOT / "deadlines.html"
    if not a.check and dl_html_new != dl_html_path.read_text():
        dl_html_path.write_text(dl_html_new)
        print("updated deadline anchor ids in deadlines.html")
    dl = parse_deadlines(as_of, dl_labels)
    feed["deadlines"] = dl

    # validation
    for s in feed["sections"]:
        for r in s["reports"]:
            if ends_mid_sentence(r["dek"]):
                problems.append(f"description ends mid-sentence: {r['url']}: ...{r['dek'][-60:]}")
            if not r.get("shortLabel"):
                problems.append(f"missing shortLabel: {r['url']}")
    n_reports = sum(len(s["reports"]) for s in feed["sections"])
    used = set()
    for it in dl["items"]:
        key = f"{it['date']}|{it['title']}"
        used.add(key)
        lab = it.get("shortLabel", "")
        if not lab:
            problems.append(f"missing deadline shortLabel: {key}")
        elif len(lab) > 48 or len(lab.split()) > 7:
            problems.append(f"deadline shortLabel too long ({len(lab)} chars, {len(lab.split())} words): {lab}")
    for key in dl_labels:
        if key not in used:
            problems.append(f"deadline label key matches no entry: {key}")
    problems += anchor_problems
    page_ids = re.findall(r'\sid="([^"]*)"', dl_html_path.read_text())
    if a.check and dl_html_new != dl_html_path.read_text():
        problems.append("deadlines.html anchor ids are stale; run: python3 src/build_feeds.py --date " + a.date)
    anchors = [it["anchor"] for it in dl["items"]]
    if len(set(anchors)) != len(anchors):
        problems.append("deadline anchors are not unique")
    for it in dl["items"]:
        if page_ids.count(it["anchor"]) != 1:
            problems.append(f"deadline anchor missing on deadlines.html: {it['anchor']}")
        if len(page_ids) != len(set(page_ids)):
            problems.append("duplicate ids on deadlines.html")
            break
    if '"short_label"' in json.dumps(feed, ensure_ascii=False) or '"short_label"' in json.dumps(dl, ensure_ascii=False):
        problems.append("legacy short_label key present in output")

    card_problems, card_count = check_cards(feed)
    problems += card_problems
    ticker = subprocess.run([sys.executable, str(ROOT / "src/apply_ticker.py"), "--date", a.date, "--check"],
                            capture_output=True, text=True)
    if ticker.returncode != 0:
        problems.append("ticker is stale or invalid; run: python3 src/apply_ticker.py --date " + a.date
                        + " | " + (ticker.stdout + ticker.stderr).strip().replace("\n", " | ")[:300])

    rss = build_rss(feed, (ROOT / "feed.xml").read_text(), as_of)
    outputs = {
        feed_path: json.dumps(feed, indent=2, ensure_ascii=False) + "\n",
        ROOT / "feed.xml": rss,
        ROOT / "assets/deadlines.json": json.dumps(dl, indent=2, ensure_ascii=False) + "\n",
        ROOT / "assets/deadlines.ics": build_ics(dl, as_of),
    }
    stale = [str(p.relative_to(ROOT)) for p, c in outputs.items() if not p.exists() or p.read_text(newline="") != c]
    if problems:
        print("PROBLEMS:")
        for p in problems:
            print("  -", p)
    print(f"reports {n_reports}; deadlines {dl['counts']}; cards checked {card_count}")
    if a.check:
        print("stale:", stale or "none")
        return 1 if (stale or problems) else 0
    if problems:
        return 1
    for p, c in outputs.items():
        p.write_text(c, newline="")
    print("wrote:", [str(p.relative_to(ROOT)) for p in outputs])
    return 0


if __name__ == "__main__":
    sys.exit(main())
