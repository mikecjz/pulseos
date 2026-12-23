"""The DWI path (mrzero_mcp.dwi): settings, input errors, the SE-EPI ADC check, and the MCP server.

The ADC check is the acceptance rule of the mrzero-seq-sim skill applied to a normal SE-EPI DWI: at B0 zero,
the in-FOV ADC matches the truth within 0.5%. It runs on a water-only disk phantom (no fat, so no EPI fat
shift that the truth would not contain) through the voxel-map adapter. ``MRZERO_TEST_DEVICE`` picks the device.
"""
from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

import anyio
import numpy as np
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from mrzero_mcp.dwi import DwiError, DwiSettings, MapPhantom, simulate_dwi
from mrzero_mcp.phantoms import PhantomMaps

DATA = Path(__file__).parent / "data"
EPI = DATA / "se_epi_dwi.seq"
DEVICE = os.environ.get("MRZERO_TEST_DEVICE", "cpu")
DISKS = (("slow", -0.05, 0.0, 0.03, 0.8), ("mid", 0.05, 0.0, 0.03, 1.5), ("fast", 0.0, 0.06, 0.025, 2.5))


def disks(n: int = 240, dx: float = 1e-3) -> PhantomMaps:
    """Three water disks with D = 0.8, 1.5 and 2.5e-3 mm2/s, 1 mm voxels, no fat, no B0."""
    ax = (np.arange(n) - n / 2 + 0.5) * dx
    X, Y = np.meshgrid(ax, ax, indexing="ij")
    shape = (n, n, 1)
    PD, T1, T2, D = (np.zeros(shape, np.float32) for _ in range(4))
    tissues = {}
    for name, cx, cy, r, d in DISKS:
        m = ((X - cx) ** 2 + (Y - cy) ** 2 <= r * r)[..., None]
        PD[m], T1[m], T2[m], D[m] = 1.0, 1.2, 0.09, d
        tissues[name] = m.astype(np.float32)
    T1[PD == 0], T2[PD == 0] = 1, 0.1
    return PhantomMaps("disks", "Disks", "test", (n * dx, n * dx, 0.004), PD, T1, T2, np.full(shape, 0.05, np.float32), D,
                       np.zeros(shape, np.float32), np.ones((1, *shape), np.float32), tissues)


def test_settings_defaults_and_errors():
    s = DwiSettings.parse(None)
    assert s.convention == "siemens_xa" and s.dummy_shots == 1 and s.b0 and s.normalise
    assert DwiSettings.parse({"bValues": [800, 0, 800]}).b_values == [0.0, 800.0]
    for bad, text in (({"nope": 1}, "unknown settings"), ({"convention": "ge"}, "convention"),
                      ({"orientation": "coronal"}, "axial"), ({"slices": 3}, "one slice"),
                      ({"bValues": []}, "bValues"), ({"dummyShots": 99}, "dummyShots")):
        with pytest.raises(DwiError, match=text):
            DwiSettings.parse(bad)


def test_map_phantom_adapter():
    ph = MapPhantom(disks(), b0=True)
    vox = ph.voxels()
    assert len(vox["PD"]) == int((disks().PD > 0).sum())
    assert set(ph.rois) == {"slow", "mid", "fast"}
    assert abs(ph.x_mm[1] - ph.x_mm[0] - 1.0) < 1e-9 and abs(ph.x_mm.mean()) < 1e-9
    labels = ph.labels_on(np.array([-50.0, 50.0, 0.0]), np.array([0.0, 60.0]))
    assert labels[0, 0] == ph.label["slow"] and labels[1, 0] == ph.label["mid"] and labels[2, 1] == ph.label["fast"]
    src = ph.sources(vox, 100.0)
    assert src["in_fov"].any() and src["outer_body"].any() and not (src["in_fov"] & src["outer_body"]).any()


def test_rejects_gradient_echo():
    with pytest.raises(DwiError, match="spin-echo"):
        simulate_dwi((DATA / "gre2d.seq").read_text(), "disks", disks(), DwiSettings(), "cpu", lambda *a: None)


def test_rejects_unknown_b_value():
    with pytest.raises(DwiError, match="not in the sequence"):
        simulate_dwi(EPI.read_text(), "disks", disks(), DwiSettings.parse({"bValues": [0, 1000], "b0": False}), DEVICE, lambda *a: None)


def test_se_epi_in_fov_adc_matches_truth():
    seen = []
    r = simulate_dwi(EPI.read_text(), "disks", disks(), DwiSettings.parse({"b0": False, "convention": "builder"}), DEVICE,
                     lambda done, total, message: seen.append((done, total)))
    st = r.stats
    assert st["bValues"] == [0.0, 800.0] and len(st["groups"]) == 4
    assert abs(st["measured"]["teS"] - 0.07694) < 1e-4 and abs(st["measured"]["trS"] - 0.75) < 1e-6
    assert st["sequenceSlice"]["positionMm"] == 0.0 and st["sequenceSlice"]["index"] == 1
    assert st["kRelativeErrorMax"] < 2e-3
    rows = [m for m in st["metrics"] if m["b"] > 0]
    assert {m["roi"] for m in rows} == {"slow", "mid", "fast"}
    for m in rows:
        assert abs(m["adcInFov"] / m["adcTruth"] - 1) < 0.005, m
        assert abs(m["adcTruth"] - dict((d[0], d[4]) for d in DISKS)[m["roi"]]) < 0.01, m
    a = r.arrays
    assert a["dwi"].shape == (4, 48, 48) and a["sources"].shape == (4, 2, 48, 48) and a["adc"].shape == (3, 48, 48)
    assert a["trace"].dtype == np.float32 and a["dwi"].dtype == np.complex64
    # Row 0 is +y: the "fast" disk (y = +60 mm) is in the upper half of the b0 trace.
    rows_with_fast = np.argwhere(a["rois"] == 1 + st["rois"].index("fast"))[:, 0]
    assert rows_with_fast.mean() < 24
    assert seen and seen[-1][0] == seen[-1][1]


def test_slice_choice_and_warning():
    r = simulate_dwi(EPI.read_text(), "disks", disks(), DwiSettings.parse({"b0": False, "slice": 3.0, "bValues": [0, 800]}), DEVICE, lambda *a: None)
    assert r.stats["sequenceSlice"]["positionMm"] == 4.0
    r = simulate_dwi(EPI.read_text(), "disks", disks(), DwiSettings.parse({"b0": False, "sliceIndex": 0}), DEVICE, lambda *a: None)
    assert r.stats["sequenceSlice"]["positionMm"] == -4.0
    with pytest.raises(DwiError, match="sliceIndex"):
        simulate_dwi(EPI.read_text(), "disks", disks(), DwiSettings.parse({"sliceIndex": 7}), DEVICE, lambda *a: None)


# ------------------------------------------------------------------ MCP server
def _params(out: Path) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "mrzero_mcp.server", "serve", "--engine", "mrzero-dwi", "--out", str(out), "--device", DEVICE],
        env={**os.environ, "MRZERO_PHANTOMS": os.environ.get("MRZERO_PHANTOMS", str(out / "phantoms"))},
    )


def test_dwi_lists_registered_voxel_phantoms(tmp_path: Path, monkeypatch):
    from mrzero_mcp.dwi_server import build_dwi_server
    from mrzero_mcp.phantoms import PhantomLibrary

    monkeypatch.setattr(PhantomLibrary, "all", lambda self: [disks()])
    server = build_dwi_server(tmp_path, tmp_path, "cpu")

    async def body():
        _, result = await server.call_tool("list_phantoms", {})
        assert disks().info() in result["phantoms"]

    anyio.run(body)


def test_dwi_server_tools(tmp_path: Path):
    async def body():
        async with stdio_client(_params(tmp_path)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = {t.name for t in (await session.list_tools()).tools}
                assert tools == {"engine_info", "list_phantoms", "simulate"}
                info = (await session.call_tool("engine_info", {})).structuredContent
                assert info["engine"] == "mrzero-dwi" and info["protocol"] == "pulseos.sim/1"
                phantoms = (await session.call_tool("list_phantoms", {})).structuredContent["phantoms"]
                ids = [p["id"] for p in phantoms]
                assert "pelvis_hands" in ids and "pelvis_no_hands" in ids
                key = hashlib.sha256(b"gre").hexdigest()
                bad = await session.call_tool("simulate", {"seqText": (DATA / "gre2d.seq").read_text(), "seqHash": "sha256:x",
                                                           "phantom": "pelvis_no_hands", "resultKey": key})
                assert bad.isError and "spin-echo" in bad.content[0].text
                unknown = await session.call_tool("simulate", {"seqText": "x", "seqHash": "sha256:x", "phantom": "nope", "resultKey": key})
                assert unknown.isError and "unknown phantom" in unknown.content[0].text

    anyio.run(body)


@pytest.mark.skipif(not DEVICE.startswith("cuda") and os.environ.get("MRZERO_DWI_FULL") != "1",
                    reason="full pelvis run; set MRZERO_TEST_DEVICE=cuda or MRZERO_DWI_FULL=1")
def test_dwi_server_simulate_pelvis(tmp_path: Path):
    key = hashlib.sha256(b"epi").hexdigest()

    async def body():
        async with stdio_client(_params(tmp_path)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                seen = []

                async def on_progress(progress, total, message):
                    seen.append(message)

                result = await session.call_tool("simulate", {"seqText": EPI.read_text(), "seqHash": "sha256:x", "phantom": "pelvis_hands",
                                                              "resultKey": key, "settings": {"b0": False}}, progress_callback=on_progress)
                assert not result.isError, result.content
                return result.structuredContent, seen

    reply, seen = anyio.run(body)
    assert reply["kind"] == "dwi" and reply["dwi"]["sources"] == ["in_fov", "outer_body", "hands"]
    assert set(reply["parts"]) >= {"dwi", "sources", "trace", "infov", "truth", "adc", "rois"}
    assert reply["parts"]["trace"]["dtype"] == "float32" and reply["parts"]["trace"]["file"] == "trace.f32"
    stored = np.fromfile(tmp_path / key / "trace.f32", dtype="<f4")
    assert stored.size == np.prod(reply["parts"]["trace"]["shape"])
    assert any("repetition" in (m or "") for m in seen)
