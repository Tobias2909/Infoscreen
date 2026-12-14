#!/usr/bin/env python3
"""ACCESS POINT screen: CPU and RAM of a TP-Link Archer, each as a big number with its own 7-day
strip, and who is connected right now, with how often each dual-band client sat on 5 GHz.

Built to be read at a glance on a 7" panel that shows 1920x1080 at about half size, so nothing
meant to be read is smaller than 28 px. Small print is gone on purpose: uplink speed, channel
changes and a stalled collector only appear, as one warning line, when there is something to say.

Draws only what ap_collect.py (cron, every 15 min) left in this directory. It never talks to the
access point itself, so a render is cheap and can never trip the router's login lock:
  ap_live.json       latest snapshot      ap_history.jsonl   one line per reading, 7 days
  ap_state.json      why the collector failed last, if it did

Device NAMES come from Pi-hole's static DHCP leases, matched by IP address, because the names the
access point shows are whatever the client announced, often just its OS or model. The path of
pihole.toml is machine-local, see ap_config.example.json. No reservation for an address = the
access point's name.

Preview: WK_PNG=1 python3 screens/ap/ap_panel.py
"""
import datetime, json, os, re, sys, time, tomllib
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from zoneinfo import ZoneInfo
from kiosk_common import (PANEL_W, PAD, ACC, FG, SUB, WARN, ERR, SALMON, LINE,
                          FB, FR, F, TZ, load_json, new_canvas, header, finish, ellip, fit_font)

MYDIR = os.path.dirname(os.path.abspath(__file__))
LIVE = os.path.join(MYDIR, "ap_live.json")
HIST = os.path.join(MYDIR, "ap_history.jsonl")
STATE = os.path.join(MYDIR, "ap_state.json")
CONFIG = os.path.join(MYDIR, "ap_config.json")
DEFAULT_TOML = "/etc/pihole/pihole.toml"

CW = PANEL_W - 2 * PAD
ZI = ZoneInfo(TZ)
SPAN = 7 * 86400
GAP = 40 * 60          # readings further apart than this break the line instead of bridging it
STALE = 40 * 60        # two missed 15-minute runs plus a margin
GREEN = (120, 220, 150)
RAMC = (190, 150, 255)
CPU_FILL = (22, 52, 72)
RAM_FILL = (52, 42, 80)
GRAPH_BG = (18, 22, 32)
BAND_COL = {"5G": ACC, "6G": GREEN, "2.4G": SALMON, "wired": SUB, "other": SUB}
BAND_ORDER = {"6G": 0, "5G": 1, "2.4G": 2, "other": 3, "wired": 4}
WIFI = ("2.4G", "5G", "6G")

# layout (panel pixels; the glass shows them at about 0.53x)
ROW_Y = (170, 320)               # CPU row, RAM row
STRIP_X = PAD + 330              # the 7-day strips start right of the big numbers
STRIP_W = CW - 330
STRIP_H = 124
LIST_Y = 520                     # device list, pushed down by ALERT_H when a warning line shows
ALERT_H = 46
LIST_END = 1010                  # last pixel a row may reach; the offline banner owns y >= 1022

IPV4 = re.compile(r"\d{1,3}(\.\d{1,3}){3}")
MAC = re.compile(r"([0-9A-Fa-f*]{2}[:-]){5}[0-9A-Fa-f*]{2}")
LEASE = re.compile(r"infinite|\d+[smhdw]?|ignore", re.I)


# ---- data -----------------------------------------------------------------------------------------
def pihole_names(path):
    """{ip: name} from pihole.toml: dhcp.hosts (dnsmasq dhcp-host syntax, fields in any order,
    e.g. "aa:bb:cc:dd:ee:ff,192.168.1.20,Phone,infinite"), then dns.hosts ("ip name") as a
    fallback. A missing or unreadable file just means no names."""
    try:
        with open(path, "rb") as f:
            c = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    out = {}
    for h in (c.get("dhcp") or {}).get("hosts") or []:
        parts = [p.strip() for p in str(h).split(",")]
        ip = next((p for p in parts if IPV4.fullmatch(p)), None)
        name = next((p for p in parts if p and not IPV4.fullmatch(p) and not MAC.fullmatch(p)
                     and not LEASE.fullmatch(p) and not p.startswith(("id:", "set:", "tag:", "["))), None)
        if ip and name:
            out.setdefault(ip, name)
    for h in (c.get("dns") or {}).get("hosts") or []:
        parts = str(h).split()
        if len(parts) >= 2 and IPV4.fullmatch(parts[0]):
            out.setdefault(parts[0], parts[1])
    return out


def read_history(now):
    out = []
    try:
        with open(HIST) as f:
            for ln in f:
                try:
                    s = json.loads(ln)
                except ValueError:
                    continue          # a line cut short by a write in progress
                if isinstance(s, dict) and isinstance(s.get("t"), (int, float)) and s["t"] >= now - SPAN:
                    out.append(s)
    except OSError:
        pass
    out.sort(key=lambda s: s["t"])
    return out


def span_label(hist, now):
    """('7 d', '7 days') for the stretch of history there is, so a young collector does not
    claim a week it has not seen."""
    span = now - hist[0]["t"] if hist else 0
    if span >= SPAN - 6 * 3600:
        return "7 d", "7 days"
    if span >= 86400:
        n = int(span // 86400)
        return "%d d" % n, "%d day%s" % (n, "s" * (n != 1))
    if span < 3600:
        return "<1 h", ""      # "" = too young to say anything about changes
    n = int(span // 3600)
    return "%d h" % n, "%d hour%s" % (n, "s" * (n != 1))


def channel_changes(hist):
    n, prev = 0, None
    for s in hist:
        ch = tuple(s.get("ch") or ())
        if len(ch) == 2 and all(ch):
            if prev is not None and ch != prev:
                n += sum(a != b for a, b in zip(ch, prev))
            prev = ch
    return n


def band_share(hist):
    """[(key, name, share)] for every Wi-Fi client seen on 5/6 GHz at least once and present
    in at least four readings, worst share first. A 2.4-only client (the bulbs) never shows."""
    per = {}
    for s in hist:
        for d in s.get("dev") or []:
            if len(d) < 4 or d[1] not in WIFI:
                continue
            p = per.setdefault(d[0], [0, 0, d[3]])
            p[1] += 1
            p[0] += d[1] != "2.4G"
            p[2] = d[3] or p[2]
    rows = [(k, nm, n5 / nw, nw) for k, (n5, nw, nm) in per.items() if n5 and nw >= 4]
    rows.sort(key=lambda r: (r[2], -r[3]))
    return [(k, nm, sh) for k, nm, sh, _ in rows]


# ---- formatting -------------------------------------------------------------------------------------
def pct(v):
    return "—" if v is None else "%d %%" % round(v * 100)


def nice(name):
    return name.replace("_", " ")


def dur(s):
    s = int(s)
    if s < 3600:
        return "%d min" % max(1, s // 60)
    if s < 2 * 86400:
        return "%d h %02d" % (s // 3600, s % 3600 // 60)
    return "%d days" % (s // 86400)


def link_text(mbit):
    if not mbit:
        return "down"
    return "%g Gbit/s" % (mbit / 1000) if mbit >= 1000 else "%d Mbit/s" % mbit


def reason_text(state):
    e = state.get("error")
    if e == "locked" and state.get("blocked_until"):
        return "login locked until " + datetime.datetime.fromtimestamp(state["blocked_until"], ZI).strftime("%H:%M")
    return {"web": "someone is logged in to its web page",
            "password": "wrong password in archer_api.json",
            "config": "archer_api.json missing",
            "unreachable": "access point not reachable",
            "read": "a read was refused",
            "login": "login refused (%s)" % state.get("code", "?"),
            "locked": "login locked"}.get(e, "collector not running")


# ---- drawing ----------------------------------------------------------------------------------------
def bars(d, x, y, dbm, s=1.1):
    """Four signal bars with their bottom at y, about 40*s px wide."""
    n = 0 if dbm is None else 4 if dbm >= -50 else 3 if dbm >= -60 else 2 if dbm >= -70 else 1
    col = GREEN if n >= 3 else WARN if n == 2 else ERR
    for i in range(4):
        hgt = (10 + i * 7) * s
        d.rectangle([x + i * 10 * s, y - hgt, x + i * 10 * s + 6 * s, y], fill=col if i < n else LINE)


def midnights(now):
    """Local midnights inside the 7-day window, plus the window edges, oldest first."""
    start = now - SPAN
    day = datetime.datetime.fromtimestamp(start, ZI).replace(hour=0, minute=0, second=0, microsecond=0)
    out = []
    while day.timestamp() < now:
        out.append(day)
        day += datetime.timedelta(days=1)   # wall-clock arithmetic: next midnight even across DST
    return out


def sx(t, now):
    return STRIP_X + (min(max(t, now - SPAN), now) - (now - SPAN)) / SPAN * STRIP_W


def segments(hist):
    seg, out = [], []
    for s in hist:
        if seg and s["t"] - seg[-1]["t"] > GAP:
            out.append(seg)
            seg = []
        seg.append(s)
    return out + ([seg] if seg else [])


def strip(d, y, key, col, fill, hist, now, label):
    """One metric over 7 days. CPU is scaled to its own peak (at least 25 %) so a few percent still
    show a shape; RAM keeps 0..100 % because its level, not its wiggle, is the news."""
    top, bot = y + 4, y + 4 + STRIP_H
    d.rounded_rectangle([STRIP_X, top, STRIP_X + STRIP_W, bot], 8, fill=GRAPH_BG)
    for m in midnights(now)[1:]:
        x = sx(m.timestamp(), now)
        d.line([x, top + 4, x, bot - 4], fill=LINE, width=1)
    vals = [s[key] for s in hist if isinstance(s.get(key), (int, float))]
    scale = min(1.0, max(0.25, max(vals) * 1.15)) if key == "cpu" and vals else 1.0
    base, h = bot - 4, STRIP_H - 10
    for seg in segments(hist):
        pts = [(sx(s["t"], now), base - max(0.0, min(1.0, s[key] / scale)) * h)
               for s in seg if isinstance(s.get(key), (int, float))]
        if len(pts) >= 2:
            d.polygon(pts + [(pts[-1][0], base), (pts[0][0], base)], fill=fill)
            d.line(pts, fill=col, width=4, joint="curve")
        elif pts:
            x0, y0 = pts[0]
            d.ellipse([x0 - 4, y0 - 4, x0 + 4, y0 + 4], fill=col)
    if label:   # on a small plate, so a spike under it cannot eat the text
        w = d.textlength(label, font=F(FR, 28))
        d.rounded_rectangle([STRIP_X + STRIP_W - w - 22, top + 6, STRIP_X + STRIP_W - 6, top + 44], 6, fill=GRAPH_BG)
        d.text((STRIP_X + STRIP_W - 14, top + 10), label, font=F(FR, 28), fill=SUB, anchor="ra")


def metric_rows(d, live, hist, now):
    young = span_label(hist, now)[0]
    young = "" if young == "7 d" else " · " + young
    cpus = [s["cpu"] for s in hist if isinstance(s.get("cpu"), (int, float))]
    mems = [s["mem"] for s in hist if isinstance(s.get("mem"), (int, float))]
    rows = (("CPU", "cpu", ACC, CPU_FILL, "peak %s%s" % (pct(max(cpus)), young) if cpus else ""),
            ("RAM", "mem", RAMC, RAM_FILL, "%d – %s%s" % (round(min(mems) * 100), pct(max(mems)), young) if mems else ""))
    for y, (lbl, key, col, fill, label) in zip(ROW_Y, rows):
        d.text((PAD, y), lbl, font=F(FR, 32), fill=SUB)
        val = pct(live.get(key))
        cpu_hot = key == "cpu" and (live.get(key) or 0) >= 0.8
        d.text((PAD - 4, y + 30), val, font=fit_font(d, val, FB, 96, 60, STRIP_X - PAD - 24),
               fill=WARN if cpu_hot else col)
        strip(d, y, key, col, fill, hist, now, label)
    ms = midnights(now)
    for a, b in zip(ms, ms[1:] + [None]):
        xa = sx(a.timestamp(), now)
        xb = sx(b.timestamp(), now) if b else STRIP_X + STRIP_W
        if xb - xa > 70:
            d.text(((xa + xb) / 2, ROW_Y[1] + 4 + STRIP_H + 10), a.strftime("%a"), font=F(FR, 28), fill=SUB, anchor="ma")


def alerts(live, hist, state, now):
    """(text, colour) of the one warning line, or None when everything is as it should be."""
    parts, col = [], WARN
    age = now - live["t"]
    if age > STALE:
        parts.append("no reading for %s · %s" % (dur(age), reason_text(state)))
    wan = next((p for p in live.get("ports") or [] if p.get("wan")), None)
    if wan and not wan.get("up"):
        parts.append("Pi link down")
        col = ERR
    elif wan and wan.get("speed", 0) < 1000:
        parts.append("Pi link only " + link_text(wan["speed"]))
    n = channel_changes(hist)
    if n:
        parts.append("channel changed %d× in %s" % (n, span_label(hist, now)[1] or "the last hour"))
    return (" · ".join(parts), col) if parts else None


def device_list(d, live, names, hist, y0, stale):
    devs = sorted(live.get("devices") or [], key=lambda x: (
        BAND_ORDER.get(x.get("band"), 3), nice(names.get(x.get("ip")) or x.get("name") or x.get("key", "")).lower()))
    if not devs:
        d.text((PAD, y0), "No device connected", font=F(FR, 40), fill=SUB)
        return

    def fits(step, fs):
        return int((LIST_END - y0 - fs - 8) // step) + 1
    # roomy, then tighter rows at the same size, and only then smaller type
    for step, fs in ((60, 40), (54, 40), (48, 34)):
        n = fits(step, fs)
        if len(devs) <= n:
            break
    more = len(devs) - n + 1 if len(devs) > n else 0
    shares = {k: s for k, _, s in band_share(hist)}
    small = 30 if fs == 40 else 26
    for i, x in enumerate(devs[:n - 1] if more else devs):
        ry = y0 + i * step
        band = x.get("band", "other")
        d.ellipse([PAD, ry + fs * 0.33, PAD + 20, ry + fs * 0.33 + 20], fill=BAND_COL.get(band, SUB))
        right = PAD + CW - 90
        sh = shares.get(x.get("key"))
        if sh is not None:
            txt = "%d %% on 5 GHz" % round(sh * 100)
            d.text((PAD + 830, ry + fs * 0.15), txt, font=F(FR, small), fill=ACC if sh >= 0.8 else WARN if sh >= 0.3 else ERR,
                   anchor="ra")
            right = PAD + 830 - d.textlength(txt, font=F(FR, small)) - 24
        name = nice(names.get(x.get("ip")) or x.get("name") or x.get("key", "?"))
        d.text((PAD + 36, ry), ellip(d, name, F(FR, fs), right - PAD - 36), font=F(FR, fs), fill=SUB if stale else FG)
        if band in WIFI:
            bars(d, PAD + CW - 46 * (fs / 40), ry + fs * 0.95, x.get("sig"), 1.1 * fs / 40)
        else:
            d.text((PAD + CW, ry + fs * 0.15), "LAN", font=F(FB, small - 2), fill=SUB, anchor="ra")
    if more:
        d.text((PAD + 36, y0 + (n - 1) * step), "+ %d more" % more, font=F(FR, fs), fill=SUB)


def render(now=None):
    now = int(now or time.time())
    live = load_json(LIVE)
    live = live if isinstance(live, dict) and isinstance(live.get("t"), (int, float)) else None
    state = load_json(STATE, {}) or {}
    hist = read_history(now)
    names = pihole_names((load_json(CONFIG, {}) or {}).get("pihole_toml") or DEFAULT_TOML)
    img, d = new_canvas()
    header(d, "Access point")
    if not live:
        d.text((PAD, 200), "No reading yet", font=F(FB, 56), fill=FG)
        d.text((PAD, 290), "The collector reads the access point", font=F(FR, 34), fill=SUB)
        d.text((PAD, 336), "every 15 minutes.", font=F(FR, 34), fill=SUB)
        if state.get("error"):
            d.text((PAD, 410), ellip(d, reason_text(state), F(FR, 34), CW), font=F(FR, 34), fill=WARN)
        return img
    metric_rows(d, live, hist, now)
    y0 = LIST_Y
    al = alerts(live, hist, state, now)
    if al:
        txt, col = al
        d.text((PAD, LIST_Y - 8), ellip(d, txt, F(FR, 30), CW), font=F(FR, 30), fill=col)
        y0 += ALERT_H
    device_list(d, live, names, hist, y0, now - live["t"] > STALE)
    return img


if __name__ == "__main__":
    finish("ap", render(), MYDIR)
