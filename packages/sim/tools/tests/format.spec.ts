/** What the chat model reads about a run. */
import { describe, expect, it } from 'vitest'
import type { SimRunRecord, SpectrumRunRecord } from '@pulseos/sim-protocol'
import { summarize } from '../src/format.ts'

const run = (ignoredPools?: number) => ({
  id: 'r', rev: 1, seq: 'gre2d', engine: 'mrzero', engineVersion: '1', phantom: 'tubes', settings: {}, cached: false, device: 'cpu', timing: {}, warnings: [],
  params: { set: 'arginine', hash: 'sha256:x', entries: { '*': 'arginine' }, ...(ignoredPools === undefined ? {} : { ignoredPools }) },
  grid: { nx: 8, ny: 8, fov: [0.2, 0.2], cartesian: true, samplesPerAdc: 8, adcCount: 8 },
  stats: { signalPeak: 1, echoPeak: 1, centreLine: 4, imageMax: 1, imageMean: 0.1, noiseStd: 0, tissueMeans: {}, simResolution: 8, repetitions: 8 },
}) as unknown as SimRunRecord

describe('summarize', () => {
  it('says how many MT/CEST pools the engine ignored and which engine simulates exchange', () => {
    expect(summarize(run(1), { defaultEngine: 'mrzero' })).toContain('1 MT/CEST pool ignored: the mrzero engine simulates the water pool only. Engine bmc simulates exchange.')
    expect(summarize(run(3), { defaultEngine: 'mrzero' })).toContain('3 MT/CEST pools ignored')
  })

  it('says nothing when no pool was ignored', () => {
    expect(summarize(run(), { defaultEngine: 'mrzero' })).not.toContain('MT/CEST')
  })
})

const sliceRun: SpectrumRunRecord = {
  id: 'run-1', rev: 1, seq: 'gre2d', engine: 'bmc', engineVersion: '1', phantom: 'brainweb-3d', settings: {}, resultKey: `sha256:${'a'.repeat(64)}`, seqHash: 'sha256:s',
  device: 'cpu', cached: false, timing: { totalMs: 1500 }, warnings: [], author: 'model', cause: 'test', kind: 'spectrum',
  spectrum: { points: 3, offsetRange: [-3.5, 3.5], m0: null, m0Scans: 0, min: { ppm: 0, z: 0.1 }, markers: [], mtrAsymPeak: null, pools: ['water'], b0: 3, tissues: ['gm', 'wm'], meanOf: ['gm', 'wm'] },
}

describe('summarize: the slice an engine cut out of a 3D phantom', () => {
  it('prints the slice the engine applied, with its thickness', () => {
    const text = summarize({ ...sliceRun, slice: { orientation: 'coronal', position: -2.5, thickness: 2, fov: [216, 180] } }, { defaultEngine: 'mrzero' })
    expect(text).toContain('Slice: coronal · -2.5 mm · FOV 216 × 180 mm, 2 mm thick (position from the phantom centre along the slice normal).')
  })

  it('writes a positive position with a sign, and says nothing for a whole-volume run', () => {
    expect(summarize({ ...sliceRun, slice: { orientation: 'axial', position: 3, thickness: 2, fov: [216, 216] } }, { defaultEngine: 'mrzero' })).toContain('Slice: axial · +3 mm · FOV 216 × 216 mm')
    expect(summarize(sliceRun, { defaultEngine: 'mrzero' })).not.toContain('Slice:')
  })
})

describe('summarize: a DWI run', () => {
  const dwiRun = {
    id: 'd1', rev: 3, seq: 'dwi', engine: 'mrzero-dwi', engineVersion: '1.6.0+mrzero-mcp.0.3.0+mr0lib', phantom: 'pelvis_hands', settings: {},
    resultKey: `sha256:${'d'.repeat(64)}`, seqHash: 'sha256:x', device: 'cuda:0', cached: false, timing: { totalMs: 54000 }, warnings: [], author: 'model', cause: 'c',
    kind: 'dwi', routed: 'diffusion',
    dwi: {
      bValues: [0, 800], allBValues: [0, 800], sources: ['in_fov', 'outer_body', 'hands'], rois: ['pz'], convention: 'siemens_xa', b0: 'zero',
      groups: [{ b: 0, dir: 0, direction: [0, 0, 0], bComputed: 0.2, interleaves: 1, shots: 1 }, { b: 800, dir: 0, direction: [1, 0, 0], bComputed: 800.8, interleaves: 1, shots: 1 }],
      metrics: [{ b: 800, roi: 'pz', pixels: 139, nrmseInFovPct: 1.2, traceInFov: 0.024, traceTotal: 0.025, traceTruth: 0.0235, aliasPct: 18.4, adcTotal: 1.635, adcInFov: 1.671, adcTruth: 1.722 }],
      sequenceSlice: { positionMm: 0, index: 1, positionsMm: [-4, 0, 4] },
      measured: { trS: 0.75, teS: 0.07694, teEchoS: 0.07694, prepTiS: 0.00863, prepPeriodS: 0.25, dummyShots: 1 },
      matrix: 96, fovMm: 220, kRelativeErrorMax: 1.2e-5, excAfterCentreGxCycles: 0, shots: 12, shotsWithoutAdc: 0, rf: [], phantomVoxels: 76268, fatHz: -440.7,
    },
  } as unknown as SimRunRecord

  it('names the routing, the slice and timing, and has a metrics row per (b, ROI)', () => {
    const text = summarize(dwiRun, { defaultEngine: 'mrzero' })
    expect(text).toContain('[[sim:r3/pelvis_hands@mrzero-dwi]]')
    expect(text).toContain('routed here automatically because the sequence has diffusion weighting')
    expect(text).toContain('the DWI engine takes no parameter set')
    expect(text).toContain('Sequence slice 0 mm (index 1 of -4 mm, 0 mm, +4 mm), RF convention siemens_xa, B0 zero')
    expect(text).toContain('TE 76.9 ms')
    expect(text).toContain('| 800 | pz | 1.2 | 18.4 | 0.024 (0.0235) | 1.635 / 1.671 / 1.722 |')
    expect(text).toContain('b 800 (1 direction, measured 800.8)')
  })

  it('compares the ADC with the previous DWI run on the same phantom', () => {
    const previous = { ...dwiRun, id: 'd0', rev: 2, dwi: { ...(dwiRun as { dwi: object }).dwi, metrics: [{ b: 800, roi: 'pz', adcTotal: 1.5 }] } } as unknown as SimRunRecord
    expect(summarize(dwiRun, { defaultEngine: 'mrzero', previous })).toContain('ADC compared with r2 on the same phantom: pz 1.5 -> 1.635')
  })
})
