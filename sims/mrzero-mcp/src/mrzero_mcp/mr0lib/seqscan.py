"""Find the shots of a spin-echo Pulseq master and annotate them.

No schedule CSV is needed.  Every RF block is classified once per unique event
(rf id + gradient ids):

* no gradient during the RF and |freq offset| > 20 Hz  -> ``prep`` (SPAIR, CHESS, ...)
* otherwise a Cayley-Klein z-profile at x = 0, df = 0 gives the peak flip:
  >= 135 deg -> ``ref``, 45-135 deg -> ``exc``, else ``other``.

A shot starts at the first prep/exc that follows the previous shot's exc and
runs until the block before the next shot.  Shots without ADC are dummies.
For each shot the slice position comes from the RF profiles (the ref profile
when there is one), and on request the b-matrix and the readout k-space are
integrated from the gradients (exc midpoint -> ADC, sign flip at each ref
midpoint), so the (slice, b, direction, interleaf) of every shot is known.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

import numpy as np

from . import bloch, seqtext

GAMMA_HZ = bloch.GAMMA_HZ


def open_sequence(path):
    import pypulseq as pp
    system = pp.Opts(max_grad=1000, grad_unit="mT/m", max_slew=1000, slew_unit="T/m/s", gamma=GAMMA_HZ,
                     rf_dead_time=100e-6, rf_ringdown_time=30e-6, adc_dead_time=10e-6)
    seq = pp.Sequence(system)
    # Keep every event under its own ID: the shot analysis keys events by the IDs in the text. pypulseq 1.5
    # also fails to deduplicate some 1.4 files (arbitrary gradients without first/last).
    import inspect
    extra = {"remove_duplicates": False} if "remove_duplicates" in inspect.signature(seq.read).parameters else {}
    seq.read(str(path), detect_rf_use=False, **extra)
    return seq


@dataclass
class RFClass:
    key: tuple
    role: str
    flip_deg: float
    z0_mm: float | None
    freq_hz: float
    selective_axes: str
    profile_fwhm_mm: float | None = None


@dataclass
class Shot:
    index: int
    first: int                      # block ids (1-based, as in the file)
    last: int
    prep: list = field(default_factory=list)
    exc: int | None = None
    ref: list = field(default_factory=list)
    adc: list = field(default_factory=list)
    start_s: float = 0.0
    z_mm: float | None = None
    z_exc_mm: float | None = None
    slice_index: int | None = None
    b: float | None = None
    b_nominal: float | None = None
    direction: tuple | None = None
    group: tuple | None = None
    interleaf: int | None = None
    readout_key: tuple | None = None

    @property
    def is_dummy(self):
        return not self.adc


class Master:
    """A parsed Pulseq master: text rows, pypulseq object, block timing, classified RF and shots."""

    def __init__(self, path, convention="builder", z_scan_mm=(-80.0, 80.0, 0.25), device="cpu", log=print):
        self.path = path
        self.convention = convention
        self.log = log
        raw = open(path, "rb").read()
        self.raw = raw
        self.sha256 = hashlib.sha256(raw).hexdigest()
        self.body, self.trailer, self.md5 = seqtext.unsigned_body(raw)
        self.defs = seqtext.definitions(self.body)
        self.rows = seqtext.block_rows(self.body)
        self.raster = float(self.defs.get("BlockDurationRaster", "1e-5"))
        self.rf_raster = float(self.defs.get("RadiofrequencyRasterTime", "1e-6"))
        dur = np.array([r[1] for r in self.rows], float) * self.raster
        self.block_start = np.r_[0.0, np.cumsum(dur)[:-1]]
        self.block_dur = dur
        self.pp = open_sequence(path)
        self._blocks = {}
        self.device = device
        self.z_scan = np.arange(z_scan_mm[0], z_scan_mm[1] + 1e-9, z_scan_mm[2])
        self.rf_classes: dict[tuple, RFClass] = {}
        self._classify_rf()
        self.shots = self._segment()
        self._assign_slices()

    # ---------------------------------------------------------------- RF
    def row(self, bid):
        return self.rows[bid - 1]

    def rf_key(self, bid):
        r = self.row(bid)
        return (r[2], r[3], r[4], r[5], r[1])   # rf, gx, gy, gz, duration

    def block(self, bid):
        blk = self._blocks.get(bid)
        if blk is None:
            blk = self._blocks[bid] = self.pp.get_block(bid)
        return blk

    def _classify_rf(self):
        for bid, r in enumerate(self.rows, 1):
            if r[2] == 0:
                continue
            key = self.rf_key(bid)
            if key in self.rf_classes:
                continue
            blk = self.block(bid)
            axes = "".join(a[-1] for a in ("gx", "gy", "gz") if bloch.rf_window_grad(blk, a) > 100.0)
            freq = float(blk.rf.freq_offset)
            if not axes and abs(freq) > 20:
                self.rf_classes[key] = RFClass(key, "prep", float("nan"), None, freq, axes)
                continue
            mxy, beta2 = bloch.z_profile(blk, self.z_scan * 1e-3, self.convention, self.rf_raster, self.device)
            flip_exc = float(np.degrees(np.arcsin(np.clip(mxy.max(), 0, 1))))
            flip = float(np.degrees(2 * np.arcsin(np.clip(np.sqrt(beta2.max()), 0, 1))))
            role = "ref" if flip >= 135 else "exc" if flip >= 45 else "other"
            prof = beta2 if role == "ref" else mxy
            z0 = fwhm = None
            if "z" in axes and prof.max() > 0:
                w = np.where(prof >= .5 * prof.max(), prof, 0.0)
                z0 = float(np.sum(w * self.z_scan) / np.sum(w))
                above = self.z_scan[prof >= .5 * prof.max()]
                fwhm = float(above.max() - above.min())
                if prof[0] > .1 * prof.max() or prof[-1] > .1 * prof.max():
                    self.log(f"  warning: RF {key} profile not contained in the z scan window")
            self.rf_classes[key] = RFClass(key, role, flip if role == "ref" else flip_exc, z0, freq, axes, fwhm)

    def role(self, bid):
        r = self.row(bid)
        return self.rf_classes[self.rf_key(bid)].role if r[2] else None

    # ---------------------------------------------------------------- shots
    def _segment(self):
        shots, cur = [], None
        pending_prep = []
        for bid, r in enumerate(self.rows, 1):
            role = self.role(bid)
            if role == "prep":
                if cur is not None and cur.exc is not None:
                    cur.last = bid - 1
                    shots.append(cur)
                    cur = None
                pending_prep.append(bid)
            elif role == "exc":
                if cur is not None and cur.exc is not None:
                    cur.last = bid - 1
                    shots.append(cur)
                first = pending_prep[0] if pending_prep else bid
                cur = Shot(len(shots), first, bid, prep=list(pending_prep), exc=bid)
                pending_prep = []
            elif role in ("ref", "other"):
                if cur is None:
                    continue
                if role == "other":
                    raise NotImplementedError(f"Block {bid}: RF with peak flip < 45 deg inside a shot (GRE/"
                                              f"low-flip designs are not supported, see model.md)")
                cur.ref.append(bid)
            if r[6] and cur is not None:
                cur.adc.append(bid)
        if cur is not None:
            cur.last = len(self.rows)
            shots.append(cur)
        for i, s in enumerate(shots):
            s.index = i
            s.start_s = float(self.block_start[s.first - 1])
        return shots

    def rf_mid(self, bid):
        rf = self.block(bid).rf
        return float(self.block_start[bid - 1] + rf.delay + rf.shape_dur / 2)

    def _assign_slices(self):
        positions = [float(v) * 1e3 for v in self.defs.get("SlicePositions", "").split()]
        self.slice_positions_mm = positions
        for s in self.shots:
            ce = self.rf_classes[self.rf_key(s.exc)]
            s.z_exc_mm = ce.z0_mm
            if s.ref:
                cr = self.rf_classes[self.rf_key(s.ref[0])]
                s.z_mm = cr.z0_mm if cr.z0_mm is not None else ce.z0_mm
            else:
                s.z_mm = ce.z0_mm
            if s.z_mm is not None and positions:
                d = np.abs(np.array(positions) - s.z_mm)
                if d.min() < 0.5:
                    s.slice_index = int(np.argmin(d))

    def slab_mismatch(self):
        """Shots whose exc and ref slab centres differ by more than 0.5 mm (sign-convention problems)."""
        out = []
        for s in self.shots:
            if s.ref and s.z_exc_mm is not None and s.z_mm is not None and abs(s.z_exc_mm - s.z_mm) > .5:
                out.append((s.index, s.z_exc_mm, s.z_mm))
        return out

    # ---------------------------------------------------------------- gradients
    def _pl(self, first, last, axis):
        """Piecewise-linear gradient (knots t [s abs], g [Hz/m]) over blocks first..last."""
        ts, gs = [], []
        col = {"x": 3, "y": 4, "z": 5}[axis]
        for bid in range(first, last + 1):
            if self.row(bid)[col] == 0:
                continue
            ev = getattr(self.block(bid), "g" + axis)
            t, g = bloch.grad_points(ev)
            ts.append(t + self.block_start[bid - 1])
            gs.append(g)
        if not ts:
            return np.array([self.block_start[first - 1], self.block_start[last - 1] + self.block_dur[last - 1]]), np.zeros(2)
        t, g = np.concatenate(ts), np.concatenate(gs)
        order = np.argsort(t, kind="stable")
        return t[order], g[order]

    @staticmethod
    def _integral(t, g, t_eval):
        """Exact integral of the piecewise-linear (t, g) from -inf to each t_eval (g = 0 outside)."""
        cum = np.r_[0, np.cumsum((g[1:] + g[:-1]) * np.diff(t) / 2)]
        t_eval = np.asarray(t_eval, float)
        ix = np.clip(np.searchsorted(t, t_eval, side="right") - 1, 0, len(t) - 2)
        dlt = np.clip(t_eval - t[ix], 0, None)
        span = t[ix + 1] - t[ix]
        slope = np.divide(g[ix + 1] - g[ix], span, out=np.zeros_like(span), where=span > 0)
        val = cum[ix] + g[ix] * dlt + .5 * slope * dlt ** 2
        val = np.where(t_eval < t[0], 0.0, val)
        return np.where(t_eval >= t[-1], cum[-1], val)

    def kspace(self, shot: Shot, t_eval, axes="xyz"):
        """k [1/m] at absolute times, zero at the exc midpoint, negated at every ref midpoint."""
        t_eval = np.asarray(t_eval, float)
        t_exc = self.rf_mid(shot.exc)
        flips = [self.rf_mid(b) for b in shot.ref]
        out = []
        for ax in axes:
            t, g = self._pl(shot.first, shot.last, ax)
            K = lambda tt: self._integral(t, g, np.atleast_1d(np.asarray(tt, float)))
            k = K(t_eval) - K(t_exc)[0]
            k_start, t_start = 0.0, t_exc
            for tf in flips:                       # refocusing pulses in time order
                k_before = k_start + K(tf)[0] - K(t_start)[0]
                k_start, t_start = -k_before, tf
                k = np.where(t_eval >= tf, k_start + K(t_eval) - K(tf)[0], k)
            out.append(k)
        return np.stack(out, axis=-1)

    def adc_times(self, bid):
        adc = self.block(bid).adc
        return self.block_start[bid - 1] + adc.delay + (np.arange(adc.num_samples) + .5) * adc.dwell

    def imaging_adcs(self, shot: Shot):
        """The imaging ADC blocks of a shot: every ADC block with the largest sample count, in time order.

        A spiral shot has one (navigators and noise scans are shorter); an EPI shot has one per line.
        """
        n = [self.block(b).adc.num_samples for b in shot.adc]
        return [b for b, k in zip(shot.adc, n) if k == max(n)]

    def imaging_adc(self, shot: Shot):
        """The first imaging ADC block of a shot."""
        return self.imaging_adcs(shot)[0]

    def imaging_times(self, shot: Shot):
        """Sample times of all imaging ADC blocks of a shot, concatenated in time order."""
        return np.concatenate([self.adc_times(b) for b in self.imaging_adcs(shot)])

    def b_matrix(self, shot: Shot, dt=2e-6):
        """b-matrix [s/mm^2] from the exc midpoint to the first imaging ADC sample."""
        t0 = self.rf_mid(shot.exc)
        t1 = self.adc_times(self.imaging_adc(shot))[0]
        tt = np.arange(t0, t1, dt)
        k = self.kspace(shot, tt)
        B = (2 * np.pi) ** 2 * (k.T @ k) * dt * 1e-6
        return B

    def readout_k(self, shot: Shot):
        return self.kspace(shot, self.imaging_times(shot), axes="xy")

    # ---------------------------------------------------------------- grouping
    def annotate(self, shots):
        """b, nominal b, direction, (b, dir) group and interleaf for the given (non-dummy) shots."""
        nominal = [float(v) for v in self.defs.get("BValues_s_mm2", "").split()] or None
        for s in shots:
            B = self.b_matrix(s)
            s.b = float(np.trace(B))
            w, v = np.linalg.eigh(B)
            d = v[:, -1]
            d = d * np.sign(d[np.argmax(np.abs(d))])
            s.direction = tuple(float(v) + 0.0 for v in np.round(d, 4))
            if nominal:
                s.b_nominal = min(nominal, key=lambda x: abs(x - s.b))
                if abs(s.b_nominal - s.b) > max(10.0, .15 * s.b_nominal):
                    self.log(f"  warning: shot {s.index} b = {s.b:.1f} far from nominal {nominal}")
            else:
                s.b_nominal = float(np.round(s.b, -1))
            r = self.row(self.imaging_adc(s))
            s.readout_key = (r[3], r[4], r[6])
        # directions: greedy clustering per nominal b
        groups: dict[tuple, list] = {}
        dir_list: dict[float, list] = {}
        for s in shots:
            dl = dir_list.setdefault(s.b_nominal, [])
            dv = np.array(s.direction)
            for i, ref in enumerate(dl):
                if abs(float(dv @ ref)) > .95:
                    di = i
                    break
            else:
                dl.append(dv)
                di = len(dl) - 1
            s.group = (s.b_nominal, di)
            groups.setdefault(s.group, []).append(s)
        for g, members in groups.items():
            for i, s in enumerate(members):
                s.interleaf = i
        return groups

    def tr_slice(self, shots):
        starts = np.sort([s.start_s for s in shots])
        return float(np.median(np.diff(starts))) if len(starts) > 1 else float("nan")

    def prep_timing(self, shots):
        """Median prep->exc TI and the prep repetition period in the whole master."""
        if not any(s.prep for s in shots):
            return None, None
        ti = np.median([self.rf_mid(s.exc) - self.rf_mid(s.prep[-1]) for s in shots if s.prep])
        prep_key = self.rf_key(shots[0].prep[-1])
        sel_axes = self.rf_classes[prep_key].selective_axes
        if sel_axes:   # selective prep: only this slice's own preps count
            times = sorted(self.rf_mid(s.prep[-1]) for s in shots if s.prep)
        else:          # non-selective: every prep of every slot hits this slice
            times = sorted(self.rf_mid(b) for s in self.shots for b in s.prep if self.rf_key(b) == prep_key)
        period = float(np.median(np.diff(times))) if len(times) > 1 else float("nan")
        return float(ti), period
