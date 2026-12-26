"""Generic motion-model fitting (no game constants). Positions are 2D slices of vector fields.

Models
  linear: p(t) = p0 + v t                                (angle = atan2 of the direction)
  sine:   p(t) = o + f s (t - t0) + p_hat A sin(w (t - t0) + phi),  p_hat = rot90(f)
The forward axis f of the sine model is found by the physics constraint (along-axis motion is
linear in t) with an angle search, not PCA, which tilts on waves shorter than one cycle.
The phase is always free and reported relative to t0 (phi), never relative to absolute t.

Both fits are robust: an iterative MAD clip (default 3 passes, 4.5 scaled-MAD) drops outlier
samples; the result reports n_outliers / outlier_indices and a "warnings" list.
"""
from __future__ import annotations

import math

import numpy as np

CLIP_K = 4.5
CLIP_PASSES = 3
MAX_CLIP_FRAC = 0.25


def origin_vec(origin, axes=(0, 1)) -> np.ndarray:
    """origin with 2 values (already in `axes` order) or 3 values (indexed by axes)."""
    o = [float(x) for x in origin]
    if len(o) == len(axes):
        return np.array(o, dtype=float)
    if len(o) > max(axes):
        return np.array([o[a] for a in axes], dtype=float)
    raise ValueError(f"origin needs 2 or 3 values, got {len(o)}")


def _arrays(samples, pos_field, t_field, axes=(0, 1)):
    t = np.array([float(s[t_field]) for s in samples], dtype=float)
    P = np.array([[float(s[pos_field][a]) for a in axes] for s in samples], dtype=float)
    if len(t) < 4:
        raise ValueError("need at least 4 samples to fit")
    return t, P


def _stats(res: np.ndarray, mask=None) -> dict:
    n = np.linalg.norm(res, axis=1)
    if mask is not None:
        n = n[mask]
    return {"rms": float(math.sqrt(np.mean(n ** 2))), "max": float(n.max())}


def _robust(fit_fn, n: int, scale_floor: float, robust: bool, min_keep: int,
            k: float = CLIP_K, passes: int = CLIP_PASSES):
    """fit_fn(mask) -> (state, res_norm over ALL samples). Iterative MAD clip on the norms."""
    mask = np.ones(n, dtype=bool)
    state, rn = fit_fn(mask)
    if not robust:
        return state, rn, mask
    for _ in range(passes):
        med = float(np.median(rn[mask]))
        mad = float(np.median(np.abs(rn[mask] - med))) * 1.4826
        scale = max(mad, 0.25 * med, scale_floor)
        new = rn <= med + k * scale
        if new.sum() < max(min_keep, n * (1 - MAX_CLIP_FRAC)) or (new == mask).all():
            break
        mask = new
        state, rn = fit_fn(mask)
    return state, rn, mask


def _common(out: dict, mask: np.ndarray, rn: np.ndarray, res: np.ndarray, warnings: list) -> dict:
    idx = [int(i) for i in np.flatnonzero(~mask)]
    out.update({"n": int(len(mask)), "n_used": int(mask.sum()), "n_outliers": len(idx),
                "outlier_indices": idx, "residual": _stats(res, mask), "warnings": warnings,
                "_res": rn})
    return out


def fit_linear(samples, pos_field, t_field, origin=None, axes=(0, 1), robust=True) -> dict:
    t, P = _arrays(samples, pos_field, t_field, axes)
    A = np.stack([np.ones_like(t), t], axis=1)

    def fn(m):
        coef, *_ = np.linalg.lstsq(A[m], P[m], rcond=None)
        return coef, np.linalg.norm(P - A @ coef, axis=1)

    coef, rn, mask = _robust(fn, len(t), 1e-6 * (1 + float(np.ptp(P))), robust, 4)
    p0, v = coef[0], coef[1]
    res = P - A @ coef
    speed = float(np.linalg.norm(v))
    d = v / speed if speed > 0 else np.zeros(2)
    t0 = None
    if origin is not None and speed > 0:
        t0 = float(-np.dot(p0 - origin_vec(origin, axes), d) / speed)
    out = {"model": "linear", "speed": speed, "t0": t0, "direction": d.tolist(),
           "angle": float(math.atan2(d[1], d[0]) % (2 * math.pi)) if speed > 0 else None,
           "p0": p0.tolist(), "velocity": v.tolist(), "n_params": 4}
    return _common(out, mask, rn, res, [])


def _along_sse(theta, t, Q, speed):
    """Along-axis SSE for angles theta (K,). Q = P - origin (n,2)."""
    f = np.stack([np.cos(theta), np.sin(theta)], axis=1)
    a = Q @ f.T  # (n,K)
    if speed is not None:
        r = a - speed * t[:, None]
        r = r - r.mean(0)
    else:
        tc = t - t.mean()
        ac = a - a.mean(0)
        slope = (tc[:, None] * ac).sum(0) / (tc ** 2).sum()
        r = ac - tc[:, None] * slope
    return (r ** 2).sum(0)


def _perp_design(t, w, const):
    cols = [np.sin(w * t), np.cos(w * t)]
    if const:
        cols.append(np.ones_like(t))
    return np.stack(cols, axis=1)


def _perp_fit(t, q, w, const):
    D = _perp_design(t, w, const)
    c, *_ = np.linalg.lstsq(D, q, rcond=None)
    r = q - D @ c
    return float((r ** 2).sum()), c, r


def _best_theta(t, Q, speed, lo=0.0, hi=2 * math.pi, k=1440, rounds=4):
    for _ in range(rounds):
        th = np.linspace(lo, hi, k, endpoint=False)
        sse = _along_sse(th, t, Q, speed)
        i = int(np.argmin(sse))
        step = (hi - lo) / k
        lo, hi = th[i] - 2 * step, th[i] + 2 * step
        k = 81
    return float(th[i])


def _sine_core(t, Q, speed, const, lo, hi):
    """Fit on (t, Q); returns the parameter state."""
    theta = _best_theta(t, Q, speed)

    def perp_sse_at(th, w):
        q = Q @ np.array([-math.sin(th), math.cos(th)])
        return _perp_fit(t, q, w, const)[0]

    def best_w(th):
        grid = np.linspace(lo, hi, 4000)
        vals = [perp_sse_at(th, w) for w in grid]
        i = int(np.argmin(vals))
        step = grid[1] - grid[0]
        a, b = max(lo, grid[i] - 2 * step), min(hi, grid[i] + 2 * step)
        for _ in range(3):
            g = np.linspace(a, b, 101)
            v = [perp_sse_at(th, w) for w in g]
            j = int(np.argmin(v))
            s = g[1] - g[0]
            a, b = g[j] - 2 * s, g[j] + 2 * s
        return float(g[j])

    w = best_w(theta)
    # polish the axis with the full (along + perp) objective at the found frequency
    ths = theta + np.linspace(-0.01, 0.01, 101)
    tot = [_along_sse(np.array([x]), t, Q, speed)[0] + perp_sse_at(x, w) for x in ths]
    theta = float(ths[int(np.argmin(tot))])
    w = best_w(theta)
    f = np.array([math.cos(theta), math.sin(theta)])
    ph = np.array([-math.sin(theta), math.cos(theta)])
    along, q = Q @ f, Q @ ph
    if speed is not None:
        s_fit = float(speed)
        c = float(np.mean(along - s_fit * t))
    else:
        s_fit, c = (float(x) for x in np.polyfit(t, along, 1))
    _, coef, _r = _perp_fit(t, q, w, const)
    return {"theta": theta, "w": float(w), "s": s_fit, "c": c, "coef": coef}


def _sine_resid(st, t, Q, const):
    f = np.array([math.cos(st["theta"]), math.sin(st["theta"])])
    ph = np.array([-f[1], f[0]])
    along, q = Q @ f, Q @ ph
    D = _perp_design(t, st["w"], const)
    return np.stack([along - (st["s"] * t + st["c"]), q - D @ st["coef"]], axis=1)


def fit_sine(samples, pos_field, t_field, speed=None, origin=None, axes=(0, 1),
             freq_range=None, robust=True) -> dict:
    """freq_range: (lo, hi) in rad/s. Phase is free; phi is reported relative to t0."""
    t, P = _arrays(samples, pos_field, t_field, axes)
    o = origin_vec(origin, axes) if origin is not None else np.zeros(2)
    Q = P - o
    const = origin is None
    span = float(t.max() - t.min())
    dt = float(np.median(np.diff(np.sort(t)))) or span / len(t)
    lo, hi = (float(freq_range[0]), float(freq_range[1])) if freq_range else \
        (2 * math.pi * 0.2 / span, 0.9 * math.pi / dt)

    def fn(m):
        st = _sine_core(t[m], Q[m], speed, const, lo, hi)
        return st, np.linalg.norm(_sine_resid(st, t, Q, const), axis=1)

    st, rn, mask = _robust(fn, len(t), 1e-6 * (1 + float(np.ptp(P))), robust, 8)
    res = _sine_resid(st, t, Q, const)
    theta, w, s_fit, c, coef = st["theta"], st["w"], st["s"], st["c"], st["coef"]
    amp = float(math.hypot(coef[0], coef[1]))
    phase_abs = float(math.atan2(coef[1], coef[0]))
    if s_fit < 0:  # forward axis came out reversed
        theta += math.pi
        s_fit, c = -s_fit, -c
        phase_abs += math.pi
    t0 = -c / s_fit if (origin is not None and s_fit) else None
    warnings = []
    step = (hi - lo) / 4000
    if w - lo < 3 * step:
        warnings.append(f"freq {w / (2 * math.pi):.4g} Hz is at the lower search bound "
                        f"({lo / (2 * math.pi):.4g} Hz): widen --freq-range")
    if hi - w < 3 * step:
        warnings.append(f"freq {w / (2 * math.pi):.4g} Hz is at the upper search bound "
                        f"({hi / (2 * math.pi):.4g} Hz): widen --freq-range")
    phi = None
    if t0 is not None:
        phi = float((phase_abs + w * t0 + math.pi) % (2 * math.pi) - math.pi)
    else:
        warnings.append("t0 unknown (no origin): phi not reported, only phase_abs")
    out = {"model": "sine", "speed": s_fit, "t0": t0, "amplitude": amp, "omega": float(w),
           "freq_hz": float(w / (2 * math.pi)), "phi": phi,
           "phase_abs": float((phase_abs + math.pi) % (2 * math.pi) - math.pi),
           "freq_range_hz": [lo / (2 * math.pi), hi / (2 * math.pi)],
           "direction": [math.cos(theta), math.sin(theta)], "angle": float(theta % (2 * math.pi)),
           "n_params": 6}
    return _common(out, mask, rn, res, warnings)


def _bic(n: int, sse: float, k: int) -> float:
    sse = max(sse, 1e-12)
    return n * math.log(sse / n) + k * math.log(n)


def model_select(samples, pos_field, t_field, speed=None, origin=None, axes=(0, 1),
                 min_bic_gain: float = 10.0, robust=True, **sine_kw) -> dict:
    """BIC is evaluated on the samples that are inliers of the (more flexible) sine fit, so a
    misspecified linear fit cannot win by clipping away the curvature."""
    lin = fit_linear(samples, pos_field, t_field, origin=origin, axes=axes, robust=robust)
    sin = fit_sine(samples, pos_field, t_field, speed=speed, origin=origin, axes=axes,
                   robust=robust, **sine_kw)
    common = np.ones(sin["n"], dtype=bool)
    common[sin["outlier_indices"]] = False
    n = int(common.sum())
    bl = _bic(n, float((lin["_res"][common] ** 2).sum()), lin["n_params"])
    bs = _bic(n, float((sin["_res"][common] ** 2).sum()), sin["n_params"])
    best = "sine" if bs + min_bic_gain < bl else "linear"
    for f in (lin, sin):
        f.pop("_res")
    return {"best": best, "fits": {"linear": lin, "sine": sin},
            "bic": {"linear": bl, "sine": bs},
            "residual": {"linear": lin["residual"], "sine": sin["residual"]}}


def _diff2(traces, pos_field, axes, t_field=None):
    """Second differences. With t_field: each point's distance from the line through its neighbours at its own time,
    scaled to the same white-noise variance, so speed times uneven time steps is not counted as noise."""
    d2s = []
    for tr in traces:
        P = np.array([[float(s[pos_field][a]) for a in axes] for s in tr], dtype=float)
        if len(P) < 3:
            continue
        if t_field is None:
            d2s.append(P[2:] - 2 * P[1:-1] + P[:-2])
            continue
        h = np.diff(np.array([float(s[t_field]) for s in tr], dtype=float))
        span = h[1:] + h[:-1]
        w = np.divide(h[:-1], span, out=np.full_like(span, 0.5), where=span > 0)[:, None]
        e = (1 - w) * P[:-2] + w * P[2:] - P[1:-1]
        d2s.append(e * np.sqrt(6.0 / (1 + w ** 2 + (1 - w) ** 2)))
    return d2s


def noise_floor(traces, pos_field, t_field=None, axes=(0, 1), fits=None) -> dict:
    """Measurement noise estimate (units of pos_field).

    Default: robust second-difference estimator over every trace (assumes smooth motion; a fast
    curving path inflates it slightly). With t_field it is taken twice, ignoring the recorded times
    and using them, and the smaller is returned: uneven steps inflate the first, jitter of the clock
    itself the second, and a noise that is too large makes a tolerance that passes wrong ports.
    If `fits` is given, pools their (robust, inlier-only) fit-residual RMS instead.
    """
    if fits:
        r = [f["residual"]["rms"] for f in fits]
        return {"rms": float(math.sqrt(np.mean(np.square(r)))),
                "max": float(max(f["residual"]["max"] for f in fits)),
                "method": "fit_residual", "n": len(r)}
    est = [_diff2_noise(_diff2(traces, pos_field, axes, tf), how)
           for tf, how in ((None, "even"), (t_field, "recorded")) if how == "even" or tf is not None]
    return min(est, key=lambda e: max(e["rms"], e["rms_clipped"]))


def _diff2_noise(d2s, steps: str) -> dict:
    if not d2s:
        raise ValueError("no traces with >=3 samples")
    d2 = np.concatenate(d2s)
    med = np.median(d2, axis=0)
    mad = np.median(np.abs(d2 - med), axis=0) * 1.4826
    sigma = mad / math.sqrt(6.0)  # var(second difference of white noise) = 6 sigma^2
    # tail-aware companion: RMS of the second differences that survive a 4.5 scaled-MAD clip
    # (MAD alone underestimates heavy-tailed jitter; glitches beyond the clip are excluded)
    keep = np.all(np.abs(d2 - med) <= CLIP_K * np.maximum(mad, 1e-12), axis=1)
    kept = (d2 - med)[keep] if keep.any() else d2 - med
    clipped = np.sqrt(np.mean(kept ** 2, axis=0)) / math.sqrt(6.0)
    return {"rms": float(np.linalg.norm(sigma)), "per_axis": sigma.tolist(),
            "rms_clipped": float(np.linalg.norm(clipped)),
            "max": float(np.abs(d2 - med).max() / math.sqrt(6.0)), "method": "diff2_mad", "time_steps": steps,
            "n": int(len(d2)), "n_clipped": int((~keep).sum())}


def noise_report(heldout_traces, train_traces, train_fits, pos_field, axes=(0, 1), t_field=None) -> dict:
    """Noise estimates for tolerance setting.

    diff2_heldout / diff2_train are second-difference estimates on the raw traces (independent
    of any fitted model); fit_residual is the pooled robust residual of the train fits, reported
    for information and as a misspecification check, never used to set the tolerance of cases
    scored against that same fit. `tolerance_noise` = max of the independent estimates.
    """
    h = noise_floor(heldout_traces, pos_field, t_field, axes=axes)
    tr = noise_floor(train_traces, pos_field, t_field, axes=axes)
    fr = noise_floor(None, pos_field, fits=train_fits)
    tol = max(h["rms"], h["rms_clipped"], tr["rms"], tr["rms_clipped"])
    warns = []
    if fr["rms"] > 3 * max(tol, 1e-12):
        warns.append(f"train fit residual rms {fr['rms']:.4g} >> second-difference noise {tol:.4g}: "
                     "model may be misspecified or timing is jittery")
    return {"diff2_heldout": h, "diff2_train": tr, "fit_residual": fr, "tolerance_noise": tol,
            "tolerance_noise_source": "max(diff2 MAD and clipped-RMS estimates on held-out and on train traces)", "warnings": warns}


def _parse_floats(v) -> list[float] | None:
    if v is None:
        return None
    if isinstance(v, str):
        v = [v]
    out: list[float] = []
    for x in v:
        out += [float(p) for p in str(x).replace(",", " ").split()]
    return out


def cli_fit(args) -> int:
    import json
    from .bundle import read_trace, with_pos
    g = lambda n, d=None: getattr(args, n, d) if getattr(args, n, None) is not None else d
    path = g("trace") or g("source")
    if not path:
        print("fit: need --trace FILE")
        return 2
    _h, samples = read_trace(path)
    pos, tf = g("pos_field", "pos"), g("t_field", "elapsed")
    try:
        axes = tuple(int(x) for x in _parse_floats(g("axes", "0,1")))
        if len(axes) != 2:
            raise ValueError("--axes needs exactly 2 indices")
        origin = _parse_floats(g("origin"))
        if origin is not None:
            origin_vec(origin, axes)
        fr = _parse_floats(g("freq_range"))
        if fr is not None and len(fr) != 2:
            raise ValueError("--freq-range needs LO,HI in Hz")
        freq_range = (2 * math.pi * fr[0], 2 * math.pi * fr[1]) if fr else None
        if g("x_field") or g("y_field") or g("z_field"):
            samples = with_pos(samples, pos, g("x_field"), g("y_field"), g("z_field"))
        robust = not g("no_robust", False)
        model = g("model", "auto")
        if model == "linear":
            out = fit_linear(samples, pos, tf, origin=origin, axes=axes, robust=robust)
        elif model == "sine":
            out = fit_sine(samples, pos, tf, speed=g("speed"), origin=origin, axes=axes,
                           freq_range=freq_range, robust=robust)
        else:
            out = model_select(samples, pos, tf, speed=g("speed"), origin=origin, axes=axes,
                               robust=robust, freq_range=freq_range)
    except (ValueError, KeyError, IndexError) as e:
        print(f"fit: {e}")
        return 2
    out = _strip(out)
    if g("out"):
        with open(g("out"), "w", encoding="utf8") as f:
            json.dump(out, f, indent=2)
    print(json.dumps(out) if g("json") else json.dumps(out, indent=2))
    return 0


def _strip(o):
    if isinstance(o, dict):
        return {k: _strip(v) for k, v in o.items() if not k.startswith("_")}
    return o
