"""Opt-in GPU regression: the DWI path reproduces run 2026-11-09_194042 (v5 vs v7, 2 mm and 1.1 mm, B0 zero/real).

The masters and the archived metrics are not in the repository. Point ``MR0_REGRESSION_DIR`` at a directory with
``2mm_v5.seq``, ``2mm_v7.seq``, ``1p1mm_v5.seq``, ``1p1mm_v7.seq`` and ``metrics.csv`` (the run's ``inputs/`` and
``results/metrics.csv``),
and run on a GPU::

    MR0_REGRESSION_DIR=<dir> MRZERO_TEST_DEVICE=cuda uv run --project sims/mrzero-mcp pytest sims/mrzero-mcp/tests/test_dwi_regression.py

Settings are those of the skill's ``config_regression_1109.json``: builder convention, slice -2.4 mm, no dummy
shots, pelvis with hands. TR, TE and the SPAIR period/TI are measured (the skill's validation found the values that
run set by hand). Tolerances are the skill's (``mr0_selftest.py --regression``): 0.02 percentage points for NRMSE
and alias, 2e-3 relative for traces, 2e-3 (1e-3 mm2/s) for ADC. The 11-09 run normalised every weight to
2mm_v5's; this path normalises each sequence to its own, so traces are compared for the v5 masters only (the
others are scale-free).
"""
from __future__ import annotations

import csv
import os
from pathlib import Path

import pytest

from mrzero_mcp.dwi import DwiSettings, simulate_dwi

DIR = os.environ.get("MR0_REGRESSION_DIR")
DEVICE = os.environ.get("MRZERO_TEST_DEVICE", "cpu")
MASTERS = {("2 mm", "v5"): "2mm_v5", ("2 mm", "v7"): "2mm_v7", ("1.1 mm", "v5"): "1p1mm_v5", ("1.1 mm", "v7"): "1p1mm_v7"}
PAIRS = (("nrmse_vs_infov_pct", "nrmseInFovPct", "abs", 0.02, True),
         ("pz_alias_rms_pct", "aliasPct", "abs", 0.02, True),
         ("pz_trace_infov", "traceInFov", "rel", 2e-3, False),
         ("pz_trace_total", "traceTotal", "rel", 2e-3, False),
         ("pz_adc_total", "adcTotal", "abs", 2e-3, True),
         ("pz_adc_truth", "adcTruth", "abs", 2e-3, True))

pytestmark = pytest.mark.skipif(DIR is None or not DEVICE.startswith("cuda"),
                                reason="opt-in GPU regression: set MR0_REGRESSION_DIR and MRZERO_TEST_DEVICE=cuda")


def test_reproduces_run_1109():
    root = Path(DIR)
    with (root / "metrics.csv").open() as fh:
        archived = list(csv.DictReader(fh))
    worst: dict[str, float] = {}
    matched = 0
    for (res, version), name in MASTERS.items():
        text = (root / f"{name}.seq").read_text()
        for b0 in ("zero", "real"):
            r = simulate_dwi(text, "pelvis_hands", None, DwiSettings.parse({"convention": "builder", "slice": -2.4, "dummyShots": 0,
                                                                            "b0": b0 == "real"}), DEVICE, lambda *a: None)
            m = r.stats["measured"]
            assert abs(m["trS"] - 3.5) < 1e-6 and abs(m["prepPeriodS"] - 0.35) < 1e-6 and abs(m["prepTiS"] - 0.13184) < 1e-5
            assert r.stats["kRelativeErrorMax"] < 2e-3
            for old in (o for o in archived if o["resolution"] == res and o["sequence"] == version and o["B0"] == b0):
                new = [x for x in r.stats["metrics"] if x["roi"] == "pz" and abs(x["b"] - float(old["b"])) < 1e-6]
                assert new, f"no PZ row for {name} B0 {b0} b {old['b']}"
                matched += 1
                for ko, kn, mode, tol, scale_free in PAIRS:
                    if not scale_free and version != "v5":
                        continue
                    a, b = float(old[ko]), float(new[0][kn])
                    d = abs(a - b) / (abs(a) if mode == "rel" else 1)
                    worst[ko] = max(worst.get(ko, 0.0), d / tol)
    assert matched == 24
    assert all(v <= 1 for v in worst.values()), {k: round(v, 3) for k, v in worst.items()}
