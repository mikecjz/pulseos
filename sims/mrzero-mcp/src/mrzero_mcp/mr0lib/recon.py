"""NUFFT gridding (Pipe DCF, torchkbnufft), trace, ADC fit and analytic truth.

Identical to the Recon of run 2026-11-01_171415 (used by the 11-07/11-09 runs): images are
scaled to PD per mm^2 using a 60 mm disk calibration, so trace values are comparable
between sequences and with the truth.
"""
from __future__ import annotations

import math

import numpy as np
import torch


def overlap_matrix(centres_mm, delta_mm, voxel_mm, voxel_size_mm=1.0):
    """Overlap length of each recon pixel with each phantom voxel."""
    lo = np.maximum(centres_mm[:, None] - delta_mm / 2, voxel_mm[None, :] - voxel_size_mm / 2)
    hi = np.minimum(centres_mm[:, None] + delta_mm / 2, voxel_mm[None, :] + voxel_size_mm / 2)
    return np.clip(hi - lo, 0.0, None)


class Recon:
    def __init__(self, matrix: int, fov_mm: float, k_xy: np.ndarray, device):
        import torchkbnufft as tkbn

        self.n = int(matrix)
        self.fov_mm = float(fov_mm)
        self.delta_mm = self.fov_mm / self.n
        self.device = device
        self.centres = (np.arange(self.n) - self.n // 2) * self.delta_mm
        self.omega = torch.tensor((2 * np.pi * self.delta_mm * 1e-3 * k_xy).T, dtype=torch.float32, device=device)
        self.nufft = tkbn.KbNufft(im_size=(self.n, self.n)).to(device)
        self.adj = tkbn.KbNufftAdjoint(im_size=(self.n, self.n)).to(device)
        self.dcf = tkbn.calc_density_compensation_function(ktraj=self.omega, im_size=(self.n, self.n))
        XX, YY = np.meshgrid(self.centres, self.centres, indexing="ij")
        disk = torch.tensor((np.hypot(XX, YY) <= 60.0).astype(np.complex64), device=device)[None, None]
        cal = self.adj(self.nufft(disk, self.omega) * self.dcf, self.omega)[0, 0].cpu().numpy()
        self.scale = float(cal[np.hypot(XX, YY) <= 30.0].real.mean())

    def image(self, data: np.ndarray) -> np.ndarray:
        """data (batch, coils, K) -> images (batch, coils, N, N) in PD units per mm^2."""
        y = torch.tensor(data, dtype=torch.complex64, device=self.device)
        img = self.adj(y * self.dcf, self.omega).cpu().numpy()
        return img / self.scale / self.delta_mm ** 2

    def truth(self, phantom, amplitude_grid: np.ndarray) -> np.ndarray:
        dx = float(phantom.x_mm[1] - phantom.x_mm[0])
        ox = overlap_matrix(self.centres, self.delta_mm, phantom.x_mm, dx)
        oy = overlap_matrix(self.centres, self.delta_mm, phantom.y_mm, dx)
        return ox @ amplitude_grid @ oy.T / self.delta_mm ** 2


def amplitude_grid(phantom, vox, weight, b, te_s, tr_s):
    """Expected SE echo amplitude per phantom voxel (relaxation, diffusion, TR saturation, weight)."""
    sat = 1 - 2 * np.exp(-(tr_s - te_s / 2) / vox["T1"]) + np.exp(-tr_s / vox["T1"])
    amp = weight * vox["PD"] * np.exp(-te_s / vox["T2"]) * np.exp(-b * vox["D"] * 1e-3) * sat
    nx, ny = len(phantom.x_mm), len(phantom.y_mm)
    grid = np.zeros(nx * ny, complex)
    np.add.at(grid, vox["grid_index"], amp)
    return grid.reshape(nx, ny)


def geo_trace(images_per_dir: np.ndarray) -> np.ndarray:
    """Geometric mean of |image| over the direction axis (axis 0)."""
    mag = np.abs(images_per_dir)
    return np.exp(np.mean(np.log(np.maximum(mag, 1e-12)), axis=0))


def adc_fit(trace_b: np.ndarray, b_values) -> np.ndarray:
    """Log-linear least-squares ADC [1e-3 mm^2/s] over the b axis (axis 0)."""
    bv = np.asarray(b_values, float)
    y = np.log(np.maximum(trace_b, 1e-12))
    bc = bv - bv.mean()
    slope = np.tensordot(bc, y - y.mean(axis=0), axes=(0, 0)) / np.sum(bc ** 2)
    return -slope * 1e3


def noise_sigma_unit(recon: Recon) -> float:
    """Image SD for unit-variance complex white k-space noise (for optional SNR scaling)."""
    gen = torch.Generator().manual_seed(0)
    k = recon.omega.shape[1]
    noise = torch.complex(torch.randn(1, 1, k, generator=gen), torch.randn(1, 1, k, generator=gen)) / math.sqrt(2)
    img = recon.image(noise.numpy())[0, 0]
    XX, YY = np.meshgrid(recon.centres, recon.centres, indexing="ij")
    return float(img[np.hypot(XX, YY) <= 0.36 * recon.fov_mm].real.std())
