"""Cayley-Klein Bloch simulation of the selective pulses of one shot.

Conventions (identical to the 2026-11-01/-09 MRzero runs and the pypulseq builders):
left-handed rotations, RF conjugated, so a positive RF frequency offset with a positive
slice gradient excites positive z.  Siemens XA interpreters apply a phase that is baked
into the RF *shape* with the opposite sign (2026-11-11 phantom2 MID315: a phase-baked
slice offset lands at -z0, a frequency-offset 180 at +z0).  ``convention="siemens_xa"``
reproduces that by conjugating the shape samples only; frequency and phase offsets keep
their sign.
"""
from __future__ import annotations

import math

import numpy as np
import torch

GAMMA_HZ = 42.576e6
CONVENTIONS = ("builder", "siemens_xa")


def grad_points(event):
    """Knot times [s] (relative to block start) and values [Hz/m] of a pypulseq gradient event."""
    if event.type == "trap":
        t = event.delay + np.cumsum([0, event.rise_time, event.flat_time, event.fall_time])
        values = np.array([0, event.amplitude, event.amplitude, 0], float)
    else:
        t = event.delay + np.r_[0, event.tt, event.shape_dur]
        values = np.r_[event.first, event.waveform, event.last].astype(float)
    return np.asarray(t, float), values


def pulse_waveforms(block, dt: float = 1e-6, convention: str = "builder"):
    """Rasterise one RF block on a dt grid: t, b1 [Hz, complex], gx, gy, gz [T/m]."""
    if convention not in CONVENTIONS:
        raise ValueError(f"convention must be one of {CONVENTIONS}")
    rf = block.rf
    t = (np.arange(round(block.block_duration / dt)) + .5) * dt
    shape = np.asarray(rf.signal, complex)
    if convention == "siemens_xa":
        shape = shape.conj()
    rt = np.asarray(rf.t, float)
    idx = np.rint((rf.delay + rt) / dt - .5).astype(int)
    b1 = np.zeros(len(t), dtype=complex)
    if len(rt) > 2 and np.all((idx >= 0) & (idx < len(t))) and np.allclose(t[idx], rf.delay + rt, atol=1e-9, rtol=0):
        b1[idx] = shape * np.exp(1j * (2 * np.pi * rf.freq_offset * rt + rf.phase_offset))
    else:   # off-grid time shape (e.g. block pulses): linear interpolation onto the dt grid
        rel = t - rf.delay
        inside = (rel >= rt[0] - 1e-12) & (rel <= rt[-1] + 1e-12)
        s = np.interp(rel[inside], rt, shape.real) + 1j * np.interp(rel[inside], rt, shape.imag)
        b1[inside] = s * np.exp(1j * (2 * np.pi * rf.freq_offset * rel[inside] + rf.phase_offset))
    grads = []
    for name in ("gx", "gy", "gz"):
        ev = getattr(block, name, None)
        if ev is None:
            grads.append(np.zeros_like(t))
        else:
            knots, values = grad_points(ev)
            grads.append(np.interp(t, knots, values, left=0, right=0) / GAMMA_HZ)
    return (t, b1, *grads)


def rf_window_grad(block, axis: str) -> float:
    """Max |gradient| [Hz/m] on one axis during the RF shape."""
    ev = getattr(block, axis, None)
    if ev is None:
        return 0.0
    rf = block.rf
    knots, values = grad_points(ev)
    tt = np.linspace(rf.delay, rf.delay + rf.shape_dur, 201)
    inside = knots[(knots > rf.delay) & (knots < rf.delay + rf.shape_dur)]
    tt = np.r_[tt, inside]
    return float(np.max(np.abs(np.interp(tt, knots, values, left=0, right=0))))


def cayley_klein(b1, gx, gz, dt, x: torch.Tensor, z: torch.Tensor, df: torch.Tensor):
    """alpha, beta on the broadcast grid of x [m], z [m], df [Hz]. gx, gz in T/m."""
    b1 = [complex(v) for v in b1]
    gx, gz = np.asarray(gx, float), np.asarray(gz, float)
    gx_l, gz_l = gx.tolist(), gz.tolist()
    shape = torch.broadcast_shapes(x.shape, z.shape, df.shape)
    a = torch.ones(shape, dtype=torch.complex128, device=x.device)
    b = torch.zeros_like(a)
    two_pi = 2 * math.pi
    n, index = len(b1), 0
    while index < n:
        if b1[index] == 0:
            stop = index
            while stop < n and b1[stop] == 0:
                stop += 1
            theta = two_pi * (GAMMA_HZ * dt * (float(gx[index:stop].sum()) * x + float(gz[index:stop].sum()) * z)
                              + df * ((stop - index) * dt))
            rot = torch.exp(0.5j * theta)
            a, b = rot * a, rot.conj() * b
            index = stop
            continue
        wz = two_pi * (GAMMA_HZ * (gx_l[index] * x + gz_l[index] * z) + df)
        wx, wy = two_pi * b1[index].real, -two_pi * b1[index].imag
        mag = torch.sqrt(wx * wx + wy * wy + wz * wz)
        sine = torch.sin(-0.5 * dt * mag)
        av = torch.cos(0.5 * dt * mag) - 1j * (wz / mag) * sine
        bv = -1j * ((wx + 1j * wy) / mag) * sine
        a, b = av * a - bv.conj() * b, bv * a + av.conj() * b
        index += 1
    return a, b


def _t(a, device):
    return torch.tensor(np.asarray(a, float), dtype=torch.float64, device=device)


def z_profile(block, z_m: np.ndarray, convention="builder", dt=1e-6, device="cpu"):
    """|Mxy| after excitation from +z and |beta|^2 along z at x = 0, df = 0 (for classification)."""
    _, b1, gx, gy, gz = pulse_waveforms(block, dt, convention)
    zero = _t([0.0], device).reshape(1, 1, 1)
    a, b = cayley_klein(b1, gx, gz, dt, zero, _t(z_m, device).reshape(1, -1, 1), zero)
    mxy = (2 * a.conj() * b).abs().reshape(-1).cpu().numpy()
    beta2 = (b.abs() ** 2).reshape(-1).cpu().numpy()
    return mxy, beta2


def spectral_mz(block, freqs: np.ndarray, convention="builder", dt=1e-6, device="cpu"):
    """Mz/M0 right after a (non-selective) prep pulse at x = z = 0 versus frequency."""
    _, b1, gx, gy, gz = pulse_waveforms(block, dt, convention)
    zero = _t([0.0], device).reshape(1, 1, 1)
    _, b = cayley_klein(b1, gx, gz, dt, zero, zero, _t(freqs, device).reshape(1, 1, -1))
    return (1 - 2 * b.abs() ** 2).reshape(-1).cpu().numpy()


def echo_weight(exc_block, ref_block, x_mm, z_abs_m, freqs, convention="builder", dt=1e-6, device="cuda"):
    """Spin-echo weight w(x, df) = sum_z conj(Mxy90) |beta180|^2 exp(-2 pi i df t_after).

    t_after = exc block end - RF midpoint.  MRzero places its instantaneous pulse at the
    RF midpoint (pulseq_rs importer: rf.delay + shape_duration/2) and then precesses the
    voxel itself; the Cayley-Klein run covers the whole exc block, so the off-resonance
    phase of [midpoint, block end] would be counted twice without this factor.
    """
    _, be, gxe, gye, gze = pulse_waveforms(exc_block, dt, convention)
    _, br, gxr, gyr, gzr = pulse_waveforms(ref_block, dt, convention)
    if np.abs(gye).max() > 0 or np.abs(gyr).max() > 0:
        raise NotImplementedError("Gradient on y during the exc/ref block: only x (in-plane) and z selectivity "
                                  "are modelled. Put 2D RF blips on gx.")
    x = _t(np.asarray(x_mm) * 1e-3, device)[:, None, None]
    z = _t(z_abs_m, device)[None, :, None]
    df = _t(freqs, device)[None, None, :]
    zero = _t([0.0], device).reshape(1, 1, 1)
    a, b = cayley_klein(be, gxe, gze, dt, x, z, df)
    mxy = 2 * a.conj() * b
    del a, b
    _, b_ref = cayley_klein(br, gxr, gzr, dt, zero, z, df)
    rf = exc_block.rf
    after = exc_block.block_duration - (rf.delay + rf.shape_dur / 2)
    corr = torch.exp(-2j * torch.pi * df * after)
    w = torch.sum(mxy.conj() * b_ref.abs() ** 2 * corr, dim=1)
    out = w.cpu().numpy()
    del mxy, w, b_ref
    if str(device).startswith("cuda"):
        torch.cuda.empty_cache()
    return out


def inplane_moment_after_centre(exc_block) -> float:
    """gx area [1/m] from the exc RF midpoint to the block end (should be ~0, see model.md)."""
    ev = exc_block.gx
    if ev is None:
        return 0.0
    rf = exc_block.rf
    knots, values = grad_points(ev)
    t0 = rf.delay + rf.shape_dur / 2
    tt = np.unique(np.r_[t0, knots[knots > t0], exc_block.block_duration])
    return float(np.trapezoid(np.interp(tt, knots, values, left=0, right=0), tt))


def steady_mz(m: np.ndarray, period: float, ti: float, t1: np.ndarray) -> np.ndarray:
    """Steady-state Mz at the excitation for a prep pulse (Mz -> m Mz) every `period`, TI before exc."""
    e = np.exp(-period / t1)
    before = (1 - e) / (1 - m * e)
    return 1 - (1 - m * before) * np.exp(-ti / t1)
