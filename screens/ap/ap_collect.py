#!/usr/bin/env python3
"""Collector for the ACCESS POINT screen: one reading of a TP-Link Archer per run.

Run it from the user crontab every 15 minutes, e.g.
    7-59/15 * * * * /usr/bin/python3 /home/<user>/infoscreen/screens/ap/ap_collect.py >/dev/null 2>&1

One run = one login to the access point's web API, four or five reads, one logout. That is about
23 KB, all of it on the LAN, nothing leaves the house. The router itself keeps no history (the
CPU graph on its web page is just the browser polling), so this is where the history comes from.

Reads:   admin/status?form=perf                    cpu_usage, cpu1_usage, cpu2_usage, mem_usage (0..1)
         admin/smart_network?form=game_accelerator  op loadDevice: every client, its band, signal,
                                                     link rate and connected time
         admin/status?form=router                  link state and speed of each wired port
         admin/status?form=all                     only for the current channels -- this answer
                                                     also carries every Wi-Fi password, so it is
                                                     picked apart in memory and never written
         admin/firmware?form=upgrade               model + firmware version, once a day
                                                     (a plain read, it does NOT ask TP-Link online)

Writes (this directory, all gitignored):
  ap_live.json        the latest snapshot, for the panel
  ap_history.jsonl    one line per successful run, trimmed to KEEP_DAYS once a day
  ap_state.json       why the last run failed and the login back-off. Only written when it
                      changes, so a healthy collector does not touch it.
Secret: archer_api.json  {"host": "<ip of the access point>", "password": "<web login password>"}

LOGIN SAFETY. The access point locks its web login for TWO HOURS after it sees two logins at once
("multiple login") or too many wrong passwords ("exceeded max attempts"), and that lock also keeps
the owner out of the web page. Hence:
  * one run at a time across EVERY copy of this repo: flock on a fixed path in /tmp that
    INFOSCREEN_NOLOCK does not switch off
  * never a forced login: someone on the web page ("user conflict") just costs this run
  * a wrong password ("login failed") stops all attempts until archer_api.json changes
  * a lock answer stops all attempts for LOCK_BACKOFF
"""
import fcntl, json, os, signal, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
MYDIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, MYDIR)
from kiosk_common import load_json, save_json, _atomic
import archer

SECRET = os.path.join(MYDIR, "archer_api.json")
LIVE = os.path.join(MYDIR, "ap_live.json")
HIST = os.path.join(MYDIR, "ap_history.jsonl")
STATE = os.path.join(MYDIR, "ap_state.json")
LOGIN_LOCK = "/tmp/infoscreen-ap-login.lock"   # fixed path on purpose, see LOGIN SAFETY

KEEP_DAYS = 7
LOCK_BACKOFF = 2 * 3600 + 15 * 60   # the router says two hours; a margin costs nothing
FW_EVERY = 86400
DEADLINE = 150                      # s for the whole run; each request has its own 8 s timeout
BANDS = ("2.4G", "5G", "6G", "wired")


# ---- parsing (pure, tested in test_ap.py) ------------------------------------------------------
def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_devices(raw):
    """loadDevice list -> [{key, ip, name, band, sig, tx, rx, on}]. key = ip, or the MAC when a
    client has no address yet. sig None = not reported (wired, or the 0 a sleeping client shows)."""
    out = []
    for d in raw or []:
        if not isinstance(d, dict):
            continue
        ip, mac = str(d.get("ip") or ""), str(d.get("mac") or "")
        band = str(d.get("deviceTag") or "")
        sig = _num(d.get("signal"))
        tx, rx, on = _num(d.get("txrate")), _num(d.get("rxrate")), _num(d.get("onlineTime"))
        out.append({
            "key": ip or mac,
            "ip": ip,
            "name": str(d.get("deviceName") or ""),
            "band": band if band in BANDS else "other",
            "sig": int(sig) if sig and band != "wired" else None,
            "tx": int(tx) if tx else None,       # kbit/s
            "rx": int(rx) if rx else None,
            "on": int(on) if on is not None else None,
        })
    return [d for d in out if d["key"]]


def parse_ports(raw):
    return [{"name": str(p.get("name", "")), "up": p.get("status") == "connected",
             "speed": int(_num(p.get("speed")) or 0), "wan": bool(p.get("is_wan")) or p.get("name") == "wan"}
            for p in raw or [] if isinstance(p, dict)]


def pick_channels(all_status):
    """The four fields wanted out of form=all. Everything else in it is dropped right here."""
    g = (all_status or {}).get
    return {"ch24": str(g("wireless_2g_current_channel") or ""), "ch5": str(g("wireless_5g_current_channel") or ""),
            "bw5": str(g("wireless_5g_htmode") or "")}


def history_line(snap):
    wan = next((p for p in snap["ports"] if p["wan"]), None)
    return {"t": snap["t"], "cpu": snap["cpu"], "mem": snap["mem"],
            "ch": [snap["ch24"], snap["ch5"]], "wan": wan["speed"] if wan and wan["up"] else 0,
            "dev": [[d["key"], d["band"], d["sig"], d["name"]] for d in snap["devices"]]}


# ---- login gate (pure, tested in test_ap.py) ------------------------------------------------------
def secret_id(st):
    """Identifies one version of the secret file without keeping anything derived from its content."""
    return [st.st_mtime_ns, st.st_size, st.st_ino]


def gate(state, sid, now):
    """None = go ahead and log in, else the reason this run must not try."""
    if state.get("bad_password") == sid:
        return "password"
    if state.get("blocked_until", 0) > now:
        return "locked"
    return None


def after_login_error(state, code, sid, now):
    """New state after a refused login. Returns (state, error)."""
    s = {k: v for k, v in state.items() if k not in ("error", "code")}
    if code == archer.USER_CONFLICT:
        err = "web"
    elif code == archer.LOGIN_FAILED:
        err, s["bad_password"] = "password", sid
    elif code in (archer.MAX_ATTEMPTS, archer.MULTIPLE_LOGIN):
        err, s["blocked_until"] = "locked", now + LOCK_BACKOFF
    else:
        err = "login"
    s.update(error=err, code=str(code)[:60], since=state.get("since") if state.get("error") == err else now)
    return s, err


# ---- one run -------------------------------------------------------------------------------------
def read_all(cli, live, now):
    perf = cli.call("admin/status?form=perf") or {}
    snap = {"t": now, "cpu": _num(perf.get("cpu_usage")), "mem": _num(perf.get("mem_usage")),
            "cores": [_num(perf[k]) for k in sorted(perf) if k.startswith("cpu") and k != "cpu_usage"]}
    snap["devices"] = parse_devices(cli.call("admin/smart_network?form=game_accelerator", "loadDevice"))
    snap["ports"] = parse_ports(cli.call("admin/status?form=router"))
    a = cli.call("admin/status?form=all")
    snap.update(pick_channels(a))
    del a
    if now - (live.get("fw_t") or 0) > FW_EVERY or not live.get("fw"):
        fw = cli.call("admin/firmware?form=upgrade") or {}
        snap.update(model=str(fw.get("model") or ""), fw=str(fw.get("firmware_version") or "").split(" ")[0],
                    fw_t=now)
    else:
        snap.update(model=live.get("model", ""), fw=live.get("fw", ""), fw_t=live.get("fw_t"))
    return snap


def append_history(line, now):
    """Append one line; once the oldest line is a day past KEEP_DAYS, rewrite without the old
    ones. So the file is rewritten about once a day, not on every run (SD card)."""
    with open(HIST, "a") as f:
        f.write(json.dumps(line, separators=(",", ":")) + "\n")
    try:
        with open(HIST) as f:
            first = json.loads(f.readline())
        if first["t"] >= now - (KEEP_DAYS + 1) * 86400:
            return
        keep = []
        with open(HIST) as f:
            for ln in f:
                try:
                    if json.loads(ln)["t"] >= now - KEEP_DAYS * 86400:
                        keep.append(ln if ln.endswith("\n") else ln + "\n")
                except (ValueError, KeyError, TypeError):
                    pass
        _atomic(HIST, "".join(keep).encode())
    except (OSError, ValueError, KeyError, TypeError):
        pass


def save_state(old, new):
    if new != old:
        save_json(STATE, new)


def _deadline(sig, frame):
    raise SystemExit(f"ap_collect: run exceeded {DEADLINE} s, aborting")


def main():
    # Own handler, because kiosk_common installs none under INFOSCREEN_NOLOCK, and the default
    # SIGALRM action would kill the process without the logout in the finally below.
    signal.signal(signal.SIGALRM, _deadline)
    signal.alarm(DEADLINE)
    try:
        return _run()
    finally:
        signal.alarm(0)


def _run():
    lock = open(LOGIN_LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("ap_collect: another run is logged in, skipping", file=sys.stderr)
        return 0
    now = int(time.time())
    state = load_json(STATE, {}) or {}
    try:
        st = os.stat(SECRET)
        cfg = load_json(SECRET, {}) or {}
        host, pw = cfg["host"], cfg["password"]
    except (OSError, KeyError, TypeError):
        save_state(state, dict(state, error="config", code="archer_api.json missing or incomplete"))
        print("ap_collect: archer_api.json missing or incomplete", file=sys.stderr)
        return 1
    sid = secret_id(st)
    why = gate(state, sid, now)
    if why:
        save_state(state, dict(state, error=why))
        print(f"ap_collect: not logging in ({why})", file=sys.stderr)
        return 0
    live = load_json(LIVE, {}) or {}
    cli = archer.Archer(host, pw)
    try:
        try:
            cli.login()
        except archer.ArcherError as e:
            new, err = after_login_error(state, e.code, sid, now)
            save_state(state, new)
            print(f"ap_collect: login refused ({err}: {e.code})", file=sys.stderr)
            return 0
        snap = read_all(cli, live, now)
    except archer.ArcherError as e:
        save_state(state, dict(state, error="read", code=str(e.code)[:60]))
        print(f"ap_collect: read failed ({e.code})", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError) as e:   # URLError, timeouts, bad JSON
        save_state(state, dict(state, error="unreachable", code=type(e).__name__))
        print(f"ap_collect: access point not reachable ({type(e).__name__})", file=sys.stderr)
        return 1
    finally:
        try:
            cli.logout()
        except Exception:
            pass   # the session times out on its own; the next run may then see "user conflict" once
    save_json(LIVE, snap)
    append_history(history_line(snap), now)
    # success clears the error but keeps nothing else: the back-off and the bad-password mark
    # only ever matter while they are still in force
    save_state(state, {})
    return 0


if __name__ == "__main__":
    sys.exit(main())
