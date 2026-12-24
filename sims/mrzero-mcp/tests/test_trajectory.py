"""Real PDG acquisitions. The reconstructed volume must resolve points along the same line of sight."""
from pathlib import Path

import numpy as np
import pypulseq as pp
import pytest

from mrzero_mcp.phantoms import PhantomMaps, tubes
from mrzero_mcp.simulate import Settings, SimulationError, simulate
from test_slice import head

DATA = Path(__file__).parent / "data"


def run(seq, phantom, **settings):
    return simulate(seq, phantom, Settings.parse(settings), "cpu", lambda *_: None)


def tagged(name, tags):
    return (DATA / f"{name}.seq").read_text().replace("[DEFINITIONS]", "[DEFINITIONS]\nPulseOSTags " + tags)


def test_radial_preserves_acquired_signal_and_reconstructs_on_a_separate_grid():
    result = run(tagged("radial", "non-Cartesian\nFOV 0.2 0.2 0.005\nMatrix 24 20"), tubes())
    assert not result.grid["cartesian"]
    assert result.arrays["signal"].shape == (16, 16)
    assert result.arrays["image"].shape == result.arrays["kspace"].shape == (20, 24)
    assert np.isfinite(result.arrays["image"]).all() and result.stats["imageMax"] > 0
    assert any("NUFFT" in w for w in result.warnings)


def test_tag_only_radial_can_estimate_fov_and_simulate_a_stack():
    result = run(tagged("radial", "noncartesian"), head(), slices=2, spacing=10)
    assert result.grid["fov"] == pytest.approx([.2, .2])
    assert result.arrays["image"].shape == (2, 16, 16)
    assert result.slice["slices"] == 2 and "nz" not in result.grid


@pytest.mark.parametrize("noncart", [False, True])
def test_points_in_one_encoded_volume(tmp_path, noncart):
    seq = pp.Sequence()
    seq.set_definition("PulseOSTags", "3D non-cartesian" if noncart else "3D")
    seq.set_definition("FOV", [.16, .16, .08])
    seq.set_definition("Matrix", [16, 16, 8])
    rf = pp.make_block_pulse(flip_angle=np.pi / 2, duration=.001, use="excitation")
    read = pp.make_trapezoid("x", flat_area=16 / .16, flat_time=.0016)
    adc = pp.make_adc(16, duration=read.flat_time, delay=read.rise_time)
    pre = pp.make_trapezoid("x", area=-read.area / 2, duration=.002)
    for z in reversed(range(8)):
        for y in range(16):
            seq.add_block(rf)
            gz = pp.make_trapezoid("z", area=(z - 4) / .08, duration=.002)
            if noncart:
                angle = np.pi * y / 16
                seq.add_block(*pp.rotate(pre, angle=angle, axis="z"), gz)
                seq.add_block(*pp.rotate(read, angle=angle, axis="z"), adc)
            else:
                seq.add_block(pre, pp.make_trapezoid("y", area=(y - 8) / .16, duration=.002), gz)
                seq.add_block(read, adc)
            seq.add_block(pp.make_delay(8))
    path = tmp_path / "volume.seq"
    seq.write(str(path))
    points = [(5, 7, 1), (5, 7, 6), (11, 10, 4)]
    pd = np.zeros((16, 16, 8), np.float32)
    for location in points:
        pd[location] = 1
    one = np.ones_like(pd)
    phantom = PhantomMaps("points", "Points", "", (.16, .16, .08), pd, one, one * .1, one * .1,
                          0 * pd, 0 * pd, one[None], {"point": pd})
    result = run(path.read_text(), phantom, slices=3)
    assert result.slice is None and "slices" not in result.grid
    assert result.grid["nz"] == 8 and result.grid["fovZ"] == pytest.approx(.08, rel=1e-4)
    assert result.grid["cartesian"] is not noncart
    assert result.arrays["signal"].shape == (128, 16)
    image = np.abs(result.arrays["image"])
    assert image.shape == result.arrays["kspace"].shape == (8, 16, 16)
    assert set(zip(*np.where(image > image.max() * .7))) == {(z, 15 - y, x) for x, y, z in points}
    assert result.stats["tissueMeans"]["point"] > .7 * image.max()


def test_bad_geometry_is_actionable():
    with pytest.raises(SimulationError, match="volume phantom"):
        run(tagged("gre3d", "3D"), tubes())
    with pytest.raises(SimulationError, match="encoding along kz"):
        run(tagged("gre2d", "3D"), head())
    with pytest.raises(SimulationError, match="add the 3D tag"):
        run(tagged("gre3d", "non-cartesian"), head())
    with pytest.raises(SimulationError, match="Matrix"):
        run(tagged("radial", "non-cartesian\nMatrix 16.5 16"), tubes())


@pytest.mark.parametrize("recipe,shape", [("radial_gre", (64, 64)), ("ute", (64, 64)), ("mprage", (64, 60, 48))])
def test_bundled_geometry_through_the_recipe_runner(tmp_path, recipe, shape):
    import json
    import subprocess
    import sys

    path = tmp_path / "tagged.seq"
    request = {"recipe": {"bundled": "pypulseq_" + recipe}, "seqPath": str(path)}
    build = subprocess.run([sys.executable, "-m", "pulseos_seq.run"], cwd=Path(__file__).resolve().parents[3] / "python",
                           input=json.dumps(request), text=True, capture_output=True, check=True)
    assert json.loads(build.stdout)["ok"], build.stdout[:1000]
    result = run(path.read_text(), head(), resolution=12, maxStates=32)
    assert result.arrays["image"].shape == shape
    assert result.stats["imageMax"] > 0 and np.isfinite(result.arrays["image"]).all()
