"""Spin-echo DWI simulation: MRzero for encoding and relaxation, Bloch-computed weights for selective RF.

This is the pipeline of the mrzero-seq-sim skill (``mr0lib``; references/model.md of the skill) for one
sequence, one slice and one B0 map, as the ``dwi`` result kind of ``pulseos.sim/1``:

    parse the .seq -> segment shots, classify RF (prep / exc / ref) -> pick the slice -> group the shots
    by (b, direction) from the gradient-integrated b-matrix -> Bloch echo weight w(x, df) of the exc/ref
    pair and steady-state prep Mz(df) -> per-voxel weight x source masks as MRzero "coils" -> one
    carrier .seq per (b, direction) -> MRzero -> NUFFT on the designed k-space -> trace, ADC, truth, metrics.

MRzero's RF is instantaneous and non-selective, so everything selective (2D RF, sinc 90/180, SPAIR/fat-sat)
enters as the weight. Each weight x source mask (in-FOV, outer body, hands) is one MRzero coil: one
run per (b, direction) gives the total image, the in-FOV-only reference and the alias split by source.

Spin echo only: one excitation (~90 deg) and one refocusing (~180 deg) pulse per shot. Spiral and EPI
readouts (one ADC per shot or one per line) are both reconstructed with a NUFFT on the k-space the
gradients design. TR, TE and the prep timing are measured from the sequence.
"""
from __future__ import annotations

import math
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np
import torch

from .mr0lib import bloch, carrier, recon as rc, seqscan, simulate as mr0sim
from .mr0lib.phantoms import Phantom, pelvis_hands
from .phantoms import PhantomMaps, cut_phantom, default_centres
from .slab import SliceError, SlicePrescription

#: Built-in phantoms of the DWI path (2D, logical x = RL, y = AP, 1 mm voxels; see mr0lib.phantoms).
PELVIS = {
    "pelvis_hands": ("Pelvis with hands (DWI)", "Axial pelvis at mid-prostate with the hands beside the hips (the 2D-RF "
                     "spiral design phantom of 2026-11-01): water tissues with D, fat as its own species (-3.45 ppm), "
                     "an assumed B0 map; source split in-FOV / outer body / hands.", True),
    "pelvis_no_hands": ("Pelvis without hands (DWI)", "The same pelvis with both arms removed (hands on the chest).", False),
}
CONVENTIONS = bloch.CONVENTIONS
FAT_PPM, FIELD_T = -3.45, 3.0
BLOCH = {"z_halfwidth_mm": 16.0, "dz_mm": 0.2, "df_hz": 5.0, "f_margin_hz": 20.0}
#: A slice of the sequence is used when its slab centre is this close to the requested position.
SLICE_TOL_MM = 0.6
#: Voxels x ADC samples of one MRzero call on the CPU: MRzero holds a few complex64 tensors of that size per repetition.
CPU_VOXEL_SAMPLES = 2e8
#: ROIs with fewer recon pixels are left out of the metrics.
MIN_ROI_PIXELS = 4
#: Diffusion weighting below this (s/mm^2) is not diffusion (crushers, imaging gradients).
DIFFUSION_B_MIN = 50.0

PROGRESS = Callable[[int, int, str], None]
#: Bloch echo weights kept in memory (the costly step; a run with other b-values, B0 or slice of the same pulses reuses it).
WEIGHT_CACHE = 4
_WEIGHTS: dict[str, np.ndarray] = {}


class Cancelled(Exception):
    """The caller cancelled the simulation."""


class DwiError(Exception):
    """The inputs cannot be simulated on the DWI path; the message is shown to the user."""


@dataclass
class DwiSettings:
    """Settings of a DWI run; every field has a default."""

    convention: str = "siemens_xa"
    slice: float | None = None
    slice_index: int | None = None
    b_values: list[float] | None = None
    b0: bool = True
    dummy_shots: int = 1
    normalise: bool = True
    max_states: int = 200
    min_state_mag: float = 1e-4
    min_signal: float = 1e-4
    k_tol: float = 2e-3
    fov: Any = None
    offset: Any = None

    KEYS = ("convention", "slice", "sliceIndex", "bValues", "b0", "dummyShots", "normalise", "maxStates", "minStateMag",
            "minSignal", "orientation", "fov", "offset", "slices", "spacing", "b1")

    @classmethod
    def parse(cls, raw: dict | None) -> "DwiSettings":
        raw = raw or {}
        unknown = set(raw) - set(cls.KEYS)
        if unknown:
            raise DwiError(f"unknown settings for the DWI path: {', '.join(sorted(unknown))}")
        if raw.get("orientation") not in (None, "axial"):
            raise DwiError("the DWI path simulates the sequence's own slices, which are axial in the phantom; orientation must be axial")
        if raw.get("slices") not in (None, 1):
            raise DwiError("the DWI path simulates one slice of the sequence; pick it with slice (mm) or sliceIndex")
        conv = raw.get("convention", "siemens_xa")
        if conv not in CONVENTIONS:
            raise DwiError(f"convention must be one of {', '.join(CONVENTIONS)}, got {conv!r}")
        bvals = raw.get("bValues")
        if bvals is not None:
            if not isinstance(bvals, list) or not bvals or not all(isinstance(b, (int, float)) and not isinstance(b, bool) and b >= 0 for b in bvals):
                raise DwiError("bValues must be a non-empty list of b-values in s/mm2")
            bvals = sorted({float(b) for b in bvals})
        s = cls(
            convention=conv,
            slice=None if raw.get("slice") is None else _finite("slice", raw["slice"]),
            slice_index=None if raw.get("sliceIndex") is None else int(raw["sliceIndex"]),
            b_values=bvals,
            b0=bool(raw.get("b0", True)),
            dummy_shots=int(raw.get("dummyShots", 1)),
            normalise=bool(raw.get("normalise", True)),
            max_states=int(raw.get("maxStates", 200)),
            min_state_mag=float(raw.get("minStateMag", 1e-4)),
            min_signal=float(raw.get("minSignal", 1e-4)),
            fov=raw.get("fov"),
            offset=raw.get("offset"),
        )
        if not 0 <= s.dummy_shots <= 16:
            raise DwiError("dummyShots must be between 0 and 16")
        if not 1 <= s.max_states <= 10_000:
            raise DwiError("maxStates must be between 1 and 10000")
        return s


def _finite(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise DwiError(f"{name} must be a number in mm, got {value!r}")
    return float(value)


@dataclass
class DwiResult:
    arrays: dict[str, np.ndarray]
    stats: dict
    timing: dict[str, float]
    warnings: list[str] = field(default_factory=list)
    slice: dict | None = None


# ------------------------------------------------------------------ phantoms
class MapPhantom(Phantom):
    """A one-slice voxel-map phantom (PhantomMaps) as mr0lib's ``Phantom``.

    Voxels with PD > 0 are water; there is no separate fat species (no chemical shift). The ROI label of a
    voxel is the tissue holding at least half of it.
    """

    def __init__(self, maps: PhantomMaps, b0: bool):
        nx, ny, nz = maps.PD.shape
        if nz != 1:
            raise ValueError("MapPhantom needs one slice")
        dx, dy = (maps.fov[i] / maps.PD.shape[i] * 1e3 for i in (0, 1))
        if abs(dx - dy) > 1e-6:
            raise DwiError(f'phantom "{maps.id}" has {dx:g} x {dy:g} mm voxels; the DWI path needs square in-plane voxels')
        names = sorted(maps.tissues)
        labels = np.zeros((nx, ny), int)
        if names:
            frac = np.stack([maps.tissues[n][:, :, 0] for n in names])
            best = np.argmax(frac, axis=0)
            labels = np.where(frac.max(axis=0) >= 0.5, best + 1, 0)
        super().__init__(
            name=maps.id,
            x_mm=(np.arange(nx) - nx / 2 + 0.5) * dx,
            y_mm=(np.arange(ny) - ny / 2 + 0.5) * dy,
            water=labels, fat=np.zeros((nx, ny)), fat_t2dash=np.full((nx, ny), 0.03),
            tissues={n: None for n in names},
            b0={"map": maps.B0[:, :, 0].astype(float) if b0 else np.zeros((nx, ny))},
            rois=tuple(n for n in names if (labels == names.index(n) + 1).sum() >= 4),
            voxel_z_mm=maps.fov[2] / nz * 1e3,
        )
        self.maps = maps

    def voxels(self):
        m = self.maps
        pd = m.PD[:, :, 0]
        mask = pd > 0
        X, Y = np.meshgrid(self.x_mm, self.y_mm, indexing="ij")
        n = int(mask.sum())
        return {
            "x_mm": X[mask], "y_mm": Y[mask], "PD": pd[mask].astype(float),
            "T1": np.maximum(m.T1[:, :, 0][mask], 1e-3).astype(float),
            "T2": np.maximum(m.T2[:, :, 0][mask], 1e-4).astype(float),
            "T2dash": np.maximum(m.T2dash[:, :, 0][mask], 1e-4).astype(float),
            "D": m.D[:, :, 0][mask].astype(float),
            "is_fat": np.zeros(n, bool),
            "grid_index": np.flatnonzero(mask.ravel()),
        }


def list_builtin() -> list[dict]:
    """``list_phantoms`` entries of the built-in pelvis phantoms (hash over the code-defined geometry)."""
    import hashlib

    out = []
    for pid, (title, desc, _) in PELVIS.items():
        digest = hashlib.sha256(f"{pid}:mr0lib-pelvis-2026-11-01".encode()).hexdigest()
        out.append({"id": pid, "title": title, "description": desc, "dims": [545, 251, 1], "fov": [0.545, 0.251, 0.004],
                    "tissues": ["muscle", "pz", "tz", "lesion", "rectal_wall", "marrow_water", "arm_muscle", "fat"],
                    "hash": f"sha256:{digest}"})
    return out


# ------------------------------------------------------------------ helpers
@contextmanager
def _mrzero_progress(step: Callable[[int, int], None]):
    """Route MRzero's per-repetition tqdm updates to ``step`` (as the image path does)."""
    from MRzeroCore.simulation import main_pass

    class Hook:
        def __init__(self, total: int = 0, **_: object):
            self.total, self.n = total, 0

        def update(self, k: int = 1) -> None:
            self.n += k
            step(self.n, self.total)

        def close(self) -> None:
            pass

    original = main_pass.tqdm
    main_pass.tqdm = Hook
    try:
        yield
    finally:
        main_pass.tqdm = original


def _image(a: np.ndarray) -> np.ndarray:
    """[..., x, y] recon grid -> [..., ny, nx] with row 0 = +y (the platform's image layout)."""
    return np.ascontiguousarray(np.flip(np.swapaxes(a, -1, -2), axis=-2))


def _interp_weight(w: np.ndarray, x_grid: np.ndarray, f_grid: np.ndarray, x: np.ndarray, f: np.ndarray) -> np.ndarray:
    from scipy.interpolate import RegularGridInterpolator

    pts = np.c_[x, f]
    return RegularGridInterpolator((x_grid, f_grid), w.real)(pts) + 1j * RegularGridInterpolator((x_grid, f_grid), w.imag)(pts)


def b_max(master: seqscan.Master, shots) -> float:
    """Largest trace of the gradient-integrated b-matrix over the given shots [s/mm^2]."""
    return max((float(np.trace(master.b_matrix(s))) for s in shots), default=0.0)


# ------------------------------------------------------------------ pipeline
def simulate_dwi(seq_text: str, phantom_id: str, maps: PhantomMaps | None, settings: DwiSettings, device: str,
                 progress: PROGRESS) -> DwiResult:
    """Simulate one slice of a spin-echo DWI sequence; see the module documentation."""
    warnings: list[str] = []
    timing: dict[str, float] = {}
    dev = torch.device(device)
    t = time.perf_counter()
    progress(0, 1, "reading the sequence")
    with tempfile.TemporaryDirectory(prefix="mrzero-dwi-") as scratch:
        root = Path(scratch)
        path = root / "in.seq"
        path.write_text(seq_text)
        m = _parse(path, settings.convention, dev)
        timing["parseMs"] = (time.perf_counter() - t) * 1e3

        real_all = [s for s in m.shots if not s.is_dummy]
        if not any(c.role == "exc" for c in m.rf_classes.values()):
            flips = sorted({round(c.flip_deg) for c in m.rf_classes.values() if c.role != "prep"})
            raise DwiError(f"no ~90 deg excitation pulse found (RF flip angles: {', '.join(f'{f} deg' for f in flips) or 'none'}); "
                           f"the DWI path simulates spin-echo sequences only (one ~90 deg excitation and one ~180 deg refocusing pulse per shot)")
        if not real_all:
            raise DwiError("the sequence has no shot with an ADC after its excitation, so nothing is acquired")
        no_ref = [s.index for s in real_all if not s.ref]
        if no_ref:
            raise DwiError(f"shot {no_ref[0]} has no refocusing (~180 deg) pulse; the DWI path simulates spin-echo sequences only "
                           f"(one ~90 deg excitation and one ~180 deg refocusing pulse per shot)")
        multi = [s.index for s in real_all if len(s.ref) > 1]
        if multi:
            raise DwiError(f"shot {multi[0]} has {len(m.shots[multi[0]].ref)} refocusing pulses; the DWI path supports one per shot "
                           f"(twice-refocused and multi-echo designs are not modelled)")
        mism = m.slab_mismatch()
        if mism:
            warnings.append(f"{len(mism)} shots have excitation and refocusing slab centres more than 0.5 mm apart (e.g. shot {mism[0][0]}: "
                            f"exc {mism[0][1]:+.2f} mm, ref {mism[0][2]:+.2f} mm) under the {settings.convention} RF convention")

        # ---- slice
        zs = sorted({round(s.z_mm, 2) for s in real_all if s.z_mm is not None})
        if not zs:
            raise DwiError("no slice-selective excitation/refocusing found; the DWI path needs a slab along z to pick a slice")
        three_d = maps is not None and maps.PD.shape[2] > 1
        if settings.slice_index is not None:
            if not m.slice_positions_mm:
                raise DwiError("sliceIndex needs SlicePositions in the sequence's [DEFINITIONS]; use slice (mm) instead")
            if not 0 <= settings.slice_index < len(m.slice_positions_mm):
                raise DwiError(f"sliceIndex must be 0 to {len(m.slice_positions_mm) - 1} (SlicePositions has {len(m.slice_positions_mm)} entries)")
            want = m.slice_positions_mm[settings.slice_index]
        elif settings.slice is not None:
            want = settings.slice
        else:
            want = default_centres(maps)["axial"] if three_d else 0.0
        z_found = min(zs, key=lambda z: abs(z - want))
        if abs(z_found - want) > SLICE_TOL_MM and (settings.slice is not None or settings.slice_index is not None):
            warnings.append(f"the sequence has no slice at {want:+.1f} mm; simulated its nearest slice at {z_found:+.2f} mm (slices: "
                            f"{', '.join(f'{z:+.1f}' for z in zs)} mm)")
        sel = [s for s in m.shots if s.z_mm is not None and abs(s.z_mm - z_found) < SLICE_TOL_MM]
        idx = {s.slice_index for s in sel}
        z_mm = m.slice_positions_mm[next(iter(idx))] if len(idx) == 1 and None not in idx else float(np.median([s.z_mm for s in sel]))
        real = [s for s in sel if not s.is_dummy]

        # ---- phantom
        applied_slice = None
        if maps is None:
            ph = pelvis_hands(("zero", "real"), hands=PELVIS[phantom_id][2])
            grid_maps = list(ph.b0.values())
            ph.b0 = {"map": ph.b0["real" if settings.b0 else "zero"]}
        else:
            if three_d:
                raw = {"slice": z_mm, "fov": settings.fov, "offset": settings.offset}
                try:
                    cut, applied_slice = cut_phantom(maps, SlicePrescription.parse(raw))
                except SliceError as error:
                    raise DwiError(f"slice {z_mm:+.2f} mm of the sequence: {error}") from error
            else:
                cut = maps
            if not float(cut.PD.max()) > 0:
                raise DwiError(f"the phantom holds no tissue at the sequence's slice ({z_mm:+.2f} mm); choose another slice")
            ph = MapPhantom(cut, settings.b0)
            grid_maps = [cut.B0[:, :, 0].astype(float)]
            if not float(np.abs(cut.D).max()) > 0:
                warnings.append(f'phantom "{phantom_id}" has no diffusion (D = 0 everywhere); every b-value gives the same image')
        vox = ph.voxels()
        fat_hz = FAT_PPM * 1e-6 * FIELD_T * seqscan.GAMMA_HZ
        df_vox = ph.b0["map"].ravel()[vox["grid_index"]] + np.where(vox["is_fat"], fat_hz, 0.0)
        # The Bloch frequency grid spans every B0 map the phantom offers, as the skill's driver does, so a run
        # with the other B0 choice reuses the cached weight.
        df_all = [df_vox] + [b.ravel()[vox["grid_index"]] + np.where(vox["is_fat"], fat_hz, 0.0) for b in grid_maps]

        # ---- (b, direction) groups
        progress(0, 1, "measuring b-values")
        t = time.perf_counter()
        groups = m.annotate(real)
        bmax = max(s.b for s in real)
        if bmax < DIFFUSION_B_MIN:
            warnings.append(f"the largest gradient-integrated b-value of this slice is {bmax:.1f} s/mm2; the sequence has no diffusion weighting")
        groups, averaged = _collapse_averages(m, groups)
        if averaged:
            warnings.append(f"{averaged} repeated shot(s) with identical k-space (averages) were simulated once; the simulation is noise-free")
        all_b = sorted({g[0] for g in groups})
        if settings.b_values is not None:
            missing = [b for b in settings.b_values if not any(abs(b - x) < 1e-6 for x in all_b)]
            if missing:
                raise DwiError(f"b-values {', '.join(f'{b:g}' for b in missing)} are not in the sequence; it has {', '.join(f'{b:g}' for b in all_b)}")
            keep = settings.b_values
        elif dev.type == "cpu" and len(all_b) > 2:
            keep = [all_b[0], all_b[-1]]
            warnings.append(f"CPU run: simulated b = {all_b[0]:g} and {all_b[-1]:g} only (of {', '.join(f'{b:g}' for b in all_b)}); "
                            f"name bValues to choose")
        else:
            keep = all_b
        groups = {g: v for g, v in groups.items() if any(abs(g[0] - b) < 1e-6 for b in keep)}
        bvals = sorted({g[0] for g in groups})
        dirs = {b: sorted([g for g in groups if g[0] == b], key=lambda g: g[1]) for b in bvals}
        n_il = {len(v) for v in groups.values()}
        if len(n_il) != 1:
            raise DwiError(f"the (b, direction) groups have different numbers of interleaves ({sorted(n_il)}); one recon per group is not implemented")
        n_il = n_il.pop()
        kd = {g: np.concatenate([m.readout_k(s) for s in groups[g]]) for g in groups}
        g0 = next(iter(kd))
        for g, k in kd.items():
            if k.shape != kd[g0].shape or np.abs(k - kd[g0]).max() / np.abs(kd[g0]).max() > 1e-6:
                raise DwiError(f"the readout k-space of b {g[0]:g} direction {g[1]} differs from that of b {g0[0]:g}; "
                               f"the DWI path needs one trajectory for all (b, direction) groups")
        group_table = [dict(b=g[0], dir=g[1], direction=list(groups[g][0].direction),
                            bComputed=float(np.mean([s.b for s in groups[g]])), interleaves=len(groups[g]),
                            shots=[s.index for s in groups[g]]) for g in sorted(groups)]
        timing["groupMs"] = (time.perf_counter() - t) * 1e3

        # ---- timing measured from the sequence
        tr = m.tr_slice(sel)
        if not math.isfinite(tr):
            tr = float(m.block_start[-1] + m.block_dur[-1])
            warnings.append("the slice is acquired once; TR is taken as the sequence duration")
        ti, period = m.prep_timing(real)
        if ti is not None and not (period is not None and math.isfinite(period)):
            period = tr
            warnings.append(f"one prep pulse per acquisition of the slice; its steady state assumes it repeats every TR ({tr:.3f} s)")
        s0 = real[0]
        t_adc = m.imaging_times(s0)
        k0 = m.readout_k(s0)
        te_est = float(t_adc[int(np.argmin(np.linalg.norm(k0, axis=1)))] - m.rf_mid(s0.exc))
        te_def = float(m.defs["TE"].split()[0]) if "TE" in m.defs else None
        te = te_def or te_est
        if te_def is not None and abs(te_def - te_est) > 2e-3:
            warnings.append(f"TE in [DEFINITIONS] is {te_def * 1e3:.2f} ms but the k-space centre is sampled {te_est * 1e3:.2f} ms after the "
                            f"excitation (partial Fourier or an asymmetric echo); the truth uses {te_def * 1e3:.2f} ms")
        if "SPAIRRepetitionTime" in m.defs and period is not None and math.isfinite(period):
            pdef = float(m.defs["SPAIRRepetitionTime"].split()[0])
            if abs(pdef - period) > 1e-3:
                warnings.append(f"the prep pulses repeat every {period:.4f} s but SPAIRRepetitionTime is {pdef:g} s")

        # ---- recon geometry
        if "FOV" not in m.defs:
            raise DwiError("the sequence has no FOV in [DEFINITIONS]; the DWI path needs it for the reconstruction")
        fov = float(m.defs["FOV"].split()[0]) * 1e3
        mdef = m.defs.get("Matrix") or m.defs.get("kSpaceBaseResolution")
        kall = kd[g0]
        kmax = float(np.abs(kall).max())
        matrix = int(float(mdef.split()[0])) if mdef else int(round(2 * kmax * fov * 1e-3))
        if not 8 <= matrix <= 512:
            raise DwiError(f"recon matrix {matrix} from the sequence is outside 8..512")
        ky = kall[:, 1]
        if ky.max() > 0 and -ky.min() < 0.8 * ky.max() or ky.min() < 0 and ky.max() < 0.8 * -ky.min():
            warnings.append("k-space is sampled asymmetrically in ky (partial Fourier); the NUFFT is a zero-filled adjoint, so the "
                            "images are blurred along y. Trace ratios and ADC are still comparable with the truth")

        # ---- weights
        exc_keys = {m.rf_key(s.exc) for s in real}
        ref_keys = {m.rf_key(s.ref[0]) for s in real}
        if len(exc_keys) != 1 or len(ref_keys) != 1:
            raise DwiError(f"the slice uses {len(exc_keys)} different excitation and {len(ref_keys)} different refocusing pulses; "
                           f"the weight model needs one pair per slice")
        exc_blk, ref_blk = m.block(s0.exc), m.block(s0.ref[0])
        prep_blk = m.block(s0.prep[-1]) if s0.prep else None
        if len(s0.prep) > 1:
            warnings.append(f"{len(s0.prep)} prep pulses per shot; only the last one is modelled")
        mom = bloch.inplane_moment_after_centre(exc_blk)
        cyc = abs(mom) * (ph.x_mm[-1] - ph.x_mm[0]) * 1e-3
        if cyc > .05:
            warnings.append(f"the excitation block's gx area after the RF centre spans {cyc:.2f} cycles over the phantom; the weight model assumes ~0")
        step, marg = BLOCH["df_hz"], BLOCH["f_margin_hz"]
        lo = math.floor((min(min(float(d.min()) for d in df_all), 0.0) - marg) / step) * step
        hi = math.ceil((max(max(float(d.max()) for d in df_all), 0.0) + marg) / step) * step
        freqs = np.arange(lo, hi + step / 2, step)
        hw, dz = BLOCH["z_halfwidth_mm"], BLOCH["dz_mm"]
        z_abs = z_mm * 1e-3 + np.arange(-hw, hw + dz / 2, dz) * 1e-3
        progress(0, 1, "Bloch weights of the excitation and refocusing pulses")
        t = time.perf_counter()
        wkey = _wave_hash(exc_blk, ref_blk, extra=np.r_[z_abs, freqs, ph.x_mm].tobytes() + settings.convention.encode() + str(m.rf_raster).encode())
        w = _WEIGHTS.get(wkey)
        if w is None:
            try:
                w = bloch.echo_weight(exc_blk, ref_blk, ph.x_mm, z_abs, freqs, settings.convention, m.rf_raster, dev)
            except NotImplementedError as error:
                raise DwiError(str(error)) from error
            _WEIGHTS[wkey] = w
            while len(_WEIGHTS) > WEIGHT_CACHE:
                _WEIGHTS.pop(next(iter(_WEIGHTS)))
        else:
            timing["blochCached"] = 1.0
        mz_prep = bloch.spectral_mz(prep_blk, freqs, settings.convention, m.rf_raster, dev) if prep_blk is not None else np.ones(len(freqs))
        timing["blochMs"] = (time.perf_counter() - t) * 1e3
        x0, f0 = int(np.argmin(np.abs(ph.x_mm))), int(np.argmin(np.abs(freqs)))
        if settings.normalise:
            norm = w[x0, f0]
            if abs(norm) < 1e-9:
                warnings.append("the echo weight at the FOV centre is ~0 (the slab misses x = 0); images are not normalised")
            else:
                w = w / norm
        wv = _interp_weight(w, ph.x_mm, freqs, vox["x_mm"], df_vox)
        prep_factor = bloch.steady_mz(np.interp(df_vox, freqs, mz_prep), period, ti, vox["T1"]) if prep_blk is not None else np.ones(len(df_vox))
        weight = wv * prep_factor
        src = ph.sources(vox, fov)
        src_names = list(src)
        coils = weight[None, :] * np.stack([src[k] for k in src_names])
        chunks: dict[int, list] = {}

        def data_chunks(samples_per_rep: int) -> list:
            """SimData over voxel chunks small enough for one repetition's signal tensors (the signal is linear in voxels)."""
            n_vox = len(vox["PD"])
            per = max(1024, int(_voxel_sample_budget(dev) // max(samples_per_rep, 1)))
            count = max(1, math.ceil(n_vox / per))
            if count not in chunks:
                edges = np.linspace(0, n_vox, count + 1).astype(int)
                chunks[count] = [mr0sim.sim_data(ph, {k: v[a:b] for k, v in vox.items()}, df_vox[a:b], coils[:, a:b])
                                 for a, b in zip(edges[:-1], edges[1:])]
            return chunks[count]

        recon = rc.Recon(matrix, fov, kd[g0], dev)

        # ---- MRzero per (b, direction)
        nd = settings.dummy_shots
        reps = 2 * (n_il + nd)
        order = [g for b in bvals for g in dirs[b]]
        total = len(order) * reps
        imgs: dict[float, list[np.ndarray]] = {b: [] for b in bvals}
        kerrs = []
        t = time.perf_counter()
        for i, g in enumerate(order):
            shots = groups[g]
            cpath = root / f"carrier_{i}.seq"
            idx_s, ntot = carrier.write_carrier(m, shots, cpath, tr, fov, matrix, z_mm * 1e-3, g[0], shots[0].direction, nd, tag="pulseos")
            try:
                seq, kerr = mr0sim.load_carrier(cpath, reps, idx_s, kd[g], ntot, settings.k_tol)
            except RuntimeError as error:
                raise DwiError(f"b {g[0]:g} direction {g[1]}: {error}") from error
            label = f"b {g[0]:g} dir {g[1]}"
            samples_per_rep = max(int(rep.adc_usage.gt(0).sum()) for rep in seq)
            parts = data_chunks(samples_per_rep)
            sig = 0
            for c, data in enumerate(parts):
                def step(done: int, _total: int, c: int = c, n: int = len(parts), base: int = i * reps, label: str = label) -> None:
                    chunk = f", voxel chunk {c + 1}/{n}" if n > 1 else ""
                    progress(base + (c * reps + min(done, reps)) // n, total, f"{label}: repetition {done}/{reps}{chunk}")

                with _mrzero_progress(step):
                    sig = sig + _run_mrzero(seq, data, settings, dev)
            sig = sig[idx_s]
            kerrs.append(kerr)
            imgs[g[0]].append(recon.image(sig.T[None])[0])
        timing["simulateMs"] = (time.perf_counter() - t) * 1e3

    # ---- trace, ADC, truth, metrics
    t = time.perf_counter()
    multi_b = len(bvals) > 1
    tr_total = np.stack([rc.geo_trace(np.stack([im.sum(0) for im in imgs[b]])) for b in bvals])
    tr_infov = np.stack([rc.geo_trace(np.stack([im[0] for im in imgs[b]])) for b in bvals])
    truth = np.stack([np.abs(recon.truth(ph, rc.amplitude_grid(ph, vox, weight * src["in_fov"], b, te, tr))) for b in bvals])
    adc = np.stack([rc.adc_fit(tr_total, bvals), rc.adc_fit(tr_infov, bvals), rc.adc_fit(truth, bvals)]) if multi_b else None
    XX, YY = np.meshgrid(recon.centres, recon.centres, indexing="ij")
    circ = np.hypot(XX, YY) <= fov / 2
    labels = ph.labels_on(recon.centres, recon.centres)
    rois = {r: labels == ph.label[r] for r in ph.rois}
    metrics = []
    for bi, b in enumerate(bvals):
        ref = tr_infov[bi][circ]
        nref = float(np.linalg.norm(ref))
        nrmse = float(np.linalg.norm(tr_total[bi][circ] - ref) / nref) if nref > 0 else float("nan")
        out_src = np.stack([im[1:].sum(0) for im in imgs[b]])
        for r, mask in rois.items():
            if mask.sum() < MIN_ROI_PIXELS:
                continue
            sig_r = float(tr_infov[bi][mask].mean())
            row = dict(b=b, roi=r, pixels=int(mask.sum()), nrmseInFovPct=100 * nrmse, traceInFov=sig_r,
                       traceTotal=float(tr_total[bi][mask].mean()), traceTruth=float(truth[bi][mask].mean()),
                       aliasPct=float(100 * np.sqrt(np.mean(np.abs(out_src[:, mask]) ** 2)) / sig_r) if sig_r > 0 else None)
            if multi_b:
                row.update(adcTotal=float(adc[0][mask].mean()), adcInFov=float(adc[1][mask].mean()), adcTruth=float(adc[2][mask].mean()))
            metrics.append(row)
    roi_index = np.zeros(labels.shape, np.float32)
    for i, (r, mask) in enumerate(rois.items()):
        roi_index[mask] = i + 1
    arrays = {
        "dwi": _image(np.stack([im.sum(0) for b in bvals for im in imgs[b]])).astype(np.complex64),
        "sources": _image(np.stack([im for b in bvals for im in imgs[b]])).astype(np.complex64),
        "trace": _image(tr_total).astype(np.float32),
        "infov": _image(tr_infov).astype(np.float32),
        "truth": _image(truth).astype(np.float32),
        "rois": _image(roi_index).astype(np.float32),
    }
    if multi_b:
        arrays["adc"] = _image(adc).astype(np.float32)
    timing["reconMs"] = (time.perf_counter() - t) * 1e3
    rf_table = [dict(role=c.role, flipDeg=None if c.role == "prep" else round(float(c.flip_deg), 2),
                     z0Mm=None if c.z0_mm is None else round(float(c.z0_mm), 3), freqHz=round(float(c.freq_hz), 2),
                     selectiveAxes=c.selective_axes) for c in m.rf_classes.values()]
    stats = {
        "bValues": bvals,
        "allBValues": all_b,
        "groups": [{k: v for k, v in g.items() if k != "shots"} | {"shots": len(g["shots"])} for g in group_table
                   if any(abs(g["b"] - b) < 1e-6 for b in bvals)],
        "sources": src_names,
        "rois": list(rois),
        "metrics": metrics,
        "convention": settings.convention,
        "b0": ("real" if settings.b0 else "zero") if maps is None else ("map" if settings.b0 else "zero"),
        "sequenceSlice": {"positionMm": z_mm, "index": next(iter(idx)) if len(idx) == 1 and None not in idx else None,
                          "positionsMm": [round(v, 3) for v in (m.slice_positions_mm or zs)]},
        "measured": {"trS": tr, "teS": te, "teEchoS": te_est, "prepTiS": ti, "prepPeriodS": period if period is None or math.isfinite(period) else None,
                     "dummyShots": nd},
        "matrix": matrix,
        "fovMm": fov,
        "kRelativeErrorMax": max(kerrs),
        "excAfterCentreGxCycles": cyc,
        "shots": len(m.shots),
        "shotsWithoutAdc": sum(s.is_dummy for s in m.shots),
        "rf": rf_table,
        "phantomVoxels": int(len(vox["PD"])),
        "fatHz": fat_hz if bool(vox["is_fat"].any()) else None,
    }
    if max(kerrs) > settings.k_tol / 2:
        warnings.append(f"MRzero's k-space differs from the gradient integral by up to {max(kerrs):.1e}")
    return DwiResult(arrays=arrays, stats=stats, timing=timing, warnings=warnings, slice=applied_slice)


def _wave_hash(*blocks, extra: bytes = b"") -> str:
    """Content hash of RF blocks (shape, timing, offsets, gradients) plus the grids: the key of the Bloch weight cache."""
    import hashlib

    h = hashlib.sha256(extra)
    for blk in blocks:
        rf = blk.rf
        for arr in (np.asarray(rf.signal), np.asarray(rf.t), np.array([rf.freq_offset, rf.phase_offset, rf.delay, blk.block_duration])):
            h.update(np.ascontiguousarray(arr).tobytes())
        for ax in ("gx", "gy", "gz"):
            ev = getattr(blk, ax, None)
            if ev is not None:
                for arr in bloch.grad_points(ev):
                    h.update(np.ascontiguousarray(arr).tobytes())
    return h.hexdigest()


def _voxel_sample_budget(dev: torch.device) -> float:
    """Voxels x samples per MRzero call: the free GPU memory over ~12 complex64 tensors of that size (MRzero's main pass
    holds several per repetition, plus the allocator's slack), or a fixed CPU budget."""
    if dev.type == "cuda":
        torch.cuda.empty_cache()
        free, _ = torch.cuda.mem_get_info(dev)
        return free / 8 / 12
    return CPU_VOXEL_SAMPLES


def _parse(path: Path, convention: str, dev: torch.device) -> seqscan.Master:
    try:
        return seqscan.Master(path, convention, device=dev, log=lambda *a: None)
    except NotImplementedError as error:
        raise DwiError(f"{error}. The DWI path simulates spin-echo sequences only") from error
    except ValueError as error:
        raise DwiError(f"the .seq file cannot be read for the DWI path: {error}") from error


def _collapse_averages(m: seqscan.Master, groups: dict) -> tuple[dict, int]:
    """Within a (b, direction) group, shots with the same readout k-space are averages: keep the first of each."""
    out, dropped = {}, 0
    for g, shots in groups.items():
        kept, ks = [], []
        for s in shots:
            k = m.readout_k(s)
            if any(k.shape == q.shape and np.abs(k - q).max() <= 1e-6 * max(np.abs(q).max(), 1e-9) for q in ks):
                dropped += 1
                continue
            kept.append(s)
            ks.append(k)
        for i, s in enumerate(kept):
            s.interleaf = i
        out[g] = kept
    return out, dropped


def _run_mrzero(seq, data, settings: DwiSettings, dev: torch.device) -> np.ndarray:
    import MRzeroCore as mr0

    graph = mr0.compute_graph(seq, data, settings.max_states, settings.min_state_mag)
    if dev.type == "cuda":
        seq, data = seq.cuda(), data.cuda()
    sig = mr0.execute_graph(graph, seq, data, min_emitted_signal=settings.min_signal, min_latent_signal=settings.min_signal,
                            print_progress=True)
    sig = sig.cpu().numpy()
    if not np.isfinite(sig).all():
        raise RuntimeError("non-finite MRzero signal")
    return sig
