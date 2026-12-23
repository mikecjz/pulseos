/** Scroll each plane independently. Drag an in-plane edge to resize the centred FOV. */
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { SLICE_ORIENTATIONS, type SliceOrientation } from '@pulseos/sim-protocol'
import { num, type Palette } from './draw.ts'
import {
  AXIS_ENDS, AXIS_NAMES, dragFov, dragWindow, hitRegion, inside, paneLayout, planeOf, stepNormal, toPixel,
  voxelCentre, voxelIndex, windowed, type Handle, type PaneLayout, type Point3, type Region, type Volume,
} from './ortho.ts'
import type { SliceGuides } from './store.ts'
import { useZoom } from './useZoom.ts'
import styles from './panel.module.css'

/** The fixed zero plane for each axis takes its pane colour. */
export const PANE_COLOURS: Record<SliceOrientation, string> = { axial: '#e5484d', sagittal: '#e2b714', coronal: '#30a46c' }
/** Pane order in the grid: axial top left, sagittal top right, coronal bottom left; the info pane fills the last cell. */
const PANES: SliceOrientation[] = ['axial', 'sagittal', 'coronal']

export interface Plan {
  orientation: SliceOrientation
  region: Region
  positions: number[]
  onPosition(mm: number): void
  onFov(side: number): void
}

export interface OrthoProps {
  volume: Volume
  palette: Palette
  /** Centre of the prescribed group or the active result slice, independent of the displayed planes. */
  centre: Point3
  guides: SliceGuides
  onGuides(guides: SliceGuides): void
  planes: Point3
  onPlanes(planes: Point3): void
  window: [number, number]
  onWindow(window: [number, number]): void
  /** Value range of the volume, for the window/level drag speed. */
  range: [number, number]
  plan?: Plan | undefined
  /** Accessible name of the whole view. */
  label: string
  /** Format window limits. */
  valueText?: (value: number) => string
  /** Extra content of the info pane, below the window controls. */
  info?: ReactNode
}

function useSize<T extends HTMLElement>(): [React.RefObject<T>, { width: number; height: number }] {
  const ref = useRef<T>(null)
  const [size, setSize] = useState({ width: 0, height: 0 })
  useLayoutEffect(() => {
    const element = ref.current
    if (element === null) return
    const observer = new ResizeObserver(([entry]) => {
      const box = entry!.contentRect
      setSize(s => (s.width === box.width && s.height === box.height ? s : { width: Math.floor(box.width), height: Math.floor(box.height) }))
    })
    observer.observe(element)
    return () => { observer.disconnect() }
  }, [])
  return [ref, size]
}

const signed = (mm: number) => `${mm > 0 ? '+' : ''}${num(Math.round(mm * 10) / 10)}`

export function OrthoView({ volume, palette, centre, guides, onGuides, planes, onPlanes, window, onWindow, range, plan, label, valueText = num, info }: OrthoProps) {
  const [maximized, setMaximized] = useState<SliceOrientation | null>(null)
  const shown = maximized === null ? PANES : [maximized]
  return (
    <div className={`${styles.ortho} ${maximized === null ? '' : styles.orthoSingle}`} role="group" aria-label={label} data-pulseos-sim-ortho="">
      <div className={styles.guides} role="group" aria-label="Slice guides">
        <label title="Fixed axes through the phantom origin (0 mm)">
          <input type="checkbox" checked={guides.lines} onChange={e => { onGuides({ ...guides, lines: e.target.checked }) }} />
          Reference lines (0 mm)
        </label>
        <label title={plan ? 'Drag the target in a side view to position the planned slice' : 'Mark the center of the selected slice'}>
          <input type="checkbox" checked={guides.centre} onChange={e => { onGuides({ ...guides, centre: e.target.checked }) }} />
          Slice center
        </label>
        {guides.centre && <span className={styles.mono}>x {signed(centre[0])} · y {signed(centre[1])} · z {signed(centre[2])} mm</span>}
      </div>
      {shown.map(orientation => (
        <Pane centre={centre} guides={guides} key={orientation} orientation={orientation} volume={volume} palette={palette} planes={planes} onPlanes={onPlanes}
          window={window} onWindow={onWindow} range={range} plan={plan}
          maximized={maximized === orientation} onToggle={() => { setMaximized(m => (m === orientation ? null : orientation)) }} />
      ))}
      {maximized === null && (
        <div className={styles.orthoInfo}>
          <div className={`${styles.mono} ${styles.muted}`}>
            window {valueText(window[0])} – {valueText(window[1])}
            <button type="button" className={styles.linkButton} onClick={() => { onWindow(range) }}>reset</button>
          </div>
          {info}
          <div className={styles.hint}>
            Scroll to change slices in one pane · Ctrl/⌘ + scroll to zoom · right-drag for window/level · Shift-drag to pan · double-click a title to enlarge
            {plan === undefined ? '' : ' · drag a handle to resize the centered FOV'}
            {plan && guides.centre && ' · drag the white target in a side view to position the slice'}
          </div>
        </div>
      )}
    </div>
  )
}

type Drag =
  | { kind: 'pan'; x: number; y: number }
  | { kind: 'window'; x: number; y: number; start: [number, number] }
  | { kind: 'slice'; x: number; y: number; start: number }
  | { kind: 'region'; x: number; y: number; handle: Handle; start: Region }

const CURSORS: Record<string, string> = { left: 'ew-resize', right: 'ew-resize', top: 'ns-resize', bottom: 'ns-resize', 'left,top': 'nwse-resize', 'bottom,right': 'nwse-resize', 'right,top': 'nesw-resize', 'bottom,left': 'nesw-resize' }
const cursorOf = (handle: Handle | undefined) => (handle === undefined ? 'default' : CURSORS[Object.keys(handle).toSorted().join(',')] ?? 'default')

function pixelOf(event: React.PointerEvent): { x: number; y: number } {
  const rect = event.currentTarget.getBoundingClientRect()
  return { x: event.clientX - rect.left, y: event.clientY - rect.top }
}

/** Project both guides through the same pan and zoom as the image. Keep the target hollow and fixed in screen pixels. */
function Guides({ layout, centre, guides }: Pick<OrthoProps, 'centre' | 'guides'> & { layout: PaneLayout }) {
  const { inPlane: [u, v] } = SLICE_ORIENTATIONS[layout.orientation]
  const at = toPixel(layout, [0, 0])
  const target = toPixel(layout, [centre[u], centre[v]])
  const colour = (axis: number) => PANE_COLOURS[PANES.find(o => SLICE_ORIENTATIONS[o].normal === axis)!]
  const reticle = 'M-6 0a6 6 0 1 0 12 0a6 6 0 1 0 -12 0 M-11 0h8 M3 0h8 M0 -11v8 M0 3v8'
  return (
    <svg className={styles.guideOverlay} width="100%" height="100%" aria-hidden="true" fill="none">
      {guides.lines && (
        <g opacity="0.85">
          {layout.uRange[0] <= 0 && layout.uRange[1] >= 0 && <line x1={at.x} x2={at.x} y1={layout.y0} y2={layout.y0 + layout.height} stroke={colour(u)} />}
          {layout.vRange[0] <= 0 && layout.vRange[1] >= 0 && <line y1={at.y} y2={at.y} x1={layout.x0} x2={layout.x0 + layout.width} stroke={colour(v)} />}
        </g>
      )}
      {guides.centre && (
        <g transform={`translate(${target.x} ${target.y})`} strokeLinecap="round" data-pulseos-sim-centre="">
          <path d={reticle} stroke="#000" strokeWidth="3" opacity="0.85" />
          <path d={reticle} stroke="#fff" strokeWidth="1.5" />
        </g>
      )}
    </svg>
  )
}

interface PaneProps extends Pick<OrthoProps, 'centre' | 'guides' | 'volume' | 'palette' | 'planes' | 'onPlanes' | 'window' | 'onWindow' | 'range' | 'plan'> {
  orientation: SliceOrientation
  maximized: boolean
  onToggle(): void
}

function Pane({ orientation, volume, palette, centre, guides, planes, onPlanes, window, onWindow, range, plan, maximized, onToggle }: PaneProps) {
  const [box, size] = useSize<HTMLDivElement>()
  const canvas = useRef<HTMLCanvasElement>(null)
  const drag = useRef<Drag | null>(null)
  const { zoom, pan, setPan, scale, reset } = useZoom(canvas, direction => { onPlanes(stepNormal(volume, orientation, planes, direction)) })
  const [hover, setHover] = useState<string>('default')
  const { normal, inPlane: [u, v] } = SLICE_ORIENTATIONS[orientation]
  const layout: PaneLayout | null = size.width > 0 && size.height > 0 ? paneLayout(volume, orientation, size, zoom) : null
  if (layout !== null) {
    layout.x0 += pan.x
    layout.y0 += pan.y
  }
  const index = voxelIndex(volume, normal, planes[normal])
  const within = inside(volume, normal, planes[normal])
  const displayed = within ? voxelCentre(volume, normal, index) : planes[normal]
  // Only side views show the slice-selection axis. Use the same projection as the white target.
  const sliceAxis = plan === undefined ? undefined : SLICE_ORIENTATIONS[plan.orientation].normal
  const hitsCentre = (pixel: { x: number; y: number }) => {
    if (!layout || !guides.centre || sliceAxis === undefined || sliceAxis === normal) return false
    const target = toPixel(layout, [centre[u], centre[v]])
    return Math.hypot(pixel.x - target.x, pixel.y - target.y) <= 10
  }
  useEffect(() => {
    const element = canvas.current
    if (element === null || layout === null) return
    const dpr = globalThis.devicePixelRatio || 1
    if (element.width !== Math.round(size.width * dpr) || element.height !== Math.round(size.height * dpr)) {
      element.width = Math.round(size.width * dpr)
      element.height = Math.round(size.height * dpr)
      element.style.width = `${size.width}px`
      element.style.height = `${size.height}px`
    }
    const g = element.getContext('2d')
    if (g === null) return
    g.setTransform(dpr, 0, 0, dpr, 0, 0)
    g.fillStyle = '#000'
    g.fillRect(0, 0, size.width, size.height)
    const plane = planeOf(volume, orientation, planes)
    const bitmap = document.createElement('canvas')
    bitmap.width = plane.width
    bitmap.height = plane.height
    bitmap.getContext('2d')!.putImageData(new ImageData(windowed(plane.values, window), plane.width, plane.height), 0, 0)
    g.imageSmoothingEnabled = false
    const sampled = volume.planes
    if (!sampled || sampled.axis === normal) {
      g.drawImage(bitmap, layout.x0, layout.y0, layout.width, layout.height)
    } else {
      // Draw each strip up to its neighbours' midpoints, matching nearestPlane even for uneven spacing.
      const positions = sampled.positions
      const horizontal = sampled.axis === u
      const [lo, hi] = horizontal ? layout.uRange : layout.vRange
      let start = lo
      positions.forEach((mm, i) => {
        const end = i + 1 === positions.length ? hi : (mm + positions[i + 1]!) / 2
        const length = (end - start) * layout.scale
        if (horizontal) g.drawImage(bitmap, i, 0, 1, plane.height, layout.x0 + (start - lo) * layout.scale, layout.y0, length, layout.height)
        else g.drawImage(bitmap, 0, positions.length - i - 1, plane.width, 1, layout.x0, layout.y0 + (hi - end) * layout.scale, layout.width, length)
        start = end
      })
    }

    // The planned region and its slices.
    if (plan !== undefined) {
      const region = plan.region
      const a = toPixel(layout, [region.min[u], region.max[v]])
      const b = toPixel(layout, [region.max[u], region.min[v]])
      const crosses = displayed >= region.min[normal] && displayed <= region.max[normal]
      const pNormal = SLICE_ORIENTATIONS[plan.orientation].normal
      g.strokeStyle = palette.accent
      g.lineWidth = 1.5
      g.setLineDash(crosses ? [] : [5, 4])
      g.globalAlpha = crosses ? 1 : 0.6
      g.strokeRect(a.x, a.y, b.x - a.x, b.y - a.y)
      g.setLineDash([])
      if (pNormal === u || pNormal === v) {
        // The slices are seen edge-on: one line per slab centre.
        g.lineWidth = 1
        g.globalAlpha = 0.75
        for (const position of plan.positions) {
          g.beginPath()
          if (pNormal === u) {
            const x = toPixel(layout, [position, 0]).x
            g.moveTo(x, a.y)
            g.lineTo(x, b.y)
          } else {
            const y = toPixel(layout, [0, position]).y
            g.moveTo(a.x, y)
            g.lineTo(b.x, y)
          }
          g.stroke()
        }
      }
      g.globalAlpha = 1
      g.fillStyle = palette.accent
      // Side views have only two active handles, at the ends of the in-plane dimension.
      const midX = (a.x + b.x) / 2
      const midY = (a.y + b.y) / 2
      const handles = pNormal === u ? [{ x: midX, y: a.y }, { x: midX, y: b.y }]
        : pNormal === v ? [{ x: a.x, y: midY }, { x: b.x, y: midY }]
          : [a, b, { x: a.x, y: b.y }, { x: b.x, y: a.y }]
      for (const h of handles) g.fillRect(h.x - 3, h.y - 3, 6, 6)
    }

    // Orientation letters at the edges.
    g.font = '11px ui-monospace, monospace'
    g.fillStyle = palette.muted
    g.textAlign = 'left'
    g.fillText(AXIS_ENDS[u][0], 4, size.height / 2 + 4)
    g.textAlign = 'right'
    g.fillText(AXIS_ENDS[u][1], size.width - 4, size.height / 2 + 4)
    g.textAlign = 'center'
    g.fillText(AXIS_ENDS[v][1], size.width / 2, 12)
    g.fillText(AXIS_ENDS[v][0], size.width / 2, size.height - 4)
  }, [volume, orientation, planes, displayed, window, plan, palette, size.width, size.height, layout?.scale, pan, u, v, normal])

  return (
    <div className={styles.orthoPane} style={{ borderColor: PANE_COLOURS[orientation] }} data-pulseos-sim-pane={orientation}>
      <div className={styles.orthoTitle} onDoubleClick={onToggle} title="Double-click to enlarge or restore">
        <span style={{ color: PANE_COLOURS[orientation] }}>■</span> {orientation}
        <span className={styles.muted}>
          {AXIS_NAMES[normal]} {within ? `${index + 1}/${volume.dims[normal]} · ${signed(displayed)} mm` : `outside (${signed(displayed)} mm)`}
        </span>
        <span className={styles.spacer} />
        <span className={styles.paneZoom} onDoubleClick={(e) => { e.stopPropagation() }}>
          <button type="button" className={styles.iconButton} disabled={zoom === 1} aria-label={`Zoom out ${orientation}`}
            onClick={() => { scale(0.5) }}>−</button>
          <button type="button" className={styles.iconButton} aria-label={`Fit ${orientation}`} title="Fit and centre"
            onClick={reset}>{Number(zoom.toFixed(2))}×</button>
          <button type="button" className={styles.iconButton} disabled={zoom >= 8} aria-label={`Zoom in ${orientation}`}
            onClick={() => { scale(2) }}>+</button>
        </span>
        <button type="button" className={styles.iconButton} aria-label={maximized ? `Restore the ${orientation} pane` : `Enlarge the ${orientation} pane`} onClick={onToggle}>{maximized ? '⊟' : '⊞'}</button>
      </div>
      <div className={styles.orthoCanvas} ref={box}>
        <canvas
          ref={canvas} role="img" aria-label={`${orientation} plane, ${AXIS_NAMES[normal]} ${signed(displayed)} mm`} style={{ cursor: hover }} title="Ctrl/⌘ + scroll to zoom · scroll through slices"
          onContextMenu={(e) => { e.preventDefault() }}
          onPointerDown={(e) => {
            if (layout === null) return
            const pixel = pixelOf(e)
            e.currentTarget.setPointerCapture(e.pointerId)
            if (e.button === 2) {
              drag.current = { kind: 'window', x: pixel.x, y: pixel.y, start: window }
              return
            }
            if (e.button === 1 || (e.button === 0 && e.shiftKey)) {
              e.preventDefault()
              drag.current = { kind: 'pan', x: pixel.x - pan.x, y: pixel.y - pan.y }
              return
            }
            if (e.button !== 0) return
            if (sliceAxis !== undefined && hitsCentre(pixel)) {
              drag.current = { kind: 'slice', ...pixel, start: centre[sliceAxis] }
              return
            }
            const handle = plan === undefined ? undefined : hitRegion(layout, plan.region, pixel, plan.orientation)
            if (plan !== undefined && handle !== undefined) {
              drag.current = { kind: 'region', x: pixel.x, y: pixel.y, handle, start: plan.region }
            }
          }}
          onPointerMove={(e) => {
            if (layout === null) return
            const pixel = pixelOf(e)
            const current = drag.current
            if (current === null) {
              if (hitsCentre(pixel)) setHover(sliceAxis === u ? 'ew-resize' : 'ns-resize')
              else setHover(cursorOf(plan === undefined ? undefined : hitRegion(layout, plan.region, pixel, plan.orientation)))
              return
            }
            if (current.kind === 'pan') setPan({ x: pixel.x - current.x, y: pixel.y - current.y })
            else if (current.kind === 'window') onWindow(dragWindow(current.start, range, pixel.x - current.x, pixel.y - current.y))
            else if (current.kind === 'slice') {
              if (!plan || sliceAxis === undefined || sliceAxis === normal || !guides.centre) return
              const delta = sliceAxis === u ? pixel.x - current.x : current.y - pixel.y
              const sliceIndex = voxelIndex(volume, sliceAxis, current.start + delta / layout.scale)
              const mm = voxelCentre(volume, sliceAxis, sliceIndex)
              if (mm !== centre[sliceAxis]) plan.onPosition(Number(mm.toFixed(3)))
            } else if (plan !== undefined) {
              const du = current.handle.left || current.handle.right ? (pixel.x - current.x) / layout.scale : 0
              const dv = current.handle.top || current.handle.bottom ? (current.y - pixel.y) / layout.scale : 0
              if (du || dv) plan.onFov(dragFov(current.start, orientation, current.handle, [du, dv]))
            }
          }}
          onPointerUp={(e) => {
            drag.current = null
            if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId)
          }}
          onPointerCancel={() => { drag.current = null }}
        />
        {layout && <Guides layout={layout} centre={centre} guides={guides} />}
      </div>
    </div>
  )
}
