#!/usr/bin/env python3
"""Fetch Glasgow Central Mosque's prayer BEGIN times and save them to data/prayer-times.json.

The times come from the same public feed GCM's own website uses
(the "Daily Prayer Time for Mosques" WordPress plugin):
  https://centralmosque.co.uk/?rest_route=/dpt/v1/prayertime&filter=today  -> today and tomorrow
  https://centralmosque.co.uk/?rest_route=/dpt/v1/prayertime&filter=year   -> every day of the current year
  https://centralmosque.co.uk/  (homepage)                                  -> the Hijri date exactly as GCM shows it

Backup: if GCM's site can't be reached (since 1 Dec 2026 it has been refusing GitHub's
servers), any missing days are filled from Newton Mearns Islamic Centre's yearly timetable
(nmic.co.uk), whose begin times are the same as GCM's. GCM always wins when it answers.

Last resort: around New Year neither site may have next year's times yet. Those days are
filled with NMIC's times for the same date a year earlier (at most about a minute out) and
listed under "estimated" in the JSON. They are replaced as soon as real times appear.

Note: the feed's own "hijri_date_convert" field is NOT used. It is one day ahead of
the Hijri date GCM actually displays (GCM applies its own adjustment on the website).

Safety rules:
  * If anything goes wrong, the existing JSON file is left exactly as it was.
  * New data is merged into the old, so days we already know are never lost.
Only the Python standard library is used, so nothing needs installing.
"""

import csv
import datetime as dt
import html
import io
import json
import os
import re
import sys
import time
import urllib.request
from zoneinfo import ZoneInfo

BASE = "https://centralmosque.co.uk/?rest_route=/dpt/v1/prayertime&filter="
HOME = "https://centralmosque.co.uk/"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "prayer-times.json")
LONDON = ZoneInfo("Europe/London")
NMIC_PAGE = "https://nmic.co.uk/prayer-times/"
NMIC_CSV_RE = re.compile(r"https://nmic\.co\.uk/wp-content/uploads/\d{4}/\d{2}/[\w-]+\.csv")
HEADERS = {
    "User-Agent": "GCM-prayer-display/1.0 (GitHub Actions; a few requests per day)",
    "Accept": "application/json",
}
TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
KEEP_PAST_DAYS = 7  # keep a week of history so a display that was offline can still recover
MAX_HIJRI = 14


def log(msg):
    print(msg, flush=True)


def get_text(url, accept):
    """Download a page, retrying a few times on a network hiccup."""
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=dict(HEADERS, Accept=accept))
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read().decode("utf-8")
        except Exception as err:  # noqa: BLE001 - we really do want to catch everything here
            last_err = err
            log(f"  attempt {attempt + 1} for {url} failed: {err}")
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"could not download {url}: {last_err}")


def get_json(filter_name):
    return json.loads(get_text(BASE + filter_name, "application/json"))


HOME_DATE_RE = re.compile(r'class="general-date"[^>]*>\s*<p>\s*([^<]+?)\s*</p>', re.S)
HOME_HIJRI_RE = re.compile(r"class=['\"]scHijriDate['\"][^>]*>\s*([^<]+?)\s*<")


def get_homepage_hijri():
    """Return (iso_date, hijri_text) exactly as shown on GCM's homepage."""
    page = get_text(HOME, "text/html")
    d, h = HOME_DATE_RE.search(page), HOME_HIJRI_RE.search(page)
    if not d or not h:
        raise RuntimeError("could not find the dates on GCM's homepage (layout may have changed)")
    greg = dt.datetime.strptime(" ".join(d.group(1).split()), "%d %B %Y").date()
    hijri = html.unescape(" ".join(h.group(1).split()))
    if not re.match(r"^\d{1,2}\s", hijri) or len(hijri) > 80:
        raise RuntimeError(f"unexpected Hijri text on homepage: {hijri!r}")
    return greg.isoformat(), hijri


def hhmm(value):
    """'13:40:00' -> '13:40'. Returns None if it doesn't look like a time."""
    m = TIME_RE.match(str(value or "").strip())
    if not m:
        return None
    h, mnt = int(m.group(1)), int(m.group(2))
    if h > 23 or mnt > 59:
        return None
    return f"{h:02d}:{mnt:02d}"


def convert_day(raw):
    """Turn one plugin row into our small format. BEGIN times only; Asr = Asr I (mithl 1)."""
    if not isinstance(raw, dict):
        return None, None
    date = str(raw.get("d_date", ""))
    if not DATE_RE.match(date):
        return None, None
    day = {
        "fajr": hhmm(raw.get("fajr_begins")),
        "sunrise": hhmm(raw.get("sunrise")),
        "zuhr": hhmm(raw.get("zuhr_begins")),
        "asr": hhmm(raw.get("asr_mithl_1")),
        "maghrib": hhmm(raw.get("maghrib_begins")),
        "isha": hhmm(raw.get("isha_begins")),
    }
    if any(v is None for v in day.values()):
        return None, None
    order = [day[k] for k in ("fajr", "sunrise", "zuhr", "asr", "maghrib", "isha")]
    if order != sorted(order):  # times must run in order through the day
        return None, None
    return date, day


def nmic_time(value, pm_below):
    """NMIC writes times as 12-hour clock without AM/PM. Add 12 hours where the hour is below pm_below."""
    t = hhmm(value)
    if not t:
        return None
    h = int(t[:2])
    if h < pm_below:
        h += 12
    return f"{h:02d}:{t[3:]}"


def get_nmic_days():
    """All days in NMIC's yearly timetable (the CSV their prayer-times page loads)."""
    page = get_text(NMIC_PAGE, "text/html")
    urls = sorted(set(NMIC_CSV_RE.findall(page)))
    if not urls:
        raise RuntimeError("could not find the timetable file on nmic.co.uk (layout may have changed)")
    out = {}
    for url in urls:
        for r in csv.DictReader(io.StringIO(get_text(url, "text/csv"))):
            try:
                date = dt.date(int(r["YEAR"]), int(r["MONTH"]), int(r["Date"])).isoformat()
            except (KeyError, TypeError, ValueError):
                continue  # blank or summary rows
            d, v = convert_day({
                "d_date": date,
                "fajr_begins": nmic_time(r.get("Fajr start"), 0),
                "sunrise": nmic_time(r.get("Sunrise"), 0),
                "zuhr_begins": nmic_time(r.get("Zuhr start"), 11),
                "asr_mithl_1": nmic_time(r.get("Asr 1 start"), 12),
                "maghrib_begins": nmic_time(r.get("Maghrib start"), 12),
                "isha_begins": nmic_time(r.get("Isha start"), 12),
            })
            if d:
                out[d] = v
    return out


def estimate_from_last_year(iso, known):
    """Times for the same date a year earlier, or None. Corrects for the clocks changing on a different date."""
    date = dt.date.fromisoformat(iso)
    try:
        prev = date.replace(year=date.year - 1)
    except ValueError:  # 29 February
        prev = dt.date(date.year - 1, 2, 28)
    old = known.get(prev.isoformat())
    if not old:
        return None

    def offset(d):
        return dt.datetime(d.year, d.month, d.day, 12, tzinfo=LONDON).utcoffset()

    shift = int((offset(date) - offset(prev)).total_seconds() // 60)
    out = {}
    for k, t in old.items():
        mins = int(t[:2]) * 60 + int(t[3:]) + shift
        out[k] = f"{mins // 60:02d}:{mins % 60:02d}"
    return out


def rows(payload):
    """The plugin wraps its rows in one or two lists; flatten them."""
    out = []
    stack = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            out.append(item)
    return out


def load_existing():
    try:
        with open(OUT, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        pass
    except Exception as err:  # noqa: BLE001
        log(f"Existing file unreadable ({err}); starting fresh.")
    return {}


def main():
    now = dt.datetime.now(LONDON)
    today = now.date()
    # Window to keep: a week back, up to the end of NEXT month.
    first_next = (today.replace(day=1) + dt.timedelta(days=32)).replace(day=1)
    end_next = (first_next + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
    start = today - dt.timedelta(days=KEEP_PAST_DAYS)

    existing = load_existing()
    days = dict(existing.get("days") or {})
    hijri = dict(existing.get("hijri") or {})
    estimated = set(existing.get("estimated") or [])

    new_days = {}
    errors = []

    # 1) Today's feed: today + tomorrow.
    try:
        for r in rows(get_json("today")):
            for candidate in (r, r.get("tomorrow")):
                d, v = convert_day(candidate)
                if d:
                    new_days[d] = v
    except Exception as err:  # noqa: BLE001
        errors.append(str(err))

    # 1b) The Hijri date, read from GCM's homepage so it matches what they display.
    try:
        greg, h = get_homepage_hijri()
        if abs((dt.date.fromisoformat(greg) - today).days) <= 1:
            hijri[greg] = h
        else:
            errors.append(f"homepage showed an old date ({greg}); Hijri not updated")
    except Exception as err:  # noqa: BLE001
        errors.append(str(err))

    # 2) The whole year (covers this month and next month, except across New Year).
    try:
        for r in rows(get_json("year")):
            d, v = convert_day(r)
            if d:
                new_days[d] = v
    except Exception as err:  # noqa: BLE001
        errors.append(str(err))

    # 3) Backup: fill any days GCM didn't give us from NMIC's timetable.
    used_backup = False
    wanted = [(start + dt.timedelta(days=i)).isoformat() for i in range((end_next - start).days + 1)]
    missing = [d for d in wanted if d >= today.isoformat() and d not in new_days and (d not in days or d in estimated)]
    new_estimates = set()
    if missing:
        try:
            nmic = get_nmic_days()
            for d in missing:
                if d in nmic:
                    new_days[d] = nmic[d]
                    used_backup = True
                else:
                    guess = estimate_from_last_year(d, nmic)
                    if guess:
                        new_days[d] = guess
                        new_estimates.add(d)
            if new_estimates:
                log(f"Estimated {len(new_estimates)} day(s) from last year's times ({min(new_estimates)} to {max(new_estimates)}).")
            if not used_backup:
                log(f"Backup nmic.co.uk reached, but it has no times yet for {missing[0]} to {missing[-1]}.")
            else:
                log(f"Filled {sum(d in nmic for d in missing)} day(s) from nmic.co.uk (GCM didn't provide them).")
        except Exception as err:  # noqa: BLE001
            errors.append("backup nmic.co.uk: " + str(err))

    if not new_days:
        log("No usable prayer times were downloaded. Keeping the existing file untouched.")
        for e in errors:
            log("  - " + e)
        return 1

    if today.isoformat() not in new_days and today.isoformat() not in days:
        log("Warning: GCM's feed did not include today's date.")

    days.update(new_days)
    estimated = (estimated - set(new_days)) | new_estimates
    days = {
        d: v for d, v in sorted(days.items())
        if start.isoformat() <= d <= end_next.isoformat()
    }
    hijri = dict(sorted(hijri.items())[-MAX_HIJRI:])

    out = {
        "source": "https://centralmosque.co.uk/prayer-times/",
        "backup_used": used_backup,
        "note": "Begin times only. Asr = Asr I (first Asr time).",
        "updated": now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "hijri": hijri,
        "estimated": sorted(d for d in estimated if d in days),
        "days": days,
    }

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, OUT)  # swap in the new file in one step, so it is never half-written

    log(f"Saved {len(days)} days ({min(days)} to {max(days)}). Hijri today: {hijri.get(today.isoformat(), 'n/a')}")
    if end_next.isoformat() not in days:
        log(f"Note: GCM has not published times up to {end_next} yet (normal near New Year).")
    for e in errors:
        log("Partial problem (the rest was saved): " + e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
