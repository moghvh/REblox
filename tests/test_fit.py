import math

import numpy as np
import pytest

from reblox.trace.fit import fit_linear, fit_sine, model_select, noise_floor

DT = 1 / 60


def synth(kind, n=40, speed=560.0, t0=DT, ang=0.7, amp=60.0, freq=0.7, sigma=0.25,
          seed=1, origin=(5000.0, 4000.0), tstart=DT, phi=0.0):
    rng = np.random.default_rng(seed)
    f = np.array([math.cos(ang), math.sin(ang)])
    p = np.array([-f[1], f[0]])
    out = []
    for i in range(n):
        t = tstart + i * DT
        pos = np.array(origin) + f * speed * (t - t0)
        if kind == "sine":
            pos = pos + p * amp * math.sin(2 * math.pi * freq * (t - t0) + phi)
        pos = pos + rng.normal(0, sigma, 2)
        out.append({"elapsed": t, "pos": [float(pos[0]), float(pos[1]), 0.0]})
    return out


def test_linear_recovers_speed_t0_direction():
    s = synth("linear")
    r = fit_linear(s, "pos", "elapsed", origin=(5000.0, 4000.0))
    assert abs(r["speed"] - 560) / 560 < 0.005
    assert abs(r["t0"] - DT) < 0.003
    assert abs(math.atan2(r["direction"][1], r["direction"][0]) - 0.7) < 0.01
    assert r["residual"]["rms"] < 0.6


def test_sine_free_phase_long_trace():
    s = synth("sine", n=140)  # ~2.3 s, > 1 cycle
    r = fit_sine(s, "pos", "elapsed", speed=560.0, origin=(5000.0, 4000.0))
    assert abs(r["amplitude"] - 60) / 60 < 0.01
    assert abs(r["freq_hz"] - 0.7) / 0.7 < 0.01
    assert abs(r["speed"] - 560) < 1e-9
    assert abs(r["t0"] - DT) < 0.003
    assert r["residual"]["rms"] < 0.6


def test_sine_short_wave_free_phase():
    # < 1 cycle (0.66 s at 0.7 Hz): PCA would tilt; physics-constrained axis does not
    s = synth("sine", n=40, phi=0.4)
    r = fit_sine(s, "pos", "elapsed", speed=560.0, origin=(5000.0, 4000.0))
    assert abs(r["amplitude"] - 60) / 60 < 0.02
    assert abs(r["freq_hz"] - 0.7) / 0.7 < 0.02
    assert abs(r["angle"] - 0.7) < 0.005
    assert abs(r["phi"] - 0.4) < 0.1  # phase relative to t0, not absolute t
    assert "fix_phase" not in fit_sine.__code__.co_varnames


def test_linear_reports_angle():
    r = fit_linear(synth("linear"), "pos", "elapsed", origin=(5000.0, 4000.0))
    assert abs(r["angle"] - 0.7) < 0.01 and r["n_outliers"] == 0 and r["warnings"] == []


def test_outliers_clipped_and_reported():
    for kind in ("linear", "sine"):
        s = synth(kind, n=60, seed=5, phi=0.3)
        bad = [7, 8, 31]
        for i in bad:
            s[i]["pos"][0] += 40.0
            s[i]["pos"][1] -= 25.0
        m = model_select(s, "pos", "elapsed", origin=(5000.0, 4000.0))
        f = m["fits"][kind]
        assert m["best"] == kind
        assert set(bad) <= set(f["outlier_indices"]) and f["n_outliers"] == len(f["outlier_indices"]) <= 5
        assert abs(f["speed"] - 560) / 560 < 0.005
        assert f["residual"]["rms"] < 0.6
        raw = fit_linear(s, "pos", "elapsed", robust=False) if kind == "linear" else None
        if raw:
            assert raw["residual"]["rms"] > 3 * f["residual"]["rms"]


def test_freq_at_bound_warns():
    s = synth("sine", n=140)
    r = fit_sine(s, "pos", "elapsed", speed=560.0, origin=(5000.0, 4000.0),
                 freq_range=(2 * math.pi * 0.3, 2 * math.pi * 0.5))
    assert any("bound" in w for w in r["warnings"])
    ok = fit_sine(s, "pos", "elapsed", speed=560.0, origin=(5000.0, 4000.0))
    assert not any("bound" in w for w in ok["warnings"])


def test_origin_two_or_three_values():
    s = synth("linear")
    a = fit_linear(s, "pos", "elapsed", origin=(5000.0, 4000.0))
    b = fit_linear(s, "pos", "elapsed", origin=(5000.0, 4000.0, 7.0))
    assert a["t0"] == pytest.approx(b["t0"])
    with pytest.raises(ValueError):
        fit_linear(s, "pos", "elapsed", origin=(1.0,))


def test_noise_report_uses_independent_estimates():
    from reblox.trace.fit import noise_report
    held = [synth("sine", seed=i, sigma=0.5) for i in range(20, 24)]
    train = [synth("sine", seed=i, sigma=0.5) for i in range(5)]
    fits = [fit_sine(t, "pos", "elapsed", origin=(5000.0, 4000.0)) for t in train]
    nr = noise_report(held, train, fits, "pos")
    assert nr["tolerance_noise"] >= max(nr["diff2_heldout"]["rms"], nr["diff2_train"]["rms"])
    assert nr["fit_residual"]["method"] == "fit_residual"
    expect = 0.5 * math.sqrt(2)
    assert 0.7 * expect < nr["tolerance_noise"] < 1.4 * expect


def test_sine_free_speed():
    s = synth("sine", n=140, seed=3)
    r = fit_sine(s, "pos", "elapsed", origin=None)
    assert abs(r["speed"] - 560) / 560 < 0.005
    assert abs(r["amplitude"] - 60) / 60 < 0.01


def test_wrong_model_high_residual_and_selection():
    sine = synth("sine", n=140)
    lin = synth("linear", n=140)
    assert fit_linear(sine, "pos", "elapsed")["residual"]["rms"] > 10
    assert fit_linear(lin, "pos", "elapsed")["residual"]["rms"] < 1
    assert model_select(sine, "pos", "elapsed", speed=560.0, origin=(5000.0, 4000.0))["best"] == "sine"
    assert model_select(lin, "pos", "elapsed", speed=560.0, origin=(5000.0, 4000.0))["best"] == "linear"


def test_noise_floor_tracks_sigma():
    traces = [synth("linear", seed=i, sigma=0.5) for i in range(10)]
    nf = noise_floor(traces, "pos")
    expect = 0.5 * math.sqrt(2)
    assert 0.7 * expect < nf["rms"] < 1.3 * expect
    with pytest.raises(ValueError):
        noise_floor([], "pos")


def test_noise_floor_ignores_uneven_time_steps():
    rng = np.random.default_rng(3)

    def line(jitter):
        t, out = 0.0, []
        for _ in range(400):
            t += DT * (1 + rng.uniform(-jitter, jitter))
            out.append({"elapsed": t, "pos": [100 * t + rng.normal(0, 0.01), rng.normal(0, 0.01)]})
        return out

    even, jittered = line(0.0), line(0.3)
    for tr in (even, jittered):
        assert noise_floor([tr], "pos", "elapsed")["rms"] == pytest.approx(0.01 * math.sqrt(2), rel=0.25)
    assert noise_floor([even], "pos", "elapsed")["rms"] == pytest.approx(noise_floor([even], "pos")["rms"])
    assert noise_floor([jittered], "pos")["rms"] > 5 * noise_floor([jittered], "pos", "elapsed")["rms"]


def test_jitter_of_the_clock_itself_does_not_widen_the_tolerance():
    """Evenly stepped motion whose recorded time is noisy: using those times must not raise the noise."""
    rng = np.random.default_rng(4)
    tr = [{"elapsed": i * DT + rng.normal(0, DT * 0.05), "pos": [900 * i * DT + rng.normal(0, 0.01), 0.0]}
          for i in range(400)]
    nf = noise_floor([tr], "pos", "elapsed")
    assert nf["time_steps"] == "even"
    assert nf["rms"] == pytest.approx(noise_floor([tr], "pos")["rms"])
    assert nf["rms"] == pytest.approx(0.01, rel=0.25)
