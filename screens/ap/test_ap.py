#!/usr/bin/env python3
"""Checks for the access point screen that the live screen cannot show on demand:
   1. Pi-hole name parsing, in every dhcp-host field order
   2. the login gate: a wrong password stops all logins until the secret file changes, a lock
      answer stops them for LOCK_BACKOFF, someone on the web page only costs one run
   3. history trimming
   4. the warning line: silent when all is well, and it names a slow uplink, a channel change and
      a stalled collector
   5. renders: full week, young collector, 12 devices with and without a warning, stale data, no
      data at all; none of them may draw over the offline banner strip at the bottom

Never talks to an access point (archer.Archer is replaced) and never touches the live files:
every path is pointed into a temp dir. Renders land in /tmp/ap_test_*.png for a look.
Run: python3 screens/ap/test_ap.py   (exit 1 on the first failure)
"""
import atexit, json, os, random, shutil, sys, tempfile, time
os.environ.setdefault("INFOSCREEN_NOLOCK", "1")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))
sys.path.insert(0, HERE)
import kiosk_common as kc
import archer
import ap_collect as col
import ap_panel as pan

TMP = tempfile.mkdtemp(prefix="ap_test_")
atexit.register(shutil.rmtree, TMP, True)
for mod in (col, pan):
    mod.LIVE, mod.HIST, mod.STATE = (os.path.join(TMP, n) for n in ("ap_live.json", "ap_history.jsonl", "ap_state.json"))
col.SECRET = os.path.join(TMP, "archer_api.json")
col.LOGIN_LOCK = os.path.join(TMP, "login.lock")
pan.CONFIG = os.path.join(TMP, "ap_config.json")
ok = 0

def check(cond, what):
    global ok
    assert cond, what
    ok += 1

# ---------- 1. names ----------
toml = os.path.join(TMP, "pihole.toml")
with open(toml, "w") as f:
    f.write('[dhcp]\nhosts = ["aa:bb:cc:dd:ee:01,192.0.2.2,Phone_One,infinite", "192.0.2.3,Laptop", '
            '"aa:bb:cc:dd:ee:04,id:*,192.0.2.4,set:iot,Bulb,12h", "aa:bb:cc:dd:ee:05,ignore"]\n'
            '[dns]\nhosts = ["192.0.2.3 laptop-dns", "192.0.2.9 printer"]\n')
names = pan.pihole_names(toml)
check(names == {"192.0.2.2": "Phone_One", "192.0.2.3": "Laptop", "192.0.2.4": "Bulb", "192.0.2.9": "printer"}, names)
check(pan.pihole_names(os.path.join(TMP, "missing.toml")) == {}, "missing toml")
with open(pan.CONFIG, "w") as f:
    json.dump({"pihole_toml": toml}, f)

# ---------- 2. login gate, through main() with a fake access point ----------
class Fake:
    logins = 0
    answer = None
    def __init__(self, host, pw): self.stok = ""
    def login(self):
        Fake.logins += 1
        if Fake.answer:
            raise archer.ArcherError(Fake.answer)
        self.stok = "x"
    def call(self, path, operation="read", **kw):
        return {"admin/status?form=perf": {"cpu_usage": 0.04, "cpu1_usage": 0.05, "cpu2_usage": 0.03, "mem_usage": 0.48},
                "admin/smart_network?form=game_accelerator": [
                    {"deviceName": "phone", "deviceTag": "2.4G", "signal": "-40", "txrate": "114000", "rxrate": "86000",
                     "onlineTime": "2834", "ip": "192.0.2.2", "mac": "AA-BB-CC-DD-EE-01"},
                    {"deviceName": "laptop-os", "deviceTag": "5G", "signal": "0", "ip": "192.0.2.3", "mac": "AA-BB-CC-DD-EE-03"},
                    {"deviceName": "tv", "deviceTag": "wired", "signal": "", "ip": "", "mac": "AA-BB-CC-DD-EE-0A"}],
                "admin/status?form=router": [{"name": "wan", "status": "connected", "speed": 1000, "is_wan": True},
                                             {"name": "lan1", "status": "unconnected", "speed": ""}],
                "admin/status?form=all": {"wireless_2g_current_channel": "9", "wireless_5g_current_channel": "36",
                                          "wireless_5g_htmode": "80", "wireless_2g_psk_key": "SECRET-PSK"},
                "admin/firmware?form=upgrade": {"model": "Archer AX53", "firmware_version": "1.7.1 Build 20260213"},
                }[path]
    def logout(self): self.stok = ""
col.archer.Archer = Fake

def secret(pw):
    with open(col.SECRET, "w") as f:
        json.dump({"host": "192.0.2.1", "password": pw}, f)
    time.sleep(0.01)   # a new mtime_ns for the "file changed" case

def run():
    rc = col.main()
    return rc, kc.load_json(col.STATE, {}) or {}

secret("pw1")
Fake.answer = archer.LOGIN_FAILED
rc, st = run()
check(Fake.logins == 1 and st.get("error") == "password", st)
rc, st = run()
check(Fake.logins == 1, "wrong password must not be retried while the file is unchanged")
secret("pw2")
Fake.answer = archer.USER_CONFLICT
rc, st = run()
check(Fake.logins == 2 and st.get("error") == "web" and "blocked_until" not in st, st)
Fake.answer = archer.MULTIPLE_LOGIN
rc, st = run()
check(Fake.logins == 3 and st.get("error") == "locked" and st["blocked_until"] > time.time() + 7000, st)
Fake.answer = None
rc, st = run()
check(Fake.logins == 3, "no login while locked")
st["blocked_until"] = time.time() - 1
kc.save_json(col.STATE, st)
rc, st = run()
check(Fake.logins == 4 and rc == 0 and st == {}, st)
live = kc.load_json(col.LIVE)
check(live["cpu"] == 0.04 and live["cores"] == [0.05, 0.03] and live["fw"] == "1.7.1" and live["ch5"] == "36", live)
check("SECRET-PSK" not in open(col.LIVE).read() + open(col.HIST).read(), "form=all leaked into a file")
devs = {d["key"]: d for d in live["devices"]}
check(devs["192.0.2.3"]["sig"] is None and devs["AA-BB-CC-DD-EE-0A"]["band"] == "wired", devs)

# ---------- 3. history trimming ----------
now = int(time.time())
with open(col.HIST, "w") as f:
    for t in range(now - 9 * 86400, now, 3600):
        f.write(json.dumps({"t": t}) + "\n")
col.append_history({"t": now}, now)
ts = [json.loads(l)["t"] for l in open(col.HIST)]
check(min(ts) >= now - 7 * 86400 and ts[-1] == now and len(ts) == 7 * 24 + 1, (len(ts), now - min(ts)))
n = len(ts)
col.append_history({"t": now + 1}, now + 1)
check(len(open(col.HIST).readlines()) == n + 1, "no rewrite while the oldest line is inside the window")

# ---------- 4. renders ----------
def synth(days, ndev, missing=(), chswitch=True, wan=1000):
    rnd = random.Random(3)
    devs = [("192.0.2.2", "phone")] + [("192.0.2.%d" % (10 + i), "Device_%d" % i) for i in range(ndev - 1)]
    lines, t = [], now - int(days * 86400)
    while t <= now:
        if not any(a <= t < b for a, b in missing):
            dev = [[ip, "wired" if i == ndev - 1 else ("5G" if (i % 3 == 0 and rnd.random() < 0.6) else "2.4G"),
                    -40 - i, nm] for i, (ip, nm) in enumerate(devs)]
            lines.append({"t": t, "cpu": 0.03 + rnd.random() * 0.1, "mem": 0.47 + rnd.random() * 0.03,
                          "ch": ["9", "36" if chswitch and t < now - 86400 else "44"], "wan": wan, "dev": dev})
        t += 900
    with open(pan.HIST, "w") as f:
        f.writelines(json.dumps(l) + "\n" for l in lines)
    last = lines[-1]
    kc.save_json(pan.LIVE, {"t": last["t"], "cpu": last["cpu"], "mem": last["mem"], "ch24": "9", "ch5": "44",
                            "model": "Archer AX53", "fw": "1.7.1",
                            "ports": [{"name": "wan", "up": wan > 0, "speed": wan, "wan": True}],
                            "devices": [{"key": ip, "ip": ip, "name": nm, "band": b, "sig": s if b != "wired" else None}
                                        for ip, b, s, nm in last["dev"]]})

blank, _ = kc.new_canvas()
bottom = blank.crop((0, 1022, kc.CROP_W, kc.H)).tobytes()
def render(tag, at=None):
    img = pan.render(at or now)
    img.save("/tmp/ap_test_%s.png" % tag)
    check(img.crop((0, 1022, kc.CROP_W, kc.H)).tobytes() == bottom, tag + ": drew over the banner strip")
    return img

def alert(at=None):
    a = pan.alerts(kc.load_json(pan.LIVE), pan.read_history(at or now), kc.load_json(pan.STATE, {}) or {}, at or now)
    return a[0] if a else None

synth(7, 8, missing=[(now - 3 * 86400, now - 3 * 86400 + 5 * 3600)], chswitch=False)
check(alert() is None, "warning line must stay away when all is well: %r" % alert())
render("week_quiet")
synth(7, 8, missing=[(now - 3 * 86400, now - 3 * 86400 + 5 * 3600)])
check(alert() == "channel changed 1× in 7 days", alert())
render("week")
check(pan.channel_changes(pan.read_history(now)) == 1, "channel change count")
check(pan.span_label(pan.read_history(now), now) == ("7 d", "7 days"), "span label")
synth(0.3, 8)
render("young")
check(pan.span_label(pan.read_history(now), now) == ("7 h", "7 hours"), pan.span_label(pan.read_history(now), now))
synth(0.005, 8)                  # a single reading, 7 minutes old
check(pan.span_label(pan.read_history(now), now) == ("<1 h", ""), "first hour label")
render("first_hour")
synth(2, 12, chswitch=False)
render("many")
synth(2, 12, wan=100)
check(alert() == "Pi link only 100 Mbit/s · channel changed 1× in 2 days", alert())
render("many_alert")
synth(2, 8, chswitch=False, wan=0)
check(alert() == "Pi link down", alert())
synth(2, 12)
check(alert(now + 3 * 3600).startswith("no reading for 3 h 00 · collector not running"), alert(now + 3 * 3600))
render("stale", at=now + 3 * 3600)
kc.save_json(pan.STATE, {"error": "locked", "blocked_until": now + 3600})
render("stale_locked", at=now + 3 * 3600)
os.unlink(pan.LIVE)
render("nodata")
print("ok: %d checks, renders in /tmp/ap_test_*.png" % ok)
