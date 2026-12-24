/**
 * The DWI engine behind `ctx.pulseSim.run`, against the fake engine in its `mrzero-dwi` mode over real MCP stdio:
 * a request that names no engine goes to `mrzero-dwi` when the revision's sequence has diffusion weighting, an
 * explicit engine always wins, the DWI engine runs without a parameter set, and its `dwi` result is recorded.
 */
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterAll, beforeAll, describe, expect, it } from 'vitest'
import { Context } from '@deepseek-ai/cordis'
import { Session, type SessionId } from '@deepseek-ai/dsh-session'
import { brandString } from '@deepseek-ai/dsh-brand'
import type { RevisionRecord, SequenceEvent, SequenceModel } from '@pulseos/seq-protocol'
import { parseSimulateReply } from '@pulseos/sim-protocol'
import PulseSimService, { type EngineConfig, type SimOutcome, type SimRequest } from '../src/index.ts'

const SEQ = `[BLOCKS]\n 1 10 1 0 0 1 0 0\n 2 10 0 1 0 0 1 0\n 3 10 0 1 0 0 1 0\n\n[ADC]\n1 8 100 0 0 0\n`

const base = { block: 0, loop: {}, delay: 0, fingerprint: '' }
const rf = (t0: number, use: string, flipAngle: number): SequenceEvent => ({
  ...base, id: `t:rf${t0}.rf`, role: `rf${t0}`, name: 'rf', channel: 'rf', kind: 'rf', t0, duration: 1e-3,
  shape: 'box', peak: 1, peakUnit: 'uT', flipAngle, freqOffset: 0, phaseOffset: 0, use,
})
const lobe = (t0: number, amplitude: number): SequenceEvent => ({
  ...base, id: `t:d${t0}.gx`, role: `d${t0}`, name: 'gx', channel: 'gx', kind: 'trap', t0, duration: 11e-3,
  amplitude, amplitudeUnit: 'mT/m', rise: 0.5e-3, flat: 10e-3, fall: 0.5e-3, area: 0, areaUnit: '1/m',
})
const adc: SequenceEvent = {
  ...base, id: 't:adc.adc', role: 'adc', name: 'adc', channel: 'adc', kind: 'adc', t0: 35e-3, duration: 1e-4, numSamples: 8, dwell: 1e-5, freqOffset: 0, phaseOffset: 0,
}
/** A spin echo with two gx lobes of `amplitude` mT/m around the 180 (b ~ 1000 s/mm² at 40 mT/m; the RF use is unknown, as for an opened .seq). */
const model = (amplitude: number): SequenceModel => ({
  schema: 'pulseos.sequence/1', seq: 't', recipe: { hash: '', file: null }, pypulseqVersion: '', profile: { id: '', title: '', limits: {} },
  params: {}, duration: 0.05, loops: [], roles: [], blocks: [], markers: [], timing: { ok: true, errors: [] },
  events: [rf(0, 'undefined', 90), lobe(2e-3, amplitude), rf(16e-3, 'undefined', 180), lobe(20e-3, amplitude), adc],
  shapes: { box: { t: [0, 0.5e-3, 1e-3], value: [1, 1, 1] } },
})

let scratch: string
let sim: PulseSimService
let ctx: Context
const session = Session.create(brandString<SessionId>('dwi-spec'))
const revision = (rev: number, seq: string): RevisionRecord => ({ rev, seq, modelHash: `sha256:${String(rev).repeat(64)}` }) as unknown as RevisionRecord
/** r1 diffusion SE, r2 the same without lobes, r3 a model that cannot be read, r4 diffusion named gre (the fake DWI engine rejects it). */
const revisions = [revision(1, 'dwi-se'), revision(2, 'se'), revision(3, 'unreadable'), revision(4, 'gre-dwi')]
const definitions = [
  'offsets_ppm -4 0 4', 'PulseOSTags cEsT 3D', 'Tags DWI', 'PulseOSTags normal 3D non-cartesian',
  'BValues_s_mm2 0 800', 'PulseOSTags CEST DWI', 'PulseOSTags DWI 3D', 'Name CEST_DWI_3D # Tags DWI',
]
for (const [i] of definitions.entries()) revisions.push(revision(i + 5, 'test'))
const models: Record<number, SequenceModel | null> = { 1: model(40), 2: model(0), 3: null, 4: model(40), 5: model(40), 8: model(40) }

beforeAll(async () => {
  scratch = await mkdtemp(join(tmpdir(), 'pulseos-sim-dwi-'))
  const files = new Map<number, string>()
  for (const r of revisions) {
    const file = join(scratch, `r${r.rev}.seq`)
    await writeFile(file, r.rev >= 5 ? `[DEFINITIONS]\n${definitions[r.rev - 5]}\n\n${SEQ}` : r.seq === 'gre-dwi' ? `[DEFINITIONS]\nName gre_dwi\n\n${SEQ}` : SEQ)
    files.set(r.rev, file)
  }
  const dataDir = join(scratch, 'data')
  await mkdir(dataDir, { recursive: true })
  ctx = new Context()
  ctx.provide('pulseSeq', {
    current: () => revisions[0],
    revision: (_: Session, rev: number) => revisions.find(r => r.rev === rev),
    seqPath: (r: RevisionRecord) => files.get(r.rev)!,
    model: (hash: string) => {
      const found = models[revisions.find(r => r.modelHash === hash)!.rev]
      return found ? Promise.resolve(found) : Promise.reject(new Error('no model'))
    },
  })
  ctx.provide('sessionProjections', { register: () => Promise.resolve({ stateOf: () => ({ runs: [], lastFailure: null }) }) })
  await ctx.plugin(PulseSimService, {
    dataDir, defaultEngine: 'fake', defaultParams: { tubes: 'tubes-3t', voxel: 'brainweb-3t-wm' }, defaultPhantom: 'tubes',
    engines: { bmc: { launcher: 'fake', defaultPhantom: 'voxel', fakeDelayMs: 0 } as EngineConfig, fake: { launcher: 'fake', fakeDelayMs: 0 } as EngineConfig, 'mrzero-dwi': { launcher: 'fake', fakeDelayMs: 0 } as EngineConfig },
    idleShutdownMs: 0, libraryBaseUrl: 'http://127.0.0.1:1',
  })
  sim = ctx.pulseSim
}, 30_000)

afterAll(async () => {
  await ctx?.fiber.dispose()
  await rm(scratch, { recursive: true, force: true })
})

async function outcome(request: Partial<SimRequest>): Promise<SimOutcome> {
  return (await sim.run(session, { author: 'user', cause: 'test', ...request })).done
}

describe('contrast and geometry', () => {
  it('routes CEST offsets before b estimation and applies engine-specific defaults', async () => {
    for (const rev of [5, 6]) {
      const done = await outcome({ rev })
      if (!done.ok) throw new Error(done.failure.error.message)
      expect(done.run).toMatchObject({ engine: 'bmc', phantom: 'voxel', kind: 'spectrum' })
    }
    expect(await sim.simulationRoute(revisions[5]!)).toMatchObject({ contrast: 'cest', volume: true })
  })

  it('honours DWI tags and b-value definitions even without a model', async () => {
    for (const rev of [7, 9]) {
      const done = await outcome({ rev })
      if (!done.ok) throw new Error(done.failure.error.message)
      expect(done.run).toMatchObject({ engine: 'mrzero-dwi', kind: 'dwi' })
    }
  })

  it('keeps geometry independent of contrast and ignores names and comments', async () => {
    expect(await sim.simulationRoute(revisions[7]!)).toEqual({ engine: 'fake', contrast: 'normal', volume: true, nonCartesian: true })
    expect(await sim.simulationRoute(revisions[11]!)).toEqual({ engine: 'fake', contrast: 'normal', volume: false, nonCartesian: false })
    const done = await outcome({ rev: 5, engine: 'fake' })
    if (!done.ok) throw new Error(done.failure.error.message)
    expect(done.run).toMatchObject({ grid: { cartesian: true }, engine: 'fake', phantom: 'tubes' })
  })

  it('rejects conflicting assignments and unsupported DWI volumes', async () => {
    await expect(outcome({ rev: 10 })).rejects.toThrow('Conflicting contrast')
    await expect(outcome({ rev: 11 })).rejects.toThrow('3D DWI')
  })
})

describe('diffusion routing', () => {
  it('sends a diffusion sequence to mrzero-dwi when the request names no engine, without a parameter set', async () => {
    const done = await outcome({ rev: 1 })
    if (!done.ok) throw new Error(done.failure.error.message)
    const run = done.run
    expect(run).toMatchObject({ engine: 'mrzero-dwi', phantom: 'pelvis_hands', kind: 'dwi', routed: 'diffusion' })
    expect(run.params).toBeUndefined()
    if (run.kind !== 'dwi') throw new Error('expected a dwi run')
    expect(run.dwi.bValues).toEqual([0, 800])
    expect(run.dwi.groups).toHaveLength(4)
    const { parts, meta } = await sim.result(run.resultKey)
    expect(Object.keys(parts).toSorted()).toEqual(['adc', 'dwi', 'infov', 'rois', 'sources', 'trace', 'truth'])
    expect(() => parseSimulateReply({ ...meta, resultKey: run.resultKey.replace(/^sha256:/, '') })).not.toThrow()
    const trace = await sim.part(run.resultKey, 'trace')
    expect(trace.info).toMatchObject({ dtype: 'float32', shape: [2, 16, 16] })
  })

  it('keeps a sequence without diffusion, and one whose model cannot be read, on the default engine', async () => {
    for (const rev of [2, 3]) {
      const done = await outcome({ rev })
      if (!done.ok) throw new Error(done.failure.error.message)
      expect(done.run.engine).toBe('fake')
      expect(done.run.kind).not.toBe('dwi')
    }
    expect(await sim.simulationRoute(revisions[0]!)).toMatchObject({ contrast: 'dwi' })
    expect(await sim.simulationRoute(revisions[1]!)).toMatchObject({ contrast: 'normal' })
  })

  it('lets an explicit engine win over the routing', async () => {
    const done = await outcome({ rev: 1, engine: 'fake' })
    if (!done.ok) throw new Error(done.failure.error.message)
    expect(done.run.engine).toBe('fake')
    expect('routed' in done.run).toBe(false)
  })

  it('passes the DWI settings, keys the cache on them, and drops the ADC with one b-value', async () => {
    const one = await outcome({ rev: 1, settings: { bValues: [800], convention: 'builder' } })
    if (!one.ok || one.run.kind !== 'dwi') throw new Error('expected a dwi run')
    expect(one.run.dwi.bValues).toEqual([800])
    expect(one.run.dwi.convention).toBe('builder')
    const { parts } = await sim.result(one.run.resultKey)
    expect(parts.adc).toBeUndefined()
    const again = await outcome({ rev: 1, settings: { convention: 'builder', bValues: [800] } })
    if (!again.ok) throw new Error(again.failure.error.message)
    expect(again.run.resultKey).toBe(one.run.resultKey)
    expect(again.run.cached).toBe(true)
  })

  it('reports a sequence the DWI engine rejects as an input failure', async () => {
    const done = await outcome({ rev: 4 })
    expect(done.ok).toBe(false)
    if (done.ok) return
    expect(done.failure).toMatchObject({ engine: 'mrzero-dwi', error: { kind: 'input' } })
    expect(done.failure.error.message).toMatch(/spin-echo/)
    expect(done.failure.params).toBeUndefined()
  })

  it('lists the DWI engine as taking no parameter set', () => {
    const states = sim.engines()
    expect(states.find(e => e.id === 'mrzero-dwi')).toMatchObject({ params: false, defaultPhantom: 'pelvis_hands' })
    expect(states.find(e => e.id === 'fake')).toMatchObject({ params: true })
  })
})

describe('mrzero-dwi launch', () => {
  it('starts the mrzero-mcp server in its DWI mode, in Docker and locally', async () => {
    const { launchSpec, resolveEngine } = await import('../src/launch.ts')
    const engine = resolveEngine('mrzero-dwi', {})
    expect(engine).toMatchObject({ image: 'pulseos/mrzero-mcp:dev', script: 'mrzero-mcp', serverArgs: ['--engine', 'mrzero-dwi'], params: false, defaultPhantom: 'pelvis_hands' })
    const docker = launchSpec({ ...engine, launcher: 'docker', gpu: 0 }, '/data/sim', { uid: 1000, gid: 1000 })
    expect(docker.args.slice(-3)).toEqual(['pulseos/mrzero-mcp:dev', '--engine', 'mrzero-dwi'])
    const local = launchSpec({ ...engine, launcher: 'local', gpu: null }, '/data/sim', { uid: 1000, gid: 1000 })
    expect(local.args.slice(0, 5)).toEqual(['serve', '--phantoms', expect.stringContaining('mrzero-mcp'), '--engine', 'mrzero-dwi'])
    expect(resolveEngine('mrzero', {}).serverArgs).toEqual([])
  })
})
