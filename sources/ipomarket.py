"""IPO Market (ipomarket.in) adapter - the primary live GMP source.

One page, server-rendered HTML, refreshed by the site every 15 minutes in
market hours:

  GMP_URL   two tables, captioned "Mainboard IPO GMP ..." and "SME IPO GMP ...":
            Company (link to /ipo/<slug>) | Open Date | Price Band | GMP (Rs) |
            GMP % | Est. Listing | Trend | Status | Close Date | Updated

Only open and upcoming issues are listed there. Once bidding closes an issue
drops off the table, but its own page still states the latest reading
("GMP Rs88 (+20.7%), unofficial, as of 21 Dec 2026, 10:00 AM IST"), so issues
waiting to list are read from their page instead (see fetch_issue_gmp).

The "Updated" time is the site's own reading time and becomes observed_at, so
re-reading an unchanged GMP writes nothing (gmp_history is unique on
issue, source, observed_at). robots.txt allows these pages.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from bs4 import BeautifulSoup

from . import base

HOST = "https://www.ipomarket.in"
GMP_URL = f"{HOST}/gmp"
IST = timezone(timedelta(hours=5, minutes=30))
MON = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


class ParseError(RuntimeError):
    pass


def _text(el) -> str:
    return el.get_text(" ", strip=True).replace("\xa0", " ") if el else ""


def money(s: str | None) -> float | None:
    """'Rs266' -> 266.0 ; '-Rs5' / 'Rs-5' / '−Rs5' -> -5.0 ; '—' / '' -> None."""
    if not s:
        return None
    s = s.replace(",", "").replace("−", "-").replace("–", "-").strip()
    m = re.search(r"(-)?\s*₹?\s*(-)?\s*(\d+(?:\.\d+)?)", s)
    if not m:
        return None
    v = float(m.group(3))
    return -v if (m.group(1) or m.group(2)) else v


def pct(s: str | None) -> float | None:
    if not s:
        return None
    m = re.search(r"([+\-−]?)\s*(\d+(?:\.\d+)?)\s*%", s)
    if not m:
        return None
    return -float(m.group(2)) if m.group(1) in ("-", "−") else float(m.group(2))


def _band(s: str) -> tuple[float | None, float | None]:
    nums = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", s or "")]
    if not nums:
        return None, None
    return min(nums), max(nums)


def _day_month(s: str) -> tuple[int, int] | None:
    m = re.search(r"(\d{1,2})\s+([A-Za-z]{3})", s or "")
    if not m or m.group(2).lower() not in MON:
        return None
    return int(m.group(1)), MON[m.group(2).lower()]


def _full_date(s: str) -> date | None:
    m = re.search(r"(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{4})", s or "")
    if not m or m.group(2).lower() not in MON:
        return None
    try:
        return date(int(m.group(3)), MON[m.group(2).lower()], int(m.group(1)))
    except ValueError:
        return None


def _near(day: int, month: int, anchor: date) -> date | None:
    """A day-month without a year: the candidate closest to `anchor`."""
    best = None
    for y in (anchor.year - 1, anchor.year, anchor.year + 1):
        try:
            d = date(y, month, day)
        except ValueError:
            continue
        if best is None or abs((d - anchor).days) < abs((best - anchor).days):
            best = d
    return best


def _updated(s: str, today: date) -> datetime | None:
    """'21 Dec, 10:00' (IST) -> aware datetime; '—' -> None."""
    dm = _day_month(s)
    t = re.search(r"(\d{1,2}):(\d{2})", s or "")
    if not dm or not t:
        return None
    d = _near(dm[0], dm[1], today)
    if d is None:
        return None
    return datetime(d.year, d.month, d.day, int(t.group(1)), int(t.group(2)), tzinfo=IST)


def parse_gmp(html: str, today: date) -> list[dict[str, Any]]:
    """Both GMP tables -> one row per issue (mainboard and SME)."""
    soup = BeautifulSoup(html, "lxml")
    out: list[dict[str, Any]] = []
    found = 0
    for table in soup.find_all("table"):
        cap = _text(table.find("caption")).lower()
        first = table.find("tr")
        head = [re.sub(r"[↕▲▼]", "", _text(c)).strip().lower() for c in first.find_all(["th", "td"])] if first else []
        if not head or head[0] != "company" or not any(h.startswith("gmp") for h in head):
            continue
        found += 1
        board = "sme" if "sme" in cap else "mainboard"
        idx = {h: i for i, h in enumerate(head)}

        def col(cells: list[str], *names: str) -> str:
            for n in names:
                for h, i in idx.items():
                    if h.startswith(n) and i < len(cells):
                        return cells[i]
            return ""

        for tr in table.find_all("tr")[1:]:
            tds = tr.find_all("td")
            if len(tds) < 5:
                continue
            cells = [_text(c) for c in tds]
            a = tds[0].find("a", href=True)
            close_d = _full_date(col(cells, "close"))
            dm = _day_month(col(cells, "open"))
            open_d = _near(dm[0], dm[1], close_d or today) if dm else None
            if open_d and close_d and open_d > close_d:
                open_d = _near(dm[0], dm[1], close_d - timedelta(days=10))
            lo, hi = _band(col(cells, "price"))
            href = a["href"] if a else None
            out.append({
                "name": _text(a) if a else cells[0],
                "board": board,
                "url": (HOST + href) if href and href.startswith("/") else href,
                "open_date": open_d,
                "close_date": close_d,
                "price_band_low": lo,
                "price_band_high": hi,
                "gmp_amount": money(col(cells, "gmp (")),
                "gmp_pct": pct(col(cells, "gmp %")),
                "est_listing_price": money(col(cells, "est")),
                "status": col(cells, "status").upper(),
                "observed_at": _updated(col(cells, "updated"), today),
                "raw": " | ".join(c for c in cells if c),
            })
    if not found:
        raise ParseError("GMP tables not found (header 'Company' + 'GMP') - layout changed?")
    return out


def fetch_gmp(today: date, *, use_cache: bool = False) -> list[dict[str, Any]]:
    return parse_gmp(base.get(GMP_URL, use_cache=use_cache), today)


_ISSUE_GMP = re.compile(
    r"GMP\s*₹\s*(-?[\d,]+(?:\.\d+)?)\s*\(\s*([+\-−]?[\d.]+)\s*%\s*\)\s*,?\s*unofficial,?\s*as of\s+"
    r"(\d{1,2}\s+[A-Za-z]{3}\s+\d{4}),?\s+(\d{1,2}):(\d{2})\s*(AM|PM)?",
    re.I,
)


def parse_issue_gmp(html: str) -> dict[str, Any] | None:
    """An issue page's latest reading: 'GMP Rs88 (+20.7%), unofficial, as of
    21 Dec 2026, 10:00 AM IST'. None when the page states no GMP."""
    text = BeautifulSoup(html, "lxml").get_text(" ", strip=True).replace("\xa0", " ")
    m = _ISSUE_GMP.search(text)
    if not m:
        return None
    d = _full_date(m.group(3))
    if d is None:
        return None
    hh, mm = int(m.group(4)), int(m.group(5))
    ampm = (m.group(6) or "").upper()
    if ampm == "PM" and hh < 12:
        hh += 12
    if ampm == "AM" and hh == 12:
        hh = 0
    sign = -1 if m.group(2).startswith(("-", "−")) else 1
    return {
        "gmp_amount": float(m.group(1).replace(",", "")),
        "gmp_pct": sign * float(m.group(2).lstrip("+-−")),
        "observed_at": datetime(d.year, d.month, d.day, hh, mm, tzinfo=IST),
        "raw": m.group(0),
    }


def fetch_issue_gmp(url: str, *, use_cache: bool = False) -> dict[str, Any] | None:
    return parse_issue_gmp(base.get(url, use_cache=use_cache, retries=1))


def guess_url(name: str, board: str | None = None) -> str:
    """The site's own pattern: /ipo/carlsberg-india-ipo, /ipo/<name>-sme-ipo."""
    return f"{HOST}/ipo/{base.slugify(name)}-{'sme-ipo' if board == 'sme' else 'ipo'}"


def match(row: dict, issues: list[dict]) -> dict | None:
    """The tracked issue this row is about: same board, subscription window
    within 2 days, and the name or the upper price agrees."""
    slug = base.slugify(row["name"])
    best, best_score = None, 0.0
    for i in issues:
        if i.get("board") and row.get("board") and i["board"] != row["board"]:
            continue
        if row.get("open_date") and i.get("open_date") and abs((i["open_date"] - row["open_date"]).days) > 2:
            continue
        name = base.name_score(slug, base.slugify(i["name"]))
        price_ok = bool(row.get("price_band_high") and i.get("price_band_high")
                        and abs(float(i["price_band_high"]) - row["price_band_high"]) < 0.51)
        if name < 0.6 and not price_ok:
            continue
        if not row.get("open_date") and name < 0.85:
            continue  # no window to check: need a confident name match
        score = name + (0.5 if price_ok else 0.0)
        if score > best_score:
            best, best_score = i, score
    return best
