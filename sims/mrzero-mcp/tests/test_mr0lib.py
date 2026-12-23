"""CPU unit checks of the vendored mr0lib: the 15 checks of mrzero-seq-sim's ``mr0_selftest.py``, as pytest.

Cayley-Klein hard pulse vs the Rabi formula; SPAIR steady state vs closed form; a synthetic multi-slice
spin-echo master (Gaussian fat-sat prep, sinc 90/180, x diffusion lobes, a dummy shot, readout shots)
built with pypulseq -> shot segmentation, RF roles, slab centres, dummy detection, gradient-integrated b
vs the Stejskal-Tanner trapezoid formula, readout k vs pypulseq ``calculate_kspace``, the carrier's
signature, padding and prep removal, and the RF phase-sign convention (a phase-baked 90 under
``builder`` vs ``siemens_xa`` -> slab mismatch detected).
"""
from __future__ import annotations

import copy
import warnings

import numpy as np
import pytest

from mrzero_mcp.mr0lib import bloch, carrier, seqscan, seqtext

GAMMA = bloch.GAMMA_HZ


def build_master(path, phase_baked=False):
    """Three slices at -6/0/+6 mm, one dummy shot, then 2 x (b shots, k shots) per slice."""
    import pypulseq as pp

    sysm = pp.Opts(max_grad=80, grad_unit="mT/m", max_slew=150, slew_unit="T/m/s", rf_ringdown_time=30e-6,
                   rf_dead_time=100e-6, adc_dead_time=10e-6, gamma=GAMMA)
    seq = pp.Sequence(sysm)
    thk = 4e-3
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        fs = pp.make_gauss_pulse(flip_angle=np.deg2rad(110), system=sysm, duration=8e-3, bandwidth=200,
                                 freq_offset=-440, use="saturation")
        rf90, gz90, gzr = pp.make_sinc_pulse(flip_angle=np.pi / 2, system=sysm, duration=3e-3, slice_thickness=thk,
                                             apodization=0.5, time_bw_product=4, return_gz=True, use="excitation")
        rf180, gz180, _ = pp.make_sinc_pulse(flip_angle=np.pi, system=sysm, duration=3e-3, slice_thickness=thk,
                                             apodization=0.5, time_bw_product=4, phase_offset=np.pi / 2,
                                             return_gz=True, use="refocusing")
        adc_b = pp.make_adc(num_samples=64, dwell=10e-6, system=sysm)
    spoil = pp.make_trapezoid("z", area=4000, duration=2e-3, system=sysm)
    G = 60e-3 * GAMMA   # Hz/m
    gd = pp.make_trapezoid("x", amplitude=G, flat_time=8e-3, rise_time=0.5e-3, system=sysm)
    gro = pp.make_trapezoid("x", flat_area=64 / 0.2, flat_time=64 * 10e-6, system=sysm)
    adc_k = pp.make_adc(num_samples=64, dwell=10e-6, delay=gro.rise_time, system=sysm)
    gpre = pp.make_trapezoid("x", area=-gro.area / 2, duration=1e-3, system=sysm)
    gpy = pp.make_trapezoid("y", area=37.0, duration=1e-3, system=sysm)
    z_list = [-6e-3, 0.0, 6e-3]
    tr_slot = 0.12

    def add_shot(z, kind, adc_on=True):
        r90, r180 = copy.deepcopy(rf90), copy.deepcopy(rf180)
        f90 = gz90.amplitude * z
        if phase_baked:
            r90.signal = r90.signal * np.exp(2j * np.pi * f90 * r90.t)
        else:
            r90.freq_offset = f90
        r180.freq_offset = gz180.amplitude * z
        t0 = float(sum(seq.block_durations.values()))
        seq.add_block(fs)
        seq.add_block(spoil)
        seq.add_block(r90, gz90)
        seq.add_block(gzr)
        if kind == "b":
            seq.add_block(gd)
        seq.add_block(pp.make_delay(2e-3))
        seq.add_block(r180, gz180)
        seq.add_block(pp.make_delay(2e-3))
        if kind == "b":
            seq.add_block(gd)
            seq.add_block(adc_b) if adc_on else seq.add_block(pp.make_delay(adc_b.num_samples * adc_b.dwell + 20e-6))
        else:
            seq.add_block(gpre, gpy)
            seq.add_block(gro, adc_k) if adc_on else seq.add_block(gro)
        fill = tr_slot - (float(sum(seq.block_durations.values())) - t0)
        seq.add_block(pp.make_delay(round(fill / 1e-5) * 1e-5))

    add_shot(z_list[0], "b", adc_on=False)          # dummy
    for _ in range(2):
        for z in z_list:
            add_shot(z, "b")
        for z in z_list:
            add_shot(z, "k")
    seq.set_definition("FOV", [0.2, 0.2, thk])
    seq.set_definition("SlicePositions", z_list)
    seq.set_definition("TE", 0.03)
    seq.write(str(path))
    return seq, dict(G=G, delta=gd.flat_time + gd.rise_time, eps=gd.rise_time)


def stejskal(G, delta, Delta, eps):
    return (2 * np.pi * G) ** 2 * (delta ** 2 * (Delta - delta / 3) + eps ** 3 / 30 - delta * eps ** 2 / 6) * 1e-6


@pytest.fixture(scope="module")
def synthetic(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("mr0lib")
    path = tmp / "synthetic_se.seq"
    seq, meta = build_master(path)
    m = seqscan.Master(path, "builder", device="cpu", log=lambda *a: None)
    sel = [s for s in m.shots if abs(s.z_mm - 6.0) < .6 and not s.is_dummy]
    groups = m.annotate(sel)
    return dict(tmp=tmp, seq=seq, meta=meta, m=m, sel=sel, groups=groups)


@pytest.fixture(scope="module")
def baked(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("mr0lib_baked")
    path = tmp / "synthetic_se_baked.seq"
    build_master(path, phase_baked=True)
    return (seqscan.Master(path, "builder", device="cpu", log=lambda *a: None),
            seqscan.Master(path, "siemens_xa", device="cpu", log=lambda *a: None))


def test_cayley_klein_hard_pulse_vs_rabi():
    import pypulseq as pp

    sysm = pp.Opts(rf_dead_time=100e-6, rf_ringdown_time=30e-6, gamma=GAMMA)
    seq = pp.Sequence(sysm)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        seq.add_block(pp.make_block_pulse(flip_angle=np.pi / 2, duration=1e-3, system=sysm))
    freqs = np.array([0.0, 150.0, -400.0, 1000.0])
    mz = bloch.spectral_mz(seq.get_block(1), freqs)
    A = 250.0
    beff = np.sqrt(A ** 2 + freqs ** 2)
    mz_ref = 1 - 2 * (A / beff) ** 2 * np.sin(np.pi * beff * 1e-3) ** 2
    assert np.abs(mz - mz_ref).max() < 2e-3


def test_prep_steady_state_inversion_null():
    t1 = 0.35
    assert abs(bloch.steady_mz(np.array([-1.0]), 1e6, t1 * np.log(2), np.array([t1]))[0]) < 1e-9


def test_prep_steady_state_closed_form_at_ti_zero():
    t1 = 0.35
    e = np.exp(-0.5 / t1)
    v = bloch.steady_mz(np.array([-1.0]), 0.5, 0.0, np.array([t1]))[0]
    assert abs(v + (1 - e) / (1 + e)) < 1e-12


def test_rf_roles(synthetic):
    assert sorted({c.role for c in synthetic["m"].rf_classes.values()}) == ["exc", "prep", "ref"]


def test_shot_count_and_dummy(synthetic):
    m = synthetic["m"]
    assert len(m.shots) == 13 and sum(s.is_dummy for s in m.shots) == 1


def test_slab_centres(synthetic):
    assert sorted({round(s.z_mm, 1) + 0.0 for s in synthetic["m"].shots}) == [-6.0, 0.0, 6.0]


def test_no_mismatch_builder(synthetic):
    assert not synthetic["m"].slab_mismatch()


def test_peak_flips(synthetic):
    fl = {c.role: c.flip_deg for c in synthetic["m"].rf_classes.values() if c.role in ("exc", "ref")}
    assert abs(fl["exc"] - 90) < 3 and abs(fl["ref"] - 180) < 5


def test_b_vs_stejskal_tanner(synthetic):
    m, meta = synthetic["m"], synthetic["meta"]
    bshots = [s for s in synthetic["sel"] if s.b > 50]
    t_l1 = m.block_start[bshots[0].exc - 1 + 2]       # first lobe block (exc, gzr, lobe)
    t_l2 = m.block_start[bshots[0].ref[0] - 1 + 2]    # second lobe block (ref, delay, lobe)
    Delta = t_l2 - t_l1
    b_ref = stejskal(meta["G"], meta["delta"], Delta, meta["eps"])
    B = m.b_matrix(bshots[0])
    assert abs(B[0, 0] - b_ref) / b_ref < 2e-3


def test_groups(synthetic):
    groups = synthetic["groups"]
    assert len(groups) == 2 and all(len(v) == 2 for v in groups.values())


def test_readout_k_vs_pypulseq(synthetic):
    m, seq = synthetic["m"], synthetic["seq"]
    k_adc = seq.calculate_kspace()[0]
    s_k = [s for s in m.shots if not s.is_dummy and m.row(m.imaging_adcs(s)[0])[3] != 0][0]
    j = [s for s in m.shots if not s.is_dummy].index(s_k)
    kk = m.readout_k(s_k)
    ref = k_adc[:2, j * 64:(j + 1) * 64].T
    assert np.abs(kk - ref).max() / np.abs(ref).max() < 1e-5


def _carrier(synthetic):
    m, groups = synthetic["m"], synthetic["groups"]
    g = next(iter(groups))
    out = synthetic["tmp"] / "carrier.seq"
    idx, ntot = carrier.write_carrier(m, groups[g], out, 0.5, 200, 64, 6e-3, g[0], groups[g][0].direction, dummy_shots=1)
    body, _, _ = seqtext.unsigned_body(out.read_bytes())
    return m, groups[g], seqtext.block_rows(body), idx, ntot


def test_carrier_signed_and_padded(synthetic):
    m, shots, rows, idx, ntot = _carrier(synthetic)
    per = shots[0].last - shots[0].first + 1
    assert len(rows) == 3 * per
    assert abs(sum(r[1] for r in rows) * m.raster - 1.5) < 1e-9
    assert ntot == 2 * 64 and len(idx) == 128


def test_carrier_prep_removed(synthetic):
    _, shots, rows, _, _ = _carrier(synthetic)
    per = shots[0].last - shots[0].first + 1
    assert all(r[2] == 0 for r in rows[0::per])
    assert all(r[7] == 0 for r in rows)
    assert sum(r[6] != 0 for r in rows[:per]) == 0


def test_phase_baked_builder(baked):
    mb, _ = baked
    assert sorted({round(s.z_exc_mm, 1) + 0.0 for s in mb.shots}) == [-6.0, 0.0, 6.0]
    assert not mb.slab_mismatch()


def test_phase_baked_siemens_xa(baked):
    _, ms = baked
    mis = ms.slab_mismatch()
    assert len(mis) == 9 and all(abs(e + r) < .3 for _, e, r in mis)
