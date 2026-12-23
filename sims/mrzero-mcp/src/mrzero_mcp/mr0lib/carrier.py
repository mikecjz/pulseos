"""MRzero carrier .seq: one slice, one (b, direction), all interleaves, prep RF as delay.

Rows are copied from the master byte-for-byte except:
  * the prep RF (SPAIR/CHESS) is removed from its block (same duration -> a delay);
    its spectral effect enters as the steady-state Mz factor of the per-voxel weight;
  * every shot is padded (last block) to the same-slice TR, so the slice sees its real TR;
  * extension (label) references are cleared;
  * optional dummy shots (copies of the first interleaf without ADC) go first.
The file is marked SimulationOnly and must never be played on a scanner.
"""
from __future__ import annotations

import numpy as np

from . import seqtext


def shot_rows(master, shot, tr_s, keep_adc=True):
    rows = []
    for bid in range(shot.first, shot.last + 1):
        r = list(master.row(bid))
        r[7] = 0
        if bid in shot.prep:
            r[2] = 0
        if not keep_adc:
            r[6] = 0
        rows.append(r)
    ticks = int(round(tr_s / master.raster))
    pad = ticks - sum(r[1] for r in rows)
    if pad < 0:
        raise ValueError(f"shot {shot.index} is longer ({sum(r[1] for r in rows) * master.raster:.4f} s) than TR {tr_s} s")
    rows[-1][1] += pad
    return rows


def write_carrier(master, shots, path, tr_s, fov_mm, matrix, z_m, b, direction, dummy_shots=0, tag="MRzero"):
    if any(len(s.ref) != 1 for s in shots):
        raise NotImplementedError("exactly one refocusing pulse per shot is supported")
    rows = []
    for _ in range(dummy_shots):
        rows += shot_rows(master, shots[0], tr_s, keep_adc=False)
    for s in shots:
        rows += shot_rows(master, s, tr_s)
    body = seqtext.replace_blocks(master.body, rows)
    defs = {k: v for k, v in master.defs.items()
            if not k.startswith(("NoiseScan", "EddyPrelobe", "SliceGap", "SliceSpacing", "SliceOrder"))}
    thk = master.defs.get("SliceThickness", "0.004").split()[0]
    defs.update(Name=f"{tag}_MRzero_ONLY",FOV=f"{fov_mm * 1e-3:g} {fov_mm * 1e-3:g} {thk}", Matrix=f"{matrix} {matrix} 1",
                TotalDuration=f"{(len(shots) + dummy_shots) * tr_s:.6f}", SlicePositions=f"{z_m:.6g}",
                BValues_s_mm2=f"{b:g}", DiffusionDirection=" ".join(f"{v:.4f}" for v in direction),
                DummyShots=str(dummy_shots),
                SimulationOnly="MRzero carrier; prep RF replaced by delay; NOT for the scanner")
    body = seqtext.replace_definitions(body, defs)
    path.write_bytes(seqtext.sign(body, master.trailer, master.md5))
    # sample bookkeeping: imaging ADC sample indices within the MRzero signal
    idx, offset = [], 0
    for s in shots:
        img = set(master.imaging_adcs(s))
        for bid in s.adc:
            n = master.block(bid).adc.num_samples
            if bid in img:
                idx.append(np.arange(offset, offset + n))
            offset += n
    return np.concatenate(idx), offset
