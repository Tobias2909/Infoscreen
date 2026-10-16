#!/usr/bin/env python3
"""Render the live CPU temp to a tiny temp.bgra badge (top-right). The lua overlays it as id 1
(UNDER the full-screen dim id 2) and refreshes it every 60 s, so the temp is ONE live source,
identical on every screen, instead of a value baked into each panel at its own render time.
Written atomically (overlay-add reads whole files -> a truncated read = SIGBUS).

Write gate: the badge only ever shows a whole degree, so re-encoding the same number is 93 KB of
SD writes for pixels nobody could tell apart. Same gate as the shared dim.bgra uses: remember the
value in temp_value.txt and skip the write while it is unchanged. The lua's overlay-add still
runs after every tick, it just re-maps the same file."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from PIL import Image, ImageDraw
from kiosk_common import FR, F, SUB, _atomic

DIR = os.path.dirname(os.path.abspath(__file__))
W, H = 364, 64
OUT = DIR + "/temp.bgra"
STATE = DIR + "/temp_value.txt"


def cpu_temp():
    """Whole degrees C from the SoC sensor. Same reading `vcgencmd measure_temp` prints, without
    forking a process every minute."""
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return round(int(f.read()) / 1000)
    except (OSError, ValueError):
        return None


t = cpu_temp()
cur = "" if t is None else str(t)
try:                                               # unchanged AND the bitmap is intact -> skip
    with open(STATE) as f:
        if f.read().strip() == cur and os.path.getsize(OUT) == W * H * 4:
            raise SystemExit(0)
except (OSError, ValueError):
    pass                                           # no/garbage state file, or badge missing

img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
if t is not None:
    d.text((360, 8), f"CPU {t}°C", font=F(FR, 34), fill=SUB + (255,), anchor="ra")

_atomic(OUT, img.tobytes("raw", "BGRA"))
_atomic(STATE, (cur + "\n").encode())              # only after the bitmap really landed
