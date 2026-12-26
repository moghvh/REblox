"""Transform discovery: find, per class, where an orthonormal 3x3 (det ~ +1) followed by a finite
position lives, either behind a pointer in the object (q(inst+P2)+K) or directly in the object.

Layout of the 12 float32: row-major 3x3 rotation (9) then a Vector3 position (3)."""
from __future__ import annotations

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from .model import BIG_BLOCK, PTR_MAX, PTR_MIN, Reader, qat

ROT_TOL = 1e-3
DET_TOL = 1e-3
POS_MAX = 1e7
MIN_HIT = 0.95
MIN_INSTANCES = 20
SAMPLE_PER_CLASS = 40
P2_MAX, K_MAX = 0x400, 0x300
PRIM_READ = K_MAX + 48          # 0x330


def transform_hits(buf: np.ndarray, kmax: int) -> np.ndarray:
    """buf: (m, nbytes) uint8 -> (m, kmax/4 + 1) bool, True where the 12 floats at K = 4*i form an
    orthonormal rotation with det ~ +1 and a finite, bounded position."""
    m, nb = buf.shape
    nf = nb // 4
    with np.errstate(all="ignore"):
        F = np.ascontiguousarray(buf[:, :nf * 4]).view("<f4").astype(np.float64)
        W = sliding_window_view(F, 12, axis=1)[:, :kmax // 4 + 1]
        R = W[..., :9].reshape(*W.shape[:2], 3, 3)
        G = R @ np.swapaxes(R, -1, -2)
        orth = np.abs(G - np.eye(3)).max(axis=(-1, -2)) < ROT_TOL
        det = np.linalg.det(R)
        okdet = np.abs(det - 1.0) < DET_TOL
        pos = W[..., 9:12]
        okpos = np.isfinite(pos).all(axis=-1) & (np.abs(pos).max(axis=-1) < POS_MAX)
    return orth & okdet & okpos


def _passing(hit: np.ndarray, kstep_off: int = 0) -> list[dict]:
    m = hit.shape[0]
    cnt = hit.sum(axis=0)
    return [{"k": int(i) * 4, "hits": int(c), "ratio": round(float(c) / m, 4)}
            for i, c in enumerate(cnt) if c / m >= MIN_HIT]


def derive_transforms(rd: Reader, by_class: dict[str, list[int]], skip_cols: set[int], *,
                      min_instances: int = MIN_INSTANCES, per_class: int = SAMPLE_PER_CLASS) -> dict:
    out: dict = {}
    for cls in sorted(by_class):
        addrs = by_class[cls]
        if len(addrs) < min_instances:
            continue
        step = max(1, len(addrs) // per_class)
        pick = addrs[::step][:per_class]
        blocks = []
        for a in pick:
            b = rd.block(a, BIG_BLOCK)
            if b is not None:
                blocks.append(b)
        m = len(blocks)
        if m < min_instances // 2 or m == 0:
            out[cls] = {"instances": len(addrs), "sampled": m, "derived": False,
                        "reason": "too few readable instances", "via_pointer": [], "direct": []}
            continue
        buf = np.frombuffer(b"".join(blocks), dtype=np.uint8).reshape(m, BIG_BLOCK)
        Q = buf.view("<u8")
        via = []
        for j in range(0, P2_MAX // 8):
            if j in skip_cols:
                continue
            col = Q[:, j]
            pl = (col >= PTR_MIN) & (col <= PTR_MAX)
            if pl.mean() < MIN_HIT:
                continue
            prims = []
            for v in col:
                d = rd.src.read(int(v), PRIM_READ)
                prims.append(d if d is not None and len(d) == PRIM_READ else b"\0" * PRIM_READ)
            pb = np.frombuffer(b"".join(prims), dtype=np.uint8).reshape(m, PRIM_READ)
            ks = _passing(transform_hits(pb, K_MAX))
            if ks:
                distinct = int(len(np.unique(col)))
                via.append({"offset": j * 8, "targets_distinct": distinct,
                            "per_instance": distinct >= 0.8 * m, "k": ks})
        direct = _passing(transform_hits(buf, BIG_BLOCK - 48))
        derived = any(v["per_instance"] for v in via)
        out[cls] = {"instances": len(addrs), "sampled": m, "derived": derived or bool(direct),
                    "via_pointer": via, "direct": direct}
    return out
