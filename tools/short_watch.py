#!/usr/bin/env python3
"""Watch the .bgra files mpv mmaps and report any moment the VISIBLE file is shorter
than the byte count mpv's overlay-add maps (offset + h*stride). A short file = SIGBUS.

  python3 tools/short_watch.py [seconds]
"""
import glob, os, sys, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WATCH = {f: 1190 * 1080 * 4 for f in glob.glob(ROOT + "/screens/*/panel.bgra")}
WATCH[ROOT + "/dim.bgra"] = 1920 * 1080 * 4
WATCH[ROOT + "/temp.bgra"] = 364 * 64 * 4
# the alert strips only exist once they have been shown, so watch them only if they do
for name, size in (("banner", 1190 * 58), ("notice_media", 730 * 58), ("notice_render", 1190 * 44)):
    if os.path.exists(f"{ROOT}/{name}.bgra"):
        WATCH[f"{ROOT}/{name}.bgra"] = size * 4

dur = float(sys.argv[1]) if len(sys.argv) > 1 else 45.0
t0 = time.monotonic()
hits = []
prev = {}
samples = 0
while time.monotonic() - t0 < dur:
    samples += 1
    for p, want in WATCH.items():
        try:
            st = os.stat(p)
        except FileNotFoundError:
            hits.append((time.monotonic() - t0, p, -1, 0, want))
            continue
        key = (st.st_ino, st.st_size)
        if prev.get(p) != key:
            prev[p] = key
            if st.st_size < want:
                hits.append((time.monotonic() - t0, p, st.st_size, st.st_ino, want))
    time.sleep(0.002)

print(f"samples={samples} short_events={len(hits)}")
for t, p, size, ino, want in hits[:60]:
    print(f"  +{t:6.2f}s  {os.path.relpath(p, ROOT):28s} size={size:>9} (want {want}) ino={ino}")
