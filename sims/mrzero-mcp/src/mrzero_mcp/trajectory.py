"""Pulseq acquisition tags, Cartesian volume indexing and non-Cartesian reconstruction."""
from __future__ import annotations

import re

import numpy as np
import torch


class SimulationError(Exception):
    """The inputs cannot be simulated; the message is shown to the user."""


def definitions(text: str) -> tuple[set[str], dict[str, str]]:
    """Only read explicit tags in [DEFINITIONS]. Names and comments can contain arbitrary words."""
    fields = {}
    active = False
    for line in text.splitlines():
        line = line.partition("#")[0].strip()
        if line.startswith("["):
            if active:
                break
            active = line.upper() == "[DEFINITIONS]"
        elif active and len(pair := line.split(None, 1)) == 2:
            fields[pair[0].lower()] = pair[1]
    values = " ".join(fields.get(k, "") for k in ("pulseostags", "tags", "trajectory", "dimension"))
    tags = set(re.split(r"[\s,;]+", values.lower().replace("-", "").replace("_", "")))
    if {"2d", "3d"} <= tags or {"cartesian", "noncartesian"} <= tags:
        raise SimulationError("conflicting geometry tags in [DEFINITIONS]")
    return tags, fields


def volume_grid(k: np.ndarray) -> dict:
    """Index a single encoded volume independent of readout direction or acquisition order."""
    grid = {"cartesian": True, "fov": []}
    for axis, v in zip("xyz", k[:, :3].T):
        # Cluster tiny Pulseq rounding errors before estimating the sampling interval.
        ordered = np.sort(v)
        levels = ordered[np.r_[True, np.diff(ordered) > max(1e-4, np.ptp(v) * 0.0005)]]
        if len(levels) < 2:
            raise SimulationError(f"3D tag requires encoding along k{axis}")
        step = float(np.median(np.diff(levels)))
        locations = (v - levels[0]) / step
        indices = np.rint(locations).astype(int)
        if len(levels) > 512 or np.max(np.abs(locations - indices)) > 0.05 or indices.max() >= len(levels):
            raise SimulationError("irregular 3D sampling, check the non-cartesian tag or the encoding steps")
        grid["n" + axis] = len(levels)
        grid["i" + axis] = indices
        grid["fov"].append(1 / step)
    dims = (grid["nx"], grid["ny"], grid["nz"])
    if np.prod(dims) != len(k) or len(np.unique(np.ravel_multi_index((grid["ix"], grid["iy"], grid["iz"]), dims))) != len(k):
        raise SimulationError("3D Cartesian reconstruction needs one complete volume without repeated samples")
    return grid


def _vector(fields: dict[str, str], key: str, rank: int) -> np.ndarray | None:
    if key not in fields:
        return None
    try:
        values = np.asarray(fields[key].split()[:rank], dtype=float)
        if len(values) == rank and np.isfinite(values).all() and np.all(values > 0):
            return values
    except ValueError:
        pass
    raise SimulationError(f"non-Cartesian {key} requires {rank} positive values")


def noncart_grid(k: np.ndarray, tags: set[str], fields: dict[str, str], warnings: list[str]) -> dict:
    rank = 3 if "3d" in tags else 2
    varies_z = np.ptp(k[:, 2]) > max(0.001, 0.001 * np.ptp(k[:, :2]))
    if rank == 3 and not varies_z:
        raise SimulationError("3D tag requires encoding along kz")
    if rank == 2 and varies_z:
        if "2d" not in tags:
            raise SimulationError("non-Cartesian readouts vary in kz, add the 3D tag for volume encoding")
        warnings.append("explicit 2D tag projects the trajectory onto kx and ky, ignoring through-plane encoding")
    xyz = k[:, :rank]
    fov = _vector(fields, "fov", rank)
    if fov is None:
        step = float(np.median(np.linalg.norm(np.diff(xyz, axis=0), axis=1)))
        if not step > 0:
            raise SimulationError("supply a Pulseq FOV in metres for this non-Cartesian trajectory")
        fov = np.full(rank, 1 / step)
        warnings.append("assuming isotropic radial sampling from median ADC spacing, set FOV in metres to override")
    matrix = _vector(fields, "matrix" if "matrix" in fields else "matrixsize", rank)
    if matrix is None:
        matrix = np.rint(np.ptp(xyz, axis=0) * fov + 1)
        warnings.append("estimated reconstruction dimensions from k-space extent, set Matrix to override")
    if np.any(matrix != np.rint(matrix)) or np.any(matrix < 2) or np.any(matrix > 512) or np.prod(matrix) > 256 ** 3:
        raise SimulationError(f"set Matrix to {rank} integers from 2 to 512 (at most 256³ voxels)")
    return {"cartesian": False, "projectZ": rank == 2 and varies_z, "fov": fov.tolist(),
            **{"n" + axis: int(n) for axis, n in zip("xyz", matrix)}}


class Nufft:
    """Reuse the adjoint and Pipe density weights for every slice of this acquisition."""

    def __init__(self, grid: dict, k: np.ndarray):
        import torchkbnufft as tkbn

        dims = tuple(grid["n" + axis] for axis in "xyz"[:len(grid["fov"])])
        self.omega = torch.tensor((2 * np.pi * np.asarray(grid["fov"]) / dims * k[:, :len(dims)]).T, dtype=torch.float32)
        # Small through-plane matrices can be narrower than the standard kernel.
        kernel = tuple(min(6, 2 * size) for size in dims)
        self.adjoint = tkbn.KbNufftAdjoint(im_size=dims, numpoints=kernel)
        weights = tkbn.calc_density_compensation_function(ktraj=self.omega, im_size=dims, numpoints=kernel)
        if not torch.isfinite(weights).all() or not weights.abs().sum() > 0:
            raise SimulationError("could not compute density weights for this non-Cartesian trajectory")
        self.weights = weights * (np.prod(dims) / weights.sum())

    def reconstruct(self, signal: torch.Tensor) -> tuple[np.ndarray, np.ndarray]:
        image = self.adjoint(signal[None, None, :] * self.weights, self.omega)[0, 0].numpy().T
        display = np.fft.fftshift(np.fft.fftn(np.fft.ifftshift(image), norm="forward"))
        return display[..., ::-1, :].copy(), image[..., ::-1, :].copy()
