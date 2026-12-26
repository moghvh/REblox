"""Stub port: evaluates the motion spec carried in the case (stdin) at the case's times.
Linear (no amplitude) or sine: p = o + f*speed*(t-t0) + rot90(f)*A*sin(2*pi*freq_hz*(t-t0)+phi).
argv: [--bias-speed X] makes a deliberately wrong port."""
import json, math, sys

case = json.load(sys.stdin)
sc = case["scenario"]
sp = sc["spec"]
bias = float(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[1] == "--bias-speed" else 1.0
speed = sp["speed"] * bias
t0 = sp.get("t0", 0.0)
inst = sc.get("instance") or {}
# shared spec has "angle", or (per-instance heading from a static field) instance angle + shared offset
ang = sp["angle"] if "angle" in sp else inst["angle"] + sp.get("angle_offset", 0.0)
fx, fy = math.cos(ang), math.sin(ang)
ax = sc.get("axes", [0, 1])
origin = list(sc["origin"]) + [0.0] * (3 - len(sc["origin"]))
amp = sp.get("amplitude", 0.0)
w = 2 * math.pi * sp.get("freq_hz", 0.0)
phi = sp.get("phi", 0.0)
trace = []
for t in sc["times"]:
    a = speed * (t - t0)
    p = amp * math.sin(w * (t - t0) + phi)
    pos = list(origin[:3])
    pos[ax[0]] += fx * a - fy * p
    pos[ax[1]] += fy * a + fx * p
    trace.append({"t": t, sc["pos_field"]: pos})
print(json.dumps({"trace": trace, "tapeUsed": 0}))
