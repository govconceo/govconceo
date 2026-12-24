#!/usr/bin/env python3
"""Rebuild the site ticker on every HTML page from the upcoming deadlines.

The ticker shows the next deadlines from assets/deadlines.json (status "today" or
"upcoming"), each as "<shortLabel> · <Mon D> · <N days>" and linking to deadlines.html.
The day counts are baked in for the build date, and assets/site-nav.js recomputes them
in the browser from each item's data-date, so they never go stale.

Each item links to its own entry on deadlines.html (deadlines.html#<anchor>), where the
anchor is the id written on that deadline by src/build_feeds.py. --check verifies every
ticker #fragment matches exactly one id on deadlines.html.

The second (loop) copy of the list is aria-hidden="true" and its links carry
tabindex="-1", so screen readers and keyboard users meet each item only once.

Run from the site root:
    python3 src/apply_ticker.py [--date YYYY-MM-DD] [--count 8] [--check]

--check reports pages whose ticker differs from what would be written, without writing.
Report headlines, cards and feeds are not touched. src/ticker-headlines.json is still
the source of the report shortLabel values in the feeds.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html as H
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEADLINES = ROOT / "assets" / "deadlines.json"
MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

TICKER_RE = re.compile(
    r'(?P<indent>[ \t]*)<div class="site-ticker"[^\n]*\n(?P<body>.*?)\n(?P=indent)</div>\n',
    re.S,
)


def count_text(days: int) -> str:
    if days < 0:
        return "Passed"
    if days == 0:
        return "Due today"
    return "1 day" if days == 1 else f"{days} days"


def pick(deadlines: dict, as_of: dt.date, count: int) -> list[dict]:
    items = [i for i in deadlines["items"] if dt.date.fromisoformat(i["date"]) >= as_of]
    items.sort(key=lambda i: i["date"])
    return items[:count]


def deadline_anchor(date: str, label: str) -> str:
    """Same rule as src/build_feeds.py: deadline-<date>-<slug of shortLabel>."""
    slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
    return f"deadline-{date}-{slug}"


def render_list(items: list[dict], as_of: dt.date, prefix: str, dup: bool) -> str:
    lines = []
    if dup:
        lines.append('        <ul class="site-ticker-list site-ticker-dup" aria-hidden="true">')
    else:
        lines.append('        <ul class="site-ticker-list">')
    for it in items:
        d = dt.date.fromisoformat(it["date"])
        days = (d - as_of).days
        label = it.get("shortLabel") or it["title"]
        tab = ' tabindex="-1"' if dup else ""
        lines += [
            f'            <li class="site-ticker-item" data-date="{it["date"]}">',
            f'                <a href="{prefix}deadlines.html#{deadline_anchor(it["date"], label)}" title="{H.escape(it["title"], quote=True)}"{tab}>'
            f'{H.escape(label)} · <time datetime="{it["date"]}">{MON[d.month - 1]} {d.day}</time>'
            f' · <span class="site-ticker-count">{count_text(days)}</span></a>',
            "            </li>",
        ]
    lines.append("        </ul>")
    return "\n".join(lines)


def render_ticker(items: list[dict], as_of: dt.date, prefix: str, indent: str) -> str:
    body = "\n".join([
        '<div class="site-ticker" role="region" aria-label="Upcoming deadlines">',
        f'    <p class="site-ticker-label"><a href="{prefix}deadlines.html">Deadlines</a></p>',
        '    <div class="site-ticker-viewport">',
        '        <div class="site-ticker-track">',
        render_list(items, as_of, prefix, False),
        render_list(items, as_of, prefix, True),
        "        </div>",
        "    </div>",
        "</div>",
    ])
    return "\n".join(indent + line if line else line for line in body.split("\n")) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="build date YYYY-MM-DD (default: as_of in assets/deadlines.json)")
    ap.add_argument("--count", type=int, default=8, help="number of deadlines in the ticker")
    ap.add_argument("--check", action="store_true", help="report stale tickers without writing")
    a = ap.parse_args()

    deadlines = json.loads(DEADLINES.read_text())
    as_of = dt.date.fromisoformat(a.date or deadlines["as_of"])
    items = pick(deadlines, as_of, a.count)
    missing = [i["title"] for i in items if not i.get("shortLabel")]
    if missing:
        print("PROBLEMS: deadlines without shortLabel:", missing)
        return 1

    page_ids = re.findall(r'\sid="([^"]*)"', (ROOT / "deadlines.html").read_text())
    bad = []
    for it in items:
        a_id = deadline_anchor(it["date"], it.get("shortLabel") or it["title"])
        if it.get("anchor") and it["anchor"] != a_id:
            bad.append(f"{a_id} != deadlines.json anchor {it['anchor']}")
        if page_ids.count(a_id) != 1:
            bad.append(f"{a_id} is not a unique id on deadlines.html")
    if bad:
        print("PROBLEMS: ticker anchors:", bad)
        return 1

    stale, pages = [], 0
    for path in sorted(ROOT.rglob("*.html")):
        if "node_modules" in path.parts or ".git" in path.parts:
            continue
        text = path.read_text()
        if 'class="site-ticker"' not in text:
            continue
        pages += 1
        prefix = "../" * (len(path.relative_to(ROOT).parts) - 1)
        m0 = TICKER_RE.search(text)
        if m0 and 'class="sticky' in m0.group("body"):
            print(f"PROBLEMS: ticker match ran past the ticker in {path.relative_to(ROOT)}")
            return 1
        new, n = TICKER_RE.subn(lambda m: render_ticker(items, as_of, prefix, m.group("indent")), text, count=1)
        if n != 1:
            print(f"PROBLEMS: could not find the ticker block in {path.relative_to(ROOT)}")
            return 1
        if new != text:
            stale.append(str(path.relative_to(ROOT)))
            if not a.check:
                path.write_text(new)

    print(f"ticker: {len(items)} deadlines from {as_of.isoformat()}; pages {pages}")
    for it in items:
        d = dt.date.fromisoformat(it["date"])
        print(f"  {it['shortLabel']} · {MON[d.month - 1]} {d.day} · {count_text((d - as_of).days)}")
    if a.check:
        print("stale tickers:", stale or "none")
        return 1 if stale else 0
    print(f"updated {len(stale)} HTML files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
