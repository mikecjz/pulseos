"""Timing and acquisition geometry of the shared spin-echo recipe."""

import numpy as np
import pypulseq as pp
import pytest

from pulseos_seq.recipe import RecipeError, build_sequence, bundled_recipe, load_recipe
from pulseos_seq.scanner import load_profile

RECIPE = load_recipe(*bundled_recipe("se2d"))


@pytest.mark.parametrize("ti", [0, 0.35])
def test_exported_echo_centres_and_cartesian_grid(tmp_path, ti):
    path = tmp_path / "se.seq"
    n, fov, te, tr = 32, 0.2, 0.06, 1.0
    model = build_sequence(RECIPE, load_profile(), {"N": n, "FOV": fov, "TE": te, "TR": tr, "TI": ti}, path)
    assert model["timing"]["ok"]
    markers = {m["name"]: m["t"] - m["start"] for m in model["markers"]}
    assert markers == pytest.approx({"TE": te, "TR": tr, **({"TI": ti} if ti else {})})
    seq = pp.Sequence()
    seq.read(str(path))
    k, _, excitation, refocusing, adc = seq.calculate_kspace()
    np.testing.assert_allclose(np.diff(excitation), tr, atol=1e-8)
    np.testing.assert_allclose(np.array(refocusing) - excitation, te / 2, atol=1e-8)
    np.testing.assert_allclose(adc.reshape(n, n).mean(axis=1) - excitation, te, atol=1e-8)
    axis = np.arange(n) - n / 2
    np.testing.assert_allclose(k[0] * fov, np.tile(axis + 0.5, n), atol=1e-3)
    np.testing.assert_allclose(k[1] * fov, np.repeat(axis, n), atol=1e-3)
    np.testing.assert_allclose(k[2], 0, atol=0.01)
    if ti:
        inv = seq.get_block(1).rf
        assert inv.use == "inversion"
        assert excitation[0] - (inv.delay + pp.calc_rf_center(inv)[0]) == pytest.approx(ti)


@pytest.mark.parametrize("params,reason", [
    ({"N": 31}, "even"), ({"TE": 0.001}, "TE/2"), ({"TI": 0.0005}, "TI"),
    ({"TI": 0.49}, "TR"), ({"TE": 0.01201}, "raster"),
])
def test_invalid_settings(params, reason):
    with pytest.raises(RecipeError, match=reason):
        build_sequence(RECIPE, load_profile(), params)
