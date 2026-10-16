#!/usr/bin/env python3
"""Calendar row-building tests (band_rows). No network, no rendering.

The main case is one a real feed produces a couple of times a month: an all-day event that
started days ago and is still running (a trip, a holiday). recurring_ical_events returns it
because it overlaps the window, and it used to be listed under its long-gone start date, above
Today. Timed events behave differently: with date bounds the library only returns those that
START inside the window, so an overnight event from yesterday never arrives at all.

Run: python3 test_band_rows.py   (re-execs into the venv, the same way the screen does)
"""
import datetime, os, sys

os.environ.setdefault("INFOSCREEN_NOLOCK", "1")     # do not fight the live renderer for the lock
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import calendar_panel as cp
import icalendar

D = datetime.timedelta
now = datetime.datetime.now(cp.TZI).replace(hour=12, minute=0, second=0, microsecond=0)
today = now.date()


def at(day, hour):
    return datetime.datetime.combine(day, datetime.time(hour), cp.TZI)


def feed(*events):
    cal = icalendar.Calendar()
    for i, (summary, start, end) in enumerate(events):
        e = icalendar.Event()
        e.add("uid", "t%d@test" % i)
        e.add("summary", summary)
        e.add("dtstart", start)
        e.add("dtend", end)
        cal.add_component(e)
    return icalendar.Calendar.from_ical(cal.to_ical())   # round-trip, like a fetched .ics


rows = cp.band_rows([feed(
    ("Trip",  today - D(days=2), today + D(days=2)),     # all-day, started two days ago
    ("Party", at(today - D(days=1), 22), at(today, 4)),  # overnight, from yesterday
    ("Standup", at(today, 8), at(today, 9)),             # this morning, already over
    ("Lunch", at(today, 13), at(today, 14)),             # later today
    ("Dentist", at(today + D(days=1), 9), at(today + D(days=1), 10)),
)], "ok", now)

heads = [p for t, p in rows if t == "day"]
under = {}                                               # event title -> the header above it
cur = None
for t, p in rows:
    if t == "day":
        cur = p
    elif t == "ev":
        under[p["title"]] = cur

fails = []
def check(name, cond):
    print("%-4s %s" % ("OK" if cond else "FAIL", name))
    if not cond:
        fails.append(name)

check("first header is Today", heads[:1] == ["Today"])
check("no header carries a past date",
      (today - D(days=2)).strftime("%a %d %b") not in heads and
      (today - D(days=1)).strftime("%a %d %b") not in heads)
check("running all-day event sits under Today", under.get("Trip") == "Today")
check("this morning's event that ended is gone", "Standup" not in under)
# library behaviour, pinned: if an update ever starts returning it, not_over() must keep it out
check("overnight event from yesterday is not listed", "Party" not in under)
check("later-today event kept under Today", under.get("Lunch") == "Today")
check("tomorrow's event under Tomorrow", under.get("Dentist") == "Tomorrow")

print("\nband rows:", "PASS" if not fails else "FAIL (%d)" % len(fails))
sys.exit(1 if fails else 0)
