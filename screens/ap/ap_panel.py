#!/usr/bin/env python3
"""ACCESS POINT screen: CPU and RAM of a TP-Link Archer over the last 7 days, how many devices
sat on which band, and who is connected right now.

Draws only what ap_collect.py (cron, every 15 min) left in this directory. It never talks to the
access point itself, so a render is cheap and can never trip the router's login lock:
  ap_live.json       latest snapshot      ap_history.jsonl   one line per reading, 7 days
  ap_state.json      why the collector failed last, if it did

Device NAMES come from Pi-hole's static DHCP leases, matched by IP address, because the names
the access point shows are whatever the client announced, often just its OS or model. The path of pihole.toml is machine-local, see ap_config.example.json. No
reservation for an address = the access point's name.

Preview: WK_PNG=1 python3 screens/ap/ap_panel.py
"""
import datetime, json, math, os, re, sys, time, tomllib
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from zoneinfo import ZoneInfo
from kiosk_common import (H, PANEL_W, PAD, ACC, FG, SUB, WARN, ERR, SALMON, CARD, LINE,
                          FB, FR, F, TZ, load_json, new_canvas, header, finish, ellip)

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
RAM_FILL = (52, 42, 80)
GRAPH_BG = (18, 22, 32)
BAND_COL = {"5G": ACC, "6G": GREEN, "2.4G": SALMON, "wired": SUB, "other": SUB}
BAND_TXT = {"5G": "5 GHz", "6G": "6 GHz", "2.4G": "2.4 GHz", "wired": "LAN", "other": "?"}
BAND_ORDER = {"6G": 0, "5G": 1, "2.4G": 2, "other": 3, "wired": 4}
WIFI = ("2.4G", "5G", "6G")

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
def bars(d, x, y, dbm):
    """Four signal bars, 25 px wide."""
    n = 0 if dbm is None else 4 if dbm >= -50 else 3 if dbm >= -60 else 2 if dbm >= -70 else 1
    col = GREEN if n >= 3 else WARN if n == 2 else ERR
    for i in range(4):
        hgt = 7 + i * 5
        d.rectangle([x + i * 7, y + 22 - hgt, x + i * 7 + 4, y + 22], fill=col if i < n else LINE)


def chip(d, x, y, band, w=92):
    col = BAND_COL.get(band, SUB)
    d.rounded_rectangle([x, y, x + w, y + 30], 15, fill=CARD, outline=col, width=2)
    d.text((x + w / 2, y + 15), BAND_TXT.get(band, band), font=F(FB, 17), fill=col, anchor="mm")


def legend(d, y, items):
    lx = PANEL_W - PAD
    for txt, col in reversed(items):
        w = d.textlength(txt, font=F(FR, 22))
        d.text((lx - w, y), txt, font=F(FR, 22), fill=col)
        d.rectangle([lx - w - 26, y + 6, lx - w - 10, y + 18], fill=col)
        lx -= w + 46


def tiles(d, live, hist, now):
    y, tw = 168, CW / 3
    short = span_label(hist, now)[0]
    cpus = [s["cpu"] for s in hist if isinstance(s.get("cpu"), (int, float))]
    mems = [s["mem"] for s in hist if isinstance(s.get("mem"), (int, float))]
    devs = live.get("devices") or []
    cnt = {b: sum(1 for x in devs if x.get("band") == b) for b in BAND_COL}
    wifi = ["%d × %s" % (cnt[b], b[:-1]) for b in WIFI if cnt[b]]
    if wifi:
        wifi[-1] += " GHz"
    parts = wifi + (["%d LAN" % cnt["wired"]] if cnt["wired"] else []) + (["%d other" % cnt["other"]] if cnt["other"] else [])
    cpu = live.get("cpu")
    rows = [
        ("CPU", pct(cpu), "%s avg %s · peak %s" % (short, pct(sum(cpus) / len(cpus)), pct(max(cpus))) if cpus else "",
         WARN if cpu is not None and cpu >= 0.8 else ACC),
        ("RAM", pct(live.get("mem")), "%s range %s – %s" % (short, pct(min(mems)), pct(max(mems))) if mems else "", RAMC),
        ("Devices", str(len(devs)), " · ".join(parts), FG),
    ]
    for i, (lbl, val, sub, col) in enumerate(rows):
        x = PAD + i * tw
        d.text((x, y), lbl, font=F(FR, 26), fill=SUB)
        d.text((x, y + 32), val, font=F(FB, 64), fill=col)
        d.text((x, y + 108), ellip(d, sub, F(FR, 21), tw - 16), font=F(FR, 21), fill=SUB)


def day_grid(d, y0, y1, now, labels=True):
    start = now - SPAN
    day = datetime.datetime.fromtimestamp(start, ZI).replace(hour=0, minute=0, second=0, microsecond=0)

    def X(t):
        return PAD + (min(max(t, start), now) - start) / SPAN * CW
    while day.timestamp() < now:
        nxt = day + datetime.timedelta(days=1)   # wall-clock arithmetic: next midnight even across DST
        a, b = X(day.timestamp()), X(nxt.timestamp())
        if day.timestamp() > start:
            d.line([a, y0, a, y1], fill=LINE, width=1)
        if labels and b - a > 60:
            d.text(((a + b) / 2, y1 + 6), day.strftime("%a"), font=F(FR, 20), fill=SUB, anchor="ma")
        day = nxt


def segments(hist):
    seg, out = [], []
    for s in hist:
        if seg and s["t"] - seg[-1]["t"] > GAP:
            out.append(seg)
            seg = []
        seg.append(s)
    return out + ([seg] if seg else [])


def cpu_ram_graph(d, hist, now, y=352, gh=140):
    d.text((PAD, y - 34), "CPU and RAM · last 7 days", font=F(FR, 24), fill=SUB)
    legend(d, y - 32, [("CPU", ACC), ("RAM", RAMC)])
    d.rounded_rectangle([PAD, y, PAD + CW, y + gh], 6, fill=GRAPH_BG)
    d.line([PAD + 4, y + gh / 2, PAD + CW - 4, y + gh / 2], fill=(30, 36, 48), width=1)
    day_grid(d, y, y + gh, now)
    start, base = now - SPAN, y + gh - 2

    def pts(seg, k):
        return [(PAD + (s["t"] - start) / SPAN * CW, base - max(0.0, min(1.0, s[k])) * (gh - 4))
                for s in seg if isinstance(s.get(k), (int, float))]
    for seg in segments(hist):
        ram, cpu = pts(seg, "mem"), pts(seg, "cpu")
        for line, col, fill in ((ram, RAMC, RAM_FILL), (cpu, ACC, None)):
            if len(line) >= 2:
                if fill:
                    d.polygon(line + [(line[-1][0], base), (line[0][0], base)], fill=fill)
                d.line(line, fill=col, width=2)
            elif line:
                x0, y0 = line[0]
                d.ellipse([x0 - 2, y0 - 2, x0 + 2, y0 + 2], fill=col)
    d.text((PAD + 10, y + 6), "100 %", font=F(FR, 18), fill=SUB)
    d.text((PAD + 10, y + gh / 2 - 22), "50 %", font=F(FR, 18), fill=SUB)


def device_history(d, hist, now, y=572, gh=64):
    d.text((PAD, y - 34), "Devices online · last 7 days", font=F(FR, 24), fill=SUB)
    bands = [b for b in ("2.4G", "5G", "6G", "wired") if b != "6G" or any(
        x[1] == "6G" for s in hist for x in s.get("dev") or [] if len(x) > 1)]
    legend(d, y - 32, [(BAND_TXT[b], BAND_COL[b]) for b in bands])
    d.rounded_rectangle([PAD, y, PAD + CW, y + gh], 6, fill=GRAPH_BG)
    start, cols = now - SPAN, 168
    buckets = [[] for _ in range(cols)]
    for s in hist:
        i = int((s["t"] - start) // 3600)
        if 0 <= i < cols:
            buckets[i].append(s)
    avgs = []
    for b in buckets:          # mean count per band over the readings of that hour
        avgs.append({k: sum(sum(1 for x in s.get("dev") or [] if len(x) > 1 and x[1] == k) for s in b) / len(b)
                     for k in bands} if b else None)
    top = max([5] + [sum(a.values()) + 1 for a in avgs if a])
    cw = CW / cols
    for i, a in enumerate(avgs):
        if not a:
            continue
        yy = y + gh - 2
        for k in bands:
            hgt = a[k] / top * (gh - 6)
            if hgt >= 0.5:
                d.rectangle([PAD + i * cw + 1, yy - hgt, PAD + (i + 1) * cw - 1, yy], fill=BAND_COL[k])
                yy -= hgt
    day_grid(d, y, y + gh, now, labels=False)


def share_line(d, hist, names, y=652):
    rows = band_share(hist)
    if not rows:
        return
    lbl = "on 5 GHz this week"
    x, right = PAD, PAD + CW
    d.text((x, y), lbl, font=F(FR, 22), fill=SUB)
    x += d.textlength(lbl, font=F(FR, 22)) + 22
    for key, name, f in rows:
        nm, val = nice(names.get(key) or name or key), "%d %%" % round(f * 100)
        w = d.textlength(nm, font=F(FR, 22)) + 8 + d.textlength(val, font=F(FB, 22))
        if x + w > right:
            continue           # sorted worst first, so the ones dropped are the healthy ones
        col = ACC if f >= 0.8 else WARN if f >= 0.3 else ERR
        d.text((x, y), nm, font=F(FR, 22), fill=FG)
        d.text((x + w - d.textlength(val, font=F(FB, 22)), y), val, font=F(FB, 22), fill=col)
        x += w + 26


def device_grid(d, live, names, title, y=712):
    devs = sorted(live.get("devices") or [], key=lambda x: (
        BAND_ORDER.get(x.get("band"), 3), nice(names.get(x.get("ip")) or x.get("name") or x.get("key", "")).lower()))
    rows = min(5, max(4, math.ceil(len(devs) / 2)))
    shown = devs[:rows * 2]
    hidden = len(devs) - len(shown)
    d.text((PAD, y), title + (" · %d more not shown" % hidden if hidden else ""), font=F(FB, 34), fill=FG)
    if not devs:
        d.text((PAD, y + 56), "no device connected", font=F(FR, 26), fill=SUB)
        return
    step, fs = (44, 28) if rows == 4 else (38, 26)
    colw = CW / 2
    for i, x in enumerate(shown):
        cx = PAD + (i // rows) * colw
        ry = y + 52 + (i % rows) * step
        band = x.get("band", "other")
        chip(d, cx, ry + 2, band)
        name = nice(names.get(x.get("ip")) or x.get("name") or x.get("key", "?"))
        d.text((cx + 100, ry), ellip(d, name, F(FR, fs), colw - 230), font=F(FR, fs), fill=FG)
        if band in WIFI:
            sig = x.get("sig")
            bars(d, cx + colw - 120, ry + 6, sig)
            d.text((cx + colw - 20, ry + 4), "%d" % sig if sig is not None else "—", font=F(FR, 24), fill=SUB, anchor="ra")


def footer(d, live, hist, state, now):
    fy = H - 100
    d.line([PAD, fy - 14, PANEL_W - PAD, fy - 14], fill=LINE, width=1)
    if not live:
        return          # the body already says why there is nothing
    left = ""
    if live:
        wan = next((p for p in live.get("ports") or [] if p.get("wan")), None)
        model = re.sub(r"^Archer\s+", "", live.get("model") or "")
        parts = []
        if wan:
            parts.append("Pi link " + link_text(wan["speed"] if wan.get("up") else 0))
        if model or live.get("fw"):
            parts.append(" ".join(p for p in (model, "fw " + live["fw"] if live.get("fw") else "") if p))
        left = " · ".join(parts)
        col = SUB if not wan or (wan.get("up") and wan.get("speed", 0) >= 1000) else WARN if wan.get("up") else ERR
        d.text((PAD, fy), left, font=F(FR, 22), fill=SUB)
        if wan and col != SUB:   # only the link part changes colour
            d.text((PAD, fy), "Pi link " + link_text(wan["speed"] if wan.get("up") else 0), font=F(FR, 22), fill=col)
    maxw = CW - (d.textlength(left, font=F(FR, 22)) + 40 if left else 0)
    age = now - live["t"] if live else None
    if age is None or age > STALE:
        txt = ("no reading for %s · " % dur(age) if age is not None else "") + reason_text(state)
        col = WARN
    else:
        long = span_label(hist, now)[1]
        n = channel_changes(hist)
        txt = "channel %s and %s" % (live.get("ch24") or "?", live.get("ch5") or "?")
        if long:
            txt += " · " + ("changed %d× in %s" % (n, long) if n else "no change in " + long)
        col = SUB
    d.text((PANEL_W - PAD, fy), ellip(d, txt, F(FR, 22), maxw), font=F(FR, 22), fill=col, anchor="ra")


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
        d.text((PAD, 200), "No reading yet", font=F(FB, 44), fill=FG)
        d.text((PAD, 270), "ap_collect.py reads the access point every 15 minutes.", font=F(FR, 26), fill=SUB)
        d.text((PAD, 310), ellip(d, reason_text(state) if state.get("error") else "Waiting for its first run.",
                                 F(FR, 26), CW), font=F(FR, 26), fill=WARN if state.get("error") else SUB)
    else:
        tiles(d, live, hist, now)
        cpu_ram_graph(d, hist, now)
        device_history(d, hist, now)
        share_line(d, hist, names)
        title = "Connected now" if now - live["t"] <= STALE else \
            "Connected at " + datetime.datetime.fromtimestamp(live["t"], ZI).strftime("%H:%M")
        device_grid(d, live, names, title)
    footer(d, live, hist, state, now)
    return img


if __name__ == "__main__":
    finish("ap", render(), MYDIR)
