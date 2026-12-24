/** The pulseos.sim/1 reply checks and [[sim:...]] tokens. */
import { describe, expect, it } from 'vitest'
import { decodePart, describeSlice, findSimReferences, formatSimReference, isPartInfo, isResultKey, parseEngineInfo, parsePhantoms, parseScoutReply, parseSimParams, parseSimulateReply, parseSliceSettings, SLICE_ORIENTATIONS } from '../src/index.ts'

const key = 'a'.repeat(64)
const part = (file: string) => ({ file, shape: [2, 2], dtype: 'complex64' })
const reply = {
  resultKey: key,
  parts: { image: part('image.c64'), kspace: part('kspace.c64'), signal: part('signal.c64') },
  stats: { signalPeak: 1, tissueMeans: {} },
  grid: { nx: 2, ny: 2 },
}
const spectrum = {
  resultKey: key, kind: 'spectrum',
  parts: { spectrum: { file: 'spectrum.f32', shape: [3, 5], dtype: 'float32' } },
  spectrum: { points: 5, min: { ppm: 0, z: 0.01 }, markers: [] },
}

describe('pulseos.sim/1 replies', () => {
  it('checks 3D image planes and preserves the unsliced acquisition-order signal', () => {
    const grid = { ...reply.grid, nz: 3, fovZ: 0.12, adcCount: 6, samplesPerAdc: 2 }
    const parts = {
      image: { ...reply.parts.image, shape: [3, 2, 2] },
      kspace: { ...reply.parts.kspace, shape: [3, 2, 2] },
      signal: { ...reply.parts.signal, shape: [6, 2] },
    }
    expect(parseSimulateReply({ ...reply, grid, parts })).toMatchObject({ grid, parts })
    expect(() => parseSimulateReply({ ...reply, grid: { ...grid, nz: 4 }, parts })).toThrow('volume grid')
    expect(() => parseSimulateReply({ ...reply, grid: { ...grid, slices: 3 }, parts })).toThrow('volume grid')
    expect(() => parseSimulateReply({ ...reply, grid, parts: { ...parts, signal: parts.image } })).toThrow('signal')
  })

  it('accepts a well-formed simulate reply and fills optional fields', () => {
    expect(parseSimulateReply(reply)).toMatchObject({ resultKey: key, warnings: [], device: 'unknown' })
  })

  it('keeps the parameters an engine reports and rejects malformed ones', () => {
    const params = { set: 's', hash: `sha256:${'a'.repeat(64)}`, tissues: { gm: { entry: 'e', t1: 1.3, t2: 0.1, pd: 0.8 } } }
    expect(parseSimulateReply({ ...reply, params }).params).toEqual(params)
    expect(parseSimulateReply(reply).params).toBeUndefined()
    expect(() => parseSimulateReply({ ...reply, params: { ...params, tissues: { gm: { entry: 'e' } } } })).toThrow('params for tissue "gm"')
    expect(parseSimulateReply({ ...reply, params: { ...params, ignoredPools: 2 } }).params?.ignoredPools).toBe(2)
    for (const ignoredPools of [-1, 1.5, '1']) expect(() => parseSimulateReply({ ...reply, params: { ...params, ignoredPools } })).toThrow('ignoredPools')
  })

  it('rejects replies that could escape the result directory or lack parts', () => {
    expect(() => parseSimulateReply({ ...reply, resultKey: '../etc' })).toThrow('resultKey')
    expect(() => parseSimulateReply({ ...reply, parts: { ...reply.parts, image: part('../x.c64') } })).toThrow('"image"')
    expect(() => parseSimulateReply({ ...reply, parts: { image: part('image.c64') } })).toThrow('"kspace"')
    expect(() => parseSimulateReply(undefined)).toThrow('no structured content')
  })

  it('accepts a spectrum reply, which has one float32 part and a summary instead of stats and grid', () => {
    expect(parseSimulateReply(spectrum)).toMatchObject({ kind: 'spectrum', warnings: [] })
    expect(() => parseSimulateReply({ ...spectrum, spectrum: undefined })).toThrow('spectrum summary')
    expect(() => parseSimulateReply({ ...spectrum, parts: reply.parts })).toThrow('"spectrum"')
    expect(() => parseSimulateReply({ ...spectrum, parts: { spectrum: { file: 'spectrum.f32', shape: [3, 4], dtype: 'float32' } } })).toThrow('does not match')
  })

  it('accepts tissue spectra and maps only together, with their tissue names and matching shapes', () => {
    const tissues = { file: 'tissues.f32', shape: [2, 5], dtype: 'float32' }
    const maps = { file: 'maps.f32', shape: [2, 3, 4, 4], dtype: 'float32' }
    const brain = { ...spectrum, parts: { ...spectrum.parts, tissues, maps }, spectrum: { ...spectrum.spectrum, tissues: ['gm', 'wm'], meanOf: ['gm', 'wm'] } }
    expect(parseSimulateReply(brain)).toMatchObject({ kind: 'spectrum' })
    expect(() => parseSimulateReply({ ...brain, parts: { ...spectrum.parts, tissues } })).toThrow('both parts')
    expect(() => parseSimulateReply({ ...brain, spectrum: spectrum.spectrum })).toThrow('both parts')
    expect(() => parseSimulateReply({ ...brain, parts: { ...brain.parts, tissues: { ...tissues, shape: [3, 5] } } })).toThrow('tissues part')
    expect(() => parseSimulateReply({ ...brain, parts: { ...brain.parts, maps: { ...maps, shape: [2, 16] } } })).toThrow('maps part')
    expect(() => parseSimulateReply({ ...reply, kind: 'movie' })).toThrow('unknown result kind')
  })

  it('keeps the slice an engine reports and rejects a malformed one', () => {
    const slice = { orientation: 'coronal', position: -3.5, thickness: 2, fov: [216, 180] }
    expect(parseSimulateReply({ ...spectrum, slice }).slice).toEqual(slice)
    expect(parseSimulateReply(spectrum).slice).toBeUndefined()
    expect(() => parseSimulateReply({ ...reply, slice: { ...slice, orientation: 'oblique' } })).toThrow('orientation')
    expect(() => parseSimulateReply({ ...reply, slice: { ...slice, position: '3' } })).toThrow('position')
    expect(() => parseSimulateReply({ ...reply, slice: { ...slice, thickness: 0 } })).toThrow('thickness')
    expect(() => parseSimulateReply({ ...reply, slice: { ...slice, fov: [216] } })).toThrow('fov')
  })

  it('accepts only plain part files whose extension matches the element type', () => {
    expect(isPartInfo({ file: 'spectrum.f32', shape: [3, 5], dtype: 'float32' })).toBe(true)
    expect(isPartInfo({ file: 'spectrum.c64', shape: [3, 5], dtype: 'float32' })).toBe(false)
    expect(isPartInfo({ file: '../spectrum.f32', shape: [3, 5], dtype: 'float32' })).toBe(false)
    expect(isPartInfo({ file: 'image.c64', shape: [2, -1], dtype: 'complex64' })).toBe(false)
  })

  it('checks engine info and phantom lists', () => {
    expect(() => parseEngineInfo({ protocol: 'other/1', engine: 'x', engineVersion: '1' })).toThrow('expected pulseos.sim/1')
    expect(parseEngineInfo({ protocol: 'pulseos.sim/1', engine: 'x', engineVersion: '1' }).engine).toBe('x')
    expect(() => parsePhantoms({ phantoms: [{ id: 'a' }] })).toThrow('without id or hash')
  })

  it('validates result keys and decodes parts', () => {
    expect(isResultKey(key)).toBe(true)
    expect(isResultKey(key.toUpperCase())).toBe(false)
    expect(decodePart(new Float32Array(8).buffer, { shape: [2, 2], dtype: 'complex64' })).toHaveLength(8)
    expect(() => decodePart(new Float32Array(6).buffer, { shape: [2, 2], dtype: 'complex64' })).toThrow('expected 32')
    expect(decodePart(new Float32Array(15).buffer, { shape: [3, 5], dtype: 'float32' })).toHaveLength(15)
    expect(() => decodePart(new Float32Array(15).buffer, { shape: [3, 5], dtype: 'complex64' })).toThrow('expected 120')
  })
})

describe('[[sim:...]] references', () => {
  it('finds and formats tokens', () => {
    const tokens = findSimReferences('compare [[sim:r3/brainweb-axial]] with [[sim:r4/tubes@mrzero]]; not [[sim:3/tubes]]')
    expect(tokens.map(t => [t.rev, t.phantom, t.engine])).toEqual([[3, 'brainweb-axial', null], [4, 'tubes', 'mrzero']])
    expect(formatSimReference(3, 'tubes')).toBe('[[sim:r3/tubes]]')
    expect(formatSimReference(3, 'tubes', 'koma')).toBe('[[sim:r3/tubes@koma]]')
  })
})

describe('simulation parameters', () => {
  const params = { set: 'brainweb-3t', hash: `sha256:${'b'.repeat(64)}`, tissues: { '*': { id: 'x', yaml: 'water_pool: {f: 1, t1: 1, t2: 0.1}\n' } } }

  it('accepts resolved parameters', () => {
    expect(parseSimParams(params)).toEqual(params)
  })

  it('names the first malformed field', () => {
    expect(() => parseSimParams(undefined)).toThrow('params must be an object')
    expect(() => parseSimParams({ ...params, set: '' })).toThrow('params.set')
    expect(() => parseSimParams({ ...params, hash: 'abc' })).toThrow('params.hash')
    expect(() => parseSimParams({ ...params, tissues: { gm: { id: 'x' } } })).toThrow('params.tissues["gm"]')
  })
})

describe('slice settings', () => {
  it('reads numbers and numeric strings, and leaves blank values out', () => {
    expect(parseSliceSettings({ slice: '-3.5', orientation: 'sagittal', fov: 120 })).toEqual({ slice: -3.5, orientation: 'sagittal', fov: 120 })
    expect(parseSliceSettings({ slice: '', orientation: null })).toEqual({})
    expect(parseSliceSettings({ slice: 0 })).toEqual({ slice: 0 })
  })

  it('names the bad value', () => {
    expect(() => parseSliceSettings({ slice: 'abc' })).toThrow('slice must be a number in mm, got "abc"')
    expect(() => parseSliceSettings({ orientation: 'oblique' })).toThrow('orientation must be one of axial, coronal, sagittal')
    expect(() => parseSliceSettings({ fov: 0 })).toThrow('fov must be greater than 0')
    expect(() => parseSliceSettings({ fov: '-5' })).toThrow('fov must be greater than 0')
    expect(() => parseSliceSettings({ fov: 'Infinity' })).toThrow('fov must be a number')
  })

  it('reads a rectangular fov, an offset and a stack, as arrays or u,v text', () => {
    expect(parseSliceSettings({ fov: '120,80', offset: '10,-5', slices: '5', spacing: '3' })).toEqual({ fov: [120, 80], offset: [10, -5], slices: 5, spacing: 3 })
    expect(parseSliceSettings({ fov: [90, 90], offset: [3, 4], slices: 2 })).toEqual({ fov: 90, offset: [3, 4], slices: 2 })
  })

  it('leaves out values equal to the default, so equal requests hash equally', () => {
    expect(parseSliceSettings({ offset: [0, 0], slices: 1, spacing: 4 })).toEqual({})
    expect(parseSliceSettings({ fov: '100,100' })).toEqual({ fov: 100 })
  })

  it('names a bad pair or stack value', () => {
    expect(() => parseSliceSettings({ fov: [1, 2, 3] })).toThrow('fov must be a number or a pair u,v')
    expect(() => parseSliceSettings({ fov: '100,-1' })).toThrow('fov must be greater than 0 mm, got 100,-1')
    expect(() => parseSliceSettings({ offset: 5 })).toThrow('offset must be a pair u,v')
    expect(() => parseSliceSettings({ slices: 65 })).toThrow('slices must be a whole number from 1 to 64')
    expect(() => parseSliceSettings({ slices: '2.5' })).toThrow('slices must be a whole number')
    expect(() => parseSliceSettings({ slices: 3, spacing: 0 })).toThrow('spacing must be greater than 0')
  })

  it('describes a stack and an off-centre region in one line', () => {
    expect(describeSlice({ orientation: 'axial', position: 3, thickness: 2, fov: [216, 216] })).toBe('axial · +3 mm · FOV 216 × 216 mm')
    expect(describeSlice({ orientation: 'axial', position: 0, thickness: 2, fov: [140, 120], slices: 4, spacing: 3, positions: [-5, -1, 1, 5] }))
      .toBe('axial · 4 slices at -5, -1, +1, +5 mm · FOV 140 × 120 mm')
    expect(describeSlice({ orientation: 'coronal', position: 0, thickness: 2, fov: [120, 100], offset: [10, -5], slices: 5, spacing: 4, positions: [-8, -4, 0, 4, 8] }))
      .toBe('coronal · 5 slices × 4 mm at -8 … +8 mm · FOV 120 × 100 mm at +10, -5 mm')
  })

  it('checks the slices an engine reports', () => {
    const slice = { orientation: 'axial', position: 0, thickness: 2, fov: [100, 100], slices: 2, spacing: 4, positions: [-2, 2], offset: [1, 2] }
    const parts = Object.fromEntries(Object.entries(reply.parts).map(([name, info]) => [name, { ...info, shape: [2, ...info.shape] }]))
    const stack = { ...reply, slice, grid: { ...reply.grid, slices: 2 }, parts }
    expect(parseSimulateReply(stack).slice).toEqual(slice)
    expect(() => parseSimulateReply({ ...reply, slice })).toThrow('wrong slice count')
    expect(() => parseSimulateReply({ ...stack, parts: reply.parts })).toThrow('stack')
    expect(() => parseSimulateReply({ ...stack, slice: { ...slice, spacing: 0 } })).toThrow('geometry')
    expect(() => parseSimulateReply({ ...stack, slice: { ...slice, positions: undefined } })).toThrow('geometry')
    expect(() => parseSimulateReply({ ...reply, slice: { ...slice, positions: [0] } })).toThrow('do not match their count')
    expect(() => parseSimulateReply({ ...reply, slice: { ...slice, offset: [1] } })).toThrow('offset')
  })

  it('has a normal and two in-plane axes per orientation, all distinct', () => {
    for (const { normal, inPlane } of Object.values(SLICE_ORIENTATIONS)) expect(new Set([normal, ...inPlane]).size).toBe(3)
  })
})

describe('phantom scout', () => {
  const scout = { resultKey: 'a'.repeat(64), parts: { scout: { file: 'scout.f32', shape: [90, 108, 108], dtype: 'float32' } }, phantomHash: 'sha256:x', centres: { axial: -11, coronal: 3, sagittal: 1 } }

  it('keeps a well-formed reply', () => {
    expect(parseScoutReply(scout)).toEqual(scout)
  })

  it('rejects a reply without a 3D float32 part or a centre per orientation', () => {
    expect(() => parseScoutReply({ ...scout, resultKey: 'x' })).toThrow('resultKey')
    expect(() => parseScoutReply({ ...scout, parts: { scout: { ...scout.parts.scout, shape: [2, 2] } } })).toThrow('scout part')
    expect(() => parseScoutReply({ ...scout, parts: { scout: { file: 'scout.c64', shape: [1, 1, 1], dtype: 'complex64' } } })).toThrow('scout part')
    expect(() => parseScoutReply({ ...scout, centres: { axial: 0 } })).toThrow('centre per orientation')
  })
})

const c = (file: string, shape: number[]) => ({ file, shape, dtype: 'complex64' })
const f = (file: string, shape: number[]) => ({ file, shape, dtype: 'float32' })

describe('dwi replies', () => {
  const dwiReply = (bValues: number[], groups: number) => ({
    resultKey: key, kind: 'dwi',
    parts: {
      dwi: c('dwi.c64', [groups, 4, 6]), sources: c('sources.c64', [groups, 3, 4, 6]),
      trace: f('trace.f32', [bValues.length, 4, 6]), infov: f('infov.f32', [bValues.length, 4, 6]), truth: f('truth.f32', [bValues.length, 4, 6]),
      rois: f('rois.f32', [4, 6]), ...(bValues.length > 1 ? { adc: f('adc.f32', [3, 4, 6]) } : {}),
    },
    dwi: {
      bValues, allBValues: [0, 800], groups: Array.from({ length: groups }, (_, i) => ({ b: 800, dir: i, direction: [1, 0, 0] })),
      metrics: [], sources: ['in_fov', 'outer_body', 'hands'], rois: [], kRelativeErrorMax: 0, fovMm: 220,
      sequenceSlice: { positionMm: 0, positionsMm: [0] }, measured: { trS: 1, teS: 0.08 },
    },
  })

  it('accepts a well-formed dwi result, with and without the ADC part', () => {
    expect(parseSimulateReply(dwiReply([0, 800], 4)).kind).toBe('dwi')
    expect(parseSimulateReply(dwiReply([800], 3)).kind).toBe('dwi')
  })

  it('rejects parts that do not match the summary', () => {
    const badDirection = dwiReply([800], 3)
    badDirection.dwi.groups[0]!.direction.pop()
    expect(() => parseSimulateReply(badDirection)).toThrow(/direction/)
    const wrongGroups = dwiReply([0, 800], 4)
    wrongGroups.dwi.groups.pop()
    expect(() => parseSimulateReply(wrongGroups)).toThrow(/dwi part/)
    const noAdc = dwiReply([0, 800], 4) as ReturnType<typeof dwiReply> & { parts: { adc?: unknown } }
    delete noAdc.parts.adc
    expect(() => parseSimulateReply(noAdc)).toThrow(/adc/)
    const complexTrace = dwiReply([0, 800], 4)
    complexTrace.parts.trace = c('trace.c64', [2, 4, 6]) as typeof complexTrace.parts.trace
    expect(() => parseSimulateReply(complexTrace)).toThrow(/"trace"/)
    expect(() => parseSimulateReply({ ...dwiReply([0, 800], 4), dwi: undefined })).toThrow(/dwi summary/)
  })
})

describe('bValues setting', () => {
  it('parses a comma list into ascending distinct b-values; blank is the default', async () => {
    const { parseBValues } = await import('../src/index.ts')
    expect(parseBValues('800, 0,800 1500')).toEqual([0, 800, 1500])
    expect(parseBValues([1000, 0])).toEqual([0, 1000])
    expect(parseBValues('')).toBeUndefined()
    expect(parseBValues('  ')).toBeUndefined()
    expect(parseBValues(null)).toBeUndefined()
    expect(() => parseBValues('0,abc')).toThrow(/bValues/)
    expect(() => parseBValues('-5')).toThrow(/bValues/)
  })
})
