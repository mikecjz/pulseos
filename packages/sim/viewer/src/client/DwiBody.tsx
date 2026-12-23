import { useMemo, useState, useSyncExternalStore } from 'react'
import type { DwiRunRecord } from '@pulseos/sim-protocol'
import { num, percentile, sliceOf, type ImagePlane, type Palette } from './draw.ts'
import { ImageCanvas } from './ImageCanvas.tsx'
import type { SimStore, SimView } from './store.ts'
import styles from './panel.module.css'

const TRACE_KINDS = [['trace', 'total'], ['infov', 'in-FOV only'], ['truth', 'truth']] as const
const ADC_KINDS = ['total', 'in-FOV only', 'truth'] as const

/** A DWI run: trace or ADC maps, the image of one (b, direction) by source, the alias, and the metrics table. */
export function DwiBody({ run, store, palette, view, phase }: { phase: boolean; run: DwiRunRecord; store: SimStore; palette: Palette; view: SimView }) {
  useSyncExternalStore(store.subscribe, () => store.getSnapshot().loaded, () => 0)
  const d = run.dwi
  const [b, setB] = useState(d.bValues.length - 1)
  const [group, setGroup] = useState(d.groups.length - 1)
  const [source, setSource] = useState(-1)
  const [trace, setTrace] = useState<(typeof TRACE_KINDS)[number][0]>('trace')
  const [adcKind, setAdcKind] = useState(0)
  const hasAdc = d.bValues.length > 1
  const part = view === 'adc' ? 'adc' : view === 'groups' ? (source < 0 ? 'dwi' : 'sources') : view === 'alias' ? 'trace' : trace
  const main = hasAdc || view !== 'adc' ? store.loadedPart(run.resultKey, part) : undefined
  const infov = view === 'alias' ? store.loadedPart(run.resultKey, 'infov') : undefined
  const truth = view === 'alias' || view === 'trace' ? store.loadedPart(run.resultKey, 'truth') : undefined
  const image = useMemo((): ImagePlane | undefined => {
    if (!main) return undefined
    if (view === 'groups') {
      const index = source < 0 ? group : group * d.sources.length + source
      return { ...sliceOf(main, index), mode: phase ? 'phase' : 'magnitude' }
    }
    if (view === 'adc') return { ...sliceOf(main, adcKind, false), mode: 'scalar', range: [0, 3] }
    // Compare all traces and the amplified residual at the same brightness.
    if (!truth) return undefined
    const top = percentile(sliceOf(truth, b, false).data, 0.995)
    const plane = sliceOf(main, b, false)
    if (view === 'alias') {
      if (!infov) return undefined
      const ref = sliceOf(infov, b, false).data
      plane.data = plane.data.map((v, i) => 10 * Math.abs(v - ref[i]!))
    }
    return { ...plane, mode: 'scalar', range: [0, top] }
  }, [main, infov, truth, view, b, group, source, adcKind, d.sources.length, phase])
  const label = view === 'adc' ? `ADC (${ADC_KINDS[adcKind]}), 10⁻³ mm²/s`
    : view === 'groups' ? `${phase ? 'Phase' : 'Magnitude'}, b ${num(d.groups[group]?.b ?? 0)} direction ${d.groups[group]?.dir ?? 0} (${(d.groups[group]?.direction ?? []).map(v => num(v)).join(', ')}), ${source < 0 ? 'all sources' : d.sources[source]}`
      : view === 'alias' ? `|total − in-FOV only| × 10, b ${num(d.bValues[b]!)} trace` : `b ${num(d.bValues[b]!)} trace (${TRACE_KINDS.find(([id]) => id === trace)![1]})`
  return (
    <>
      <div className={styles.mapControls}>
        {(view === 'trace' || view === 'alias') && (
          <label className={styles.chipBox}>
            b
            <select className={styles.select} aria-label="b-value" value={b} onChange={(e) => { setB(Number(e.target.value)) }}>
              {d.bValues.map((v, i) => <option key={v} value={i}>{num(v)} s/mm²</option>)}
            </select>
          </label>
        )}
        {view === 'trace' && (
          <span className={styles.segmented} aria-label="Trace image">
            {TRACE_KINDS.map(([id, text]) => <button key={id} type="button" aria-pressed={trace === id} className={trace === id ? styles.on : ''} onClick={() => { setTrace(id) }}>{text}</button>)}
          </span>
        )}
        {view === 'adc' && hasAdc && (
          <span className={styles.segmented} aria-label="ADC map">
            {ADC_KINDS.map((text, i) => <button key={text} type="button" aria-pressed={adcKind === i} className={adcKind === i ? styles.on : ''} onClick={() => { setAdcKind(i) }}>{text}</button>)}
          </span>
        )}
        {view === 'adc' && hasAdc && <span className={styles.muted}>0–3 × 10⁻³ mm²/s</span>}
        {view === 'groups' && (
          <>
            <label className={styles.chipBox}>
              b / direction
              <select className={styles.select} aria-label="b and direction" value={group} onChange={(e) => { setGroup(Number(e.target.value)) }}>
                {d.groups.map((g, i) => <option key={`${g.b}/${g.dir}`} value={i}>b {num(g.b)} · dir {g.dir} ({g.direction.map(v => num(v)).join(', ')})</option>)}
              </select>
            </label>
            <label className={styles.chipBox}>
              source
              <select className={styles.select} aria-label="Source" value={source} onChange={(e) => { setSource(Number(e.target.value)) }}>
                <option value={-1}>all (the acquired image)</option>
                {d.sources.map((name, i) => <option key={name} value={i}>{name}</option>)}
              </select>
            </label>
          </>
        )}
      </div>
      {view === 'adc' && !hasAdc
        ? <div className={styles.muted}>ADC needs two or more b-values; this run simulated b = {d.bValues.map(v => num(v)).join(', ')}.</div>
        : <ImageCanvas key={label} array={image} aspect={1} palette={palette} label={`${label}, r${run.rev}, ${run.phantom}`} />}
      <div className={styles.mapControls}>
        <span className={styles.muted}>b-values of the sequence: {d.allBValues.map(v => num(v)).join(', ')}; simulated: {d.bValues.map(v => num(v)).join(', ')}</span>
        {d.bValues.length < d.allBValues.length && (
          <button type="button" className={styles.plain} title="Simulate this revision, phantom and engine again with every b-value of the sequence"
            onClick={() => { void store.simulate({ rev: run.rev, engine: run.engine, phantom: run.phantom, params: null, settingsFrom: run.id, bValues: d.allBValues.join(',') }) }}>
            Simulate all b-values
          </button>
        )}
      </div>
      <DwiMetrics run={run} />
    </>
  )
}

function DwiMetrics({ run }: { run: DwiRunRecord }) {
  const rows = run.dwi.metrics
  if (rows.length === 0) return null
  const hasAdc = rows.some(m => m.adcTotal !== undefined)
  return (
    <div className={styles.metrics}>
      <table className={styles.tissues} aria-label="DWI metrics per b and ROI">
        <thead>
          <tr><th scope="col">b</th><th scope="col">ROI</th><th scope="col" title="Trace NRMSE of the total image vs the in-FOV-only image over the FOV circle: the out-of-FOV aliasing">NRMSE</th><th scope="col" title="RMS of the out-of-FOV sources in the ROI, % of its in-FOV trace">alias</th><th scope="col" title="In-FOV trace and truth">Trace (truth)</th>{hasAdc && <th scope="col" title="1e-3 mm²/s">ADC total / in-FOV / truth</th>}</tr>
        </thead>
        <tbody>
          {rows.map(m => (
            <tr key={`${m.b}/${m.roi}`}>
              <td className={styles.mono}>{num(m.b)}</td>
              <th scope="row">{m.roi}</th>
              <td className={styles.mono}>{num(m.nrmseInFovPct)}%</td>
              <td className={styles.mono}>{m.aliasPct === null ? '–' : `${num(m.aliasPct)}%`}</td>
              <td className={styles.mono}>{num(m.traceInFov)} ({num(m.traceTruth)})</td>
              {hasAdc && <td className={styles.mono}>{m.adcTotal === undefined ? '–' : `${num(m.adcTotal)} / ${num(m.adcInFov!)} / ${num(m.adcTruth!)}`}</td>}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
