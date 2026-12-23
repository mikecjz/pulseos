"""Regenerate the spin-echo EPI DWI fixture of the DWI tests (``se_epi_dwi.seq``).

    sims/mrzero-mcp/.venv/bin/python sims/mrzero-mcp/tests/data/make_dwi_fixtures.py

A "normal" (non-2D-RF) single-shot SE-EPI DWI: fat-sat (Gaussian, -440 Hz), sinc 90 and sinc 180 on z,
Stejskal-Tanner trapezoids, blipped EPI. Three slices at -4, 0, +4 mm; per slice b = 0 and b = 800 s/mm2
along x, y and z, so each slice is excited every four shot slots. Built with the engine environment's pypulseq.
"""
from __future__ import annotations

import copy
import math
import sys
import warnings
from pathlib import Path

import pypulseq as pp

HERE = Path(__file__).parent
SYSTEM = pp.Opts(max_grad=40, grad_unit="mT/m", max_slew=150, slew_unit="T/m/s", rf_ringdown_time=30e-6,
                 rf_dead_time=100e-6, adc_dead_time=10e-6, gamma=42.576e6)
RASTER = 1e-5


def _r(t: float) -> float:
    return math.ceil(t / RASTER - 1e-9) * RASTER


def se_epi_dwi(path: Path, fov=0.22, n=48, thk=4e-3, slices=(-4e-3, 0.0, 4e-3), b=800.0, slot=0.25,
               fat_sat=True, dwell=4e-6) -> dict:
    seq = pp.Sequence(SYSTEM)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        fs = pp.make_gauss_pulse(flip_angle=math.radians(110), system=SYSTEM, duration=8e-3, bandwidth=200,
                                 freq_offset=-440, use="saturation")
        rf90, gz90, gz90r = pp.make_sinc_pulse(flip_angle=math.pi / 2, system=SYSTEM, duration=3e-3, slice_thickness=thk,
                                               apodization=0.5, time_bw_product=4, return_gz=True, use="excitation")
        rf180, gz180, _ = pp.make_sinc_pulse(flip_angle=math.pi, system=SYSTEM, duration=3e-3, slice_thickness=thk,
                                             apodization=0.5, time_bw_product=4, phase_offset=math.pi / 2,
                                             return_gz=True, use="refocusing")
    spoil = pp.make_trapezoid("z", area=4000, duration=3e-3, system=SYSTEM)
    dk = 1 / fov

    # EPI: one readout trapezoid per line, the ky blip at the end of each line (in the fall/rise ramps).
    gx = pp.make_trapezoid("x", flat_area=n * dk, flat_time=_r(n * dwell), system=SYSTEM)
    adc = pp.make_adc(num_samples=n, duration=n * dwell, delay=gx.rise_time + (gx.flat_time - n * dwell) / 2, system=SYSTEM)
    line = pp.calc_duration(gx)
    blip = pp.make_trapezoid("y", area=dk, system=SYSTEM)
    blip.delay = round(max(0.0, line - (blip.rise_time + blip.flat_time + blip.fall_time)) / RASTER) * RASTER
    pre = pp.make_trapezoid("x", area=-gx.area / 2, duration=1e-3, system=SYSTEM)
    pre_y = pp.make_trapezoid("y", area=-n / 2 * dk, duration=1e-3, system=SYSTEM)
    t_centre = pp.calc_duration(pre) + (n // 2) * line + gx.rise_time + gx.flat_time / 2

    # Diffusion lobes on each side of the 180.
    G = 0.9 * SYSTEM.max_grad
    rise = _r(G / SYSTEM.max_slew)
    t180 = pp.calc_duration(rf180, gz180)
    gap = 2e-4

    def b_of(flat: float) -> float:
        delta = flat + rise
        Delta = delta + rise + gap + t180 + gap
        return (2 * math.pi * G) ** 2 * (delta ** 2 * (Delta - delta / 3) + rise ** 3 / 30 - delta * rise ** 2 / 6) * 1e-6

    lo, hi = 1e-4, 60e-3
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if b_of(mid) < b else (lo, mid)
    flat = _r(hi)
    lobe_dur = flat + 2 * rise
    t_exc_after = pp.calc_duration(rf90, gz90) - (rf90.delay + rf90.shape_dur / 2)
    first = t_exc_after + pp.calc_duration(gz90r) + lobe_dur + gap + t180 / 2
    second = t180 / 2 + gap + lobe_dur + t_centre
    half = max(first, second)
    fill1, fill2 = _r(half - first), _r(half - second)

    def shot(z: float, direction: tuple[int, int, int], bval: float) -> None:
        r90, r180 = copy.deepcopy(rf90), copy.deepcopy(rf180)
        r90.freq_offset = gz90.amplitude * z
        r180.freq_offset = gz180.amplitude * z
        t0 = float(sum(seq.block_durations.values()))
        if fat_sat:
            seq.add_block(fs)
            seq.add_block(spoil)
        seq.add_block(r90, gz90)
        seq.add_block(gz90r)
        if fill1 > 0:
            seq.add_block(pp.make_delay(fill1))
        lobes = [pp.make_trapezoid(ax, amplitude=G * w, flat_time=flat, rise_time=rise, system=SYSTEM)
                 for ax, w in zip("xyz", direction) if w and bval > 0]
        seq.add_block(*lobes) if lobes else seq.add_block(pp.make_delay(lobe_dur))
        seq.add_block(pp.make_delay(gap))
        seq.add_block(r180, gz180)
        seq.add_block(pp.make_delay(gap))
        seq.add_block(*lobes) if lobes else seq.add_block(pp.make_delay(lobe_dur))
        if fill2 > 0:
            seq.add_block(pp.make_delay(fill2))
        seq.add_block(pre, pre_y)
        g = gx
        for i in range(n):
            seq.add_block(g, adc, blip) if i < n - 1 else seq.add_block(g, adc)
            g = pp.scale_grad(g, -1)
        seq.add_block(pp.make_delay(1e-3))
        used = float(sum(seq.block_durations.values())) - t0
        if used > slot:
            raise ValueError(f"shot is {used:.4f} s, longer than the slot {slot} s")
        seq.add_block(pp.make_delay(round((slot - used) / RASTER) * RASTER))

    for direction, bval in (((0, 0, 0), 0.0), ((1, 0, 0), b), ((0, 1, 0), b), ((0, 0, 1), b)):
        for z in slices:
            shot(z, direction, bval)
    te = 2 * half
    seq.set_definition("FOV", [fov, fov, thk])
    seq.set_definition("Matrix", [n, n, 1])
    seq.set_definition("SlicePositions", list(slices))
    seq.set_definition("TE", te)
    seq.set_definition("BValues_s_mm2", [0, b])
    seq.set_definition("Name", path.stem)
    ok, report = seq.check_timing()
    if not ok:
        raise ValueError("timing check failed: " + "; ".join(map(str, report[:3])))
    seq.write(str(path))
    return {"te_s": te, "b": b, "b_trapezoid": b_of(flat)}


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "se_epi_dwi.seq"
    print(se_epi_dwi(out))
