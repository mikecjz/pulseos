"""MRzero import of a carrier and the per-voxel 'coil' simulation (MRzeroCore 1.2 API)."""
from __future__ import annotations

import numpy as np
import torch


def load_carrier(path, n_reps_expected, imaging_idx, k_design, n_samples_total, tol=2e-3):
    import MRzeroCore as mr0
    seq = mr0.Sequence.import_file(str(path))
    if len(seq) != n_reps_expected:
        raise RuntimeError(f"{path.name}: MRzero found {len(seq)} repetitions, expected {n_reps_expected} "
                           f"(one per exc and per ref)")
    for i, rep in enumerate(seq):
        exc = i % 2 == 0
        rep.pulse.angle = torch.tensor(np.pi / 2 if exc else np.pi)
        rep.pulse.phase = torch.tensor(0.)
        rep.pulse.usage = mr0.PulseUsage.EXCIT if exc else mr0.PulseUsage.REFOC
        rep.pulse.off_res = False
        rep.pulse.freq_offset = 0.
    k = seq.get_kspace().numpy()
    if k.shape[0] != n_samples_total:
        raise RuntimeError(f"{path.name}: {k.shape[0]} ADC samples in MRzero, expected {n_samples_total}")
    kd = np.asarray(k_design)
    err = float(np.linalg.norm(k[imaging_idx, :2] - kd, axis=1).max() / np.linalg.norm(kd, axis=1).max())
    if not err < tol:
        raise RuntimeError(f"{path.name}: MRzero k-space differs from the gradient integral by {err:.2e} (> {tol})")
    return seq, err


def sim_data(phantom, vox, offsets_hz, coils):
    import MRzeroCore as mr0
    from MRzeroCore.phantom.voxel_grid_phantom import sigmoid
    f32 = lambda v: torch.as_tensor(np.asarray(v), dtype=torch.float32)
    n = len(vox["PD"])
    dx = float(phantom.x_mm[1] - phantom.x_mm[0])
    vz = float(phantom.voxel_z_mm)
    pos = np.c_[vox["x_mm"], vox["y_mm"], np.zeros(n)] * 1e-3
    size = torch.tensor([len(phantom.x_mm) * dx * 1e-3, len(phantom.y_mm) * dx * 1e-3, vz * 1e-3])
    nyq = torch.tensor([0.5 / (dx * 1e-3), 0.5 / (dx * 1e-3), 0.5 / (vz * 1e-3)])
    return mr0.SimData(f32(vox["PD"]), f32(vox["T1"]), f32(vox["T2"]), f32(vox["T2dash"]), f32(vox["D"]),
                       f32(offsets_hz), torch.ones(1, n), torch.as_tensor(coils, dtype=torch.complex64), size,
                       torch.diag(torch.tensor([dx, dx, vz, 1.])), f32(pos), nyq, sigmoid)


def run(seq, data, max_states=200, min_state_mag=1e-4, min_signal=1e-4, device="cuda"):
    import MRzeroCore as mr0
    graph = mr0.compute_graph(seq, data, max_states, min_state_mag)
    if str(device).startswith("cuda"):
        seq, data = seq.cuda(), data.cuda()
    sig = mr0.execute_graph(graph, seq, data, min_emitted_signal=min_signal, min_latent_signal=min_signal,
                            print_progress=False)
    sig = sig.cpu().numpy()
    if not np.isfinite(sig).all():
        raise RuntimeError("non-finite MRzero signal")
    return sig
