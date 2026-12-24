"""Run real Pulseq exports through MRzero on a controlled T1 × T2 grid."""

import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from mrzero_mcp.params import apply_params, resolve_params
from mrzero_mcp.phantoms import contrast_grid
from mrzero_mcp.simulate import Settings, simulate
from test_params import library_params

PYTHON = Path(__file__).resolve().parents[3] / "python"
TEMPLATES = json.loads((PYTHON / "pulseos_seq/recipes/templates.json").read_text())


def test_grid_matches_library_and_has_uniform_density():
    grid = contrast_grid()
    applied = apply_params(grid, resolve_params(library_params(grid.id), grid).tissues)
    assert set(np.unique(grid.PD)) == {0, 1}
    for name in ("PD", "T1", "T2", "T2dash", "B0", "B1"):
        np.testing.assert_allclose(getattr(grid, name), getattr(applied, name))


@pytest.mark.parametrize("name", ["gre2d", "se2d", "se2d_t2", "se2d_mixed", "se2d_ir"])
def test_contrast_from_sequence_timing(name, tmp_path):
    template = next(t for t in TEMPLATES if t["name"] == name)
    path = tmp_path / "contrast.seq"
    request = {"recipe": {"bundled": template.get("recipe", name)}, "params": template.get("params", {}),
               "seqPath": str(path)}
    build = subprocess.run([sys.executable, "-m", "pulseos_seq.run"], cwd=PYTHON, input=json.dumps(request),
                           text=True, capture_output=True, check=True)
    assert json.loads(build.stdout)["ok"], build.stdout
    grid = contrast_grid()
    result = simulate(path.read_text(), grid, Settings(), "cpu", lambda *_: None, library_params(grid.id))
    assert result.grid["cartesian"] and not result.warnings
    for array in result.arrays.values():
        assert array.shape == (64, 64) and np.isfinite(array).all()
    means = result.stats["tissueMeans"]
    for row in ("top", "bottom"):
        left, right = means[f"{row}-left"], means[f"{row}-right"]
        if name == "se2d_ir":  # TI 350 ms nearly nulls the 500 ms component.
            assert left < 0.1 * right
        elif name == "se2d_t2":
            assert left == pytest.approx(right, rel=0.15)
        else:
            assert left > (1.1 if name == "gre2d" else 1.5) * right
    for col in ("left", "right"):
        top, bottom = means[f"top-{col}"], means[f"bottom-{col}"]
        if name in ("se2d_t2", "se2d_mixed"):
            assert bottom > 1.8 * top
        elif name == "se2d":
            assert bottom == pytest.approx(top, rel=0.25)
