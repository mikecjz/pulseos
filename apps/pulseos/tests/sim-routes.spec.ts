/** The simulation panel's host (viewer package, run here because its own tests are browser-side): the run route's query parameters: what reaches `sim.run` as settings, and the 400 for a bad value. */
import { beforeEach, describe, expect, it } from 'vitest'
import { Context } from '@deepseek-ai/cordis'
import type { SimRequest } from '../../../packages/sim/service/src/index.ts'
import { apply, SIM_RUN_PATH } from '../../../packages/sim/viewer/src/index.ts'

let post: (query: string) => Promise<Response>
let requests: SimRequest[]

beforeEach(() => {
  requests = []
  const routes = new Map<string, (request: Request) => Promise<Response>>()
  const ctx = new Context()
  ctx.provide('connection', { fetch: { register: (route: { path: string; fetch: (request: Request) => Promise<Response> }) => { routes.set(route.path, route.fetch); return () => Promise.resolve() } } })
  ctx.provide('sessions', { get: () => ({}) })
  ctx.provide('pulseSeq', {})
  ctx.provide('pulseSim', {
    state: () => ({ runs: [{ id: 'd1', engine: 'mrzero-dwi', settings: { convention: 'builder', b0: false, sliceIndex: 2, bValues: [800] } }] }),
    run: (_session: unknown, request: SimRequest) => { requests.push(request); return Promise.resolve({ id: 'j1', done: Promise.resolve() }) } })
  apply(ctx)
  post = query => routes.get(SIM_RUN_PATH)!(new Request(`http://host${SIM_RUN_PATH}?sessionId=s1&${query}`, { method: 'POST' }))
})

describe('POST the run route', () => {
  it('keeps DWI slice and RF settings when requesting all b-values from a run', async () => {
    expect((await post('engine=mrzero-dwi&settingsFrom=d1&bValues=0,800')).status).toBe(202)
    expect(requests[0]!.settings).toEqual({ sliceIndex: 2, convention: 'builder', b0: false, bValues: [0, 800] })
    expect((await post('engine=mrzero&settingsFrom=d1')).status).toBe(400)
    expect((await post('engine=mrzero-dwi&settingsFrom=missing')).status).toBe(400)
    expect(requests).toHaveLength(1)
  })

  it('passes slice, orientation and fov on as settings', async () => {
    const response = await post('phantom=brain-cest&slice=-3.5&orientation=coronal&fov=120')
    expect(response.status).toBe(202)
    expect(requests[0]).toMatchObject({ phantom: 'brain-cest', settings: { slice: -3.5, orientation: 'coronal', fov: 120 } })
  })

  it('sends no settings when the values are absent or empty', async () => {
    expect((await post('slice=&fov=')).status).toBe(202)
    expect(requests[0]!.settings).toEqual({})
  })

  it.each([
    ['slice=abc', 'slice must be a number in mm'],
    ['orientation=oblique', 'orientation must be one of axial, coronal, sagittal'],
    ['fov=0', 'fov must be greater than 0'],
  ])('answers 400 and queues nothing for %s', async (query, message) => {
    const response = await post(query)
    expect(response.status).toBe(400)
    expect(((await response.json()) as { error: string }).error).toContain(message)
    expect(requests).toEqual([])
  })
})
