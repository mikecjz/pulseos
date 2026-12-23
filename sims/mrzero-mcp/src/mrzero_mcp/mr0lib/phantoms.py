"""Digital phantoms for the single-slice MRzero model.

A phantom is a 1-mm (or any uniform) 2D grid in logical x (RL, readout axis of the .seq)
and y (AP).  Water tissues are labelled; fat is its own species (own voxel list, own
chemical shift).  ``pelvis_hands`` is the RF-design phantom of run
2026-11-01_171415_spiral_2drf_mrzero_sim (byte-for-byte the same geometry, tissue values
and B0 maps), used by every November 2D-RF spiral MRzero run.

Custom phantom: write a Python file with a function returning ``Phantom`` and pass
``"phantom": "python:/path/file.py:make"`` in the config.  See references/model.md.
"""
from __future__ import annotations

import importlib.util
from dataclasses import dataclass, field
from typing import Callable

import numpy as np


@dataclass
class Phantom:
    name: str
    x_mm: np.ndarray                     # (NX,) voxel centres
    y_mm: np.ndarray                     # (NY,)
    water: np.ndarray                    # (NX, NY) int labels, 0 = no water
    fat: np.ndarray                      # (NX, NY) fat PD
    fat_t2dash: np.ndarray               # (NX, NY) fat T2' [s]
    tissues: dict                        # name -> (PD, T1 [s], T2 [s], T2' [s], D [1e-3 mm^2/s])
    fat_props: tuple = (0.35, 0.070, 0.02)   # fat T1 [s], T2 [s], D [1e-3 mm^2/s]
    b0: dict = field(default_factory=dict)   # kind -> (NX, NY) [Hz]
    extra_sources: dict = field(default_factory=dict)  # name -> (NX, NY) bool, split off the out-of-FOV signal
    rois: tuple = ()                     # tissue names reported in metrics
    voxel_z_mm: float = 4.0
    label_fn: Callable | None = None     # (x_mm, y_mm) -> water labels on any grid (analytic phantoms)

    @property
    def label(self):
        return {name: i + 1 for i, name in enumerate(self.tissues)}

    def labels_on(self, xc, yc):
        """Water labels at recon pixel centres (analytic if available, else nearest voxel)."""
        if self.label_fn is not None:
            return self.label_fn(np.asarray(xc, float), np.asarray(yc, float))
        ix = np.clip(np.rint((np.asarray(xc) - self.x_mm[0]) / (self.x_mm[1] - self.x_mm[0])).astype(int), 0, len(self.x_mm) - 1)
        iy = np.clip(np.rint((np.asarray(yc) - self.y_mm[0]) / (self.y_mm[1] - self.y_mm[0])).astype(int), 0, len(self.y_mm) - 1)
        return self.water[np.ix_(ix, iy)]

    def voxels(self):
        """Flatten into water and fat voxel lists (fat is its own species)."""
        X, Y = np.meshgrid(self.x_mm, self.y_mm, indexing="ij")
        props = np.array([(0, 1, 1, 1, 0)] + [self.tissues[n] for n in self.tissues], dtype=float)
        wmask, fmask = self.water > 0, self.fat > 0
        wp = props[self.water[wmask]]
        n_w, n_f = int(wmask.sum()), int(fmask.sum())
        t1f, t2f, df_ = self.fat_props
        return {
            "x_mm": np.r_[X[wmask], X[fmask]],
            "y_mm": np.r_[Y[wmask], Y[fmask]],
            "PD": np.r_[wp[:, 0], self.fat[fmask]],
            "T1": np.r_[wp[:, 1], np.full(n_f, t1f)],
            "T2": np.r_[wp[:, 2], np.full(n_f, t2f)],
            "T2dash": np.r_[wp[:, 3], self.fat_t2dash[fmask]],
            "D": np.r_[wp[:, 4], np.full(n_f, df_)],
            "is_fat": np.r_[np.zeros(n_w, bool), np.ones(n_f, bool)],
            "grid_index": np.r_[np.flatnonzero(wmask.ravel()), np.flatnonzero(fmask.ravel())],
        }

    def sources(self, vox, fov_mm):
        """Voxel masks: in_fov (square FOV), each extra source outside the FOV, outer_body = rest."""
        half = fov_mm / 2
        in_fov = (np.abs(vox["x_mm"]) <= half) & (np.abs(vox["y_mm"]) <= half)
        out = {"in_fov": in_fov}
        taken = in_fov.copy()
        extra = {}
        for name, grid in self.extra_sources.items():
            m = grid.ravel()[vox["grid_index"]] & ~taken
            extra[name] = m
            taken |= m
        out["outer_body"] = ~taken
        out.update(extra)
        return out


# ------------------------------------------------------------------ pelvis with hands
PELVIS_TISSUES = {
    "muscle": (0.75, 1.40, 0.035, 0.045, 1.5),
    "pz": (0.85, 1.70, 0.110, 0.050, 1.8),
    "tz": (0.80, 1.60, 0.085, 0.050, 1.3),
    "lesion": (0.80, 1.50, 0.070, 0.050, 0.8),
    "rectal_wall": (0.75, 1.30, 0.060, 0.040, 1.2),
    "marrow_water": (0.15, 1.20, 0.040, 0.015, 0.5),
    "arm_muscle": (0.75, 1.40, 0.035, 0.025, 1.5),
}
_PL = {name: i + 1 for i, name in enumerate(PELVIS_TISSUES)}


def _paint(x_mm, y_mm):
    """Axial pelvis at mid-prostate with hands beside the hips (run 2026-11-01 geometry)."""
    X, Y = np.meshgrid(x_mm, y_mm, indexing="ij")

    def ell(cx, cy, a, b):
        return ((X - cx) / a) ** 2 + ((Y - cy) / b) ** 2 <= 1.0

    water = np.zeros(X.shape, int)
    fat = np.zeros(X.shape)
    fat_t2d = np.full(X.shape, 0.030)

    def bone(cx, cy, a, b, cortex):
        outer, inner = ell(cx, cy, a, b), ell(cx, cy, a - cortex, b - cortex)
        water[outer], fat[outer] = 0, 0.0
        water[inner], fat[inner], fat_t2d[inner] = _PL["marrow_water"], 0.7, 0.015

    body = ell(0, 0, 185, 118)
    water[body] = _PL["muscle"]
    shell = body & ~ell(0, 4, 166, 100)
    water[shell], fat[shell] = 0, 0.9
    for s in (-1, 1):
        m = ell(42 * s, -45, 24, 30)
        water[m], fat[m] = 0, 0.9
    m = ell(0, 14, 31, 25)
    water[m], fat[m] = 0, 0.9
    m = ell(0, 16, 22, 17)
    water[m], fat[m] = _PL["pz"], 0.0
    water[ell(0, 21, 13, 10)] = _PL["tz"]
    water[ell(-11, 6, 5, 5)] = _PL["lesion"]
    m = ell(0, -22, 17, 13)
    water[m], fat[m] = _PL["rectal_wall"], 0.0
    water[ell(0, -22, 12, 8)] = 0
    for s in (-1, 1):
        bone(100 * s, 8, 24, 24, 3)
        bone(140 * s, -2, 16, 16, 3)
        bone(22 * s, 72, 20, 11, 2.5)
        bone(62 * s, -58, 14, 16, 3)
        arm = ell(232 * s, 8, 21, 36)
        water[arm] = _PL["arm_muscle"]
        skin = arm & ~ell(232 * s, 8, 16, 31)
        water[skin], fat[skin] = 0, 0.9
        bone(226 * s, 0, 5, 5, 1.5)
        bone(238 * s, 18, 5, 5, 1.5)
    return X, Y, water, fat, fat_t2d


def _pelvis_b0(X, Y, kind):
    """'zero', or 'real': smooth shim residual, hips/hands -150..-260 Hz, rectal-air pattern (assumed)."""
    if kind == "zero":
        return np.zeros(X.shape)
    if kind != "real":
        raise ValueError(f"unknown B0 kind {kind!r} for pelvis_hands (zero | real)")
    dx, dy = X, Y + 22.0
    r = np.hypot(dx, dy)
    rect = np.where(r > 12.0, 70.0 * (12.0 / np.maximum(r, 12.0)) ** 2 * np.cos(2 * np.arctan2(dx, dy)), 0.0)
    return np.clip(-90 * (X / 185) ** 4 - 40 * (Y / 118) ** 4 + 0.08 * X + rect, -260.0, 150.0)


def pelvis_hands(b0_kinds=("zero", "real"), hands=True):
    nx, ny = 545, 251
    x = (np.arange(nx) - nx // 2).astype(float)
    y = (np.arange(ny) - ny // 2).astype(float)
    X, Y, water, fat, fat_t2d = _paint(x, y)
    if not hands:      # "hands on chest": remove both arms (water and fat)
        arms = np.abs(X) > 210
        water[arms], fat[arms] = 0, 0.0
    return Phantom(
        name="pelvis_hands" if hands else "pelvis_no_hands",
        x_mm=x, y_mm=y, water=water, fat=fat, fat_t2dash=fat_t2d, tissues=dict(PELVIS_TISSUES),
        b0={k: _pelvis_b0(X, Y, k) for k in b0_kinds},
        extra_sources={"hands": np.abs(X) > 210} if hands else {},
        rois=("pz", "tz", "lesion", "muscle"),
        label_fn=lambda xc, yc: _paint(xc, yc)[2],
    )


def load(spec, b0_kinds):
    if spec in (None, "pelvis_hands"):
        return pelvis_hands(b0_kinds)
    if spec == "pelvis_no_hands":
        return pelvis_hands(b0_kinds, hands=False)
    if isinstance(spec, str) and spec.startswith("python:"):
        path, func = spec[len("python:"):].rsplit(":", 1)
        mod_spec = importlib.util.spec_from_file_location("user_phantom", path)
        mod = importlib.util.module_from_spec(mod_spec)
        mod_spec.loader.exec_module(mod)
        ph = getattr(mod, func)(b0_kinds)
        if not isinstance(ph, Phantom):
            raise TypeError("custom phantom function must return mr0lib.phantoms.Phantom")
        return ph
    raise ValueError(f"unknown phantom {spec!r}")
