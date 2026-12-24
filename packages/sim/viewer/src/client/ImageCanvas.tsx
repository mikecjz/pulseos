import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { fitAspect, imagePixels, type ImagePlane, type Palette } from './draw.ts'
import { dragWindow } from './ortho.ts'
import { useZoom } from './useZoom.ts'
import styles from './panel.module.css'

export function useSize<T extends HTMLElement>(): [React.RefObject<T>, { width: number; height: number }] {
  const ref = useRef<T>(null)
  const [size, setSize] = useState({ width: 0, height: 0 })
  useLayoutEffect(() => {
    const element = ref.current
    if (element === null) return
    const observer = new ResizeObserver(([entry]) => {
      const box = entry!.contentRect
      setSize(s => (s.width === box.width && s.height === box.height ? s : { width: box.width, height: box.height }))
    })
    observer.observe(element)
    return () => { observer.disconnect() }
  }, [])
  return [ref, size]
}

export function prepareCanvas(canvas: HTMLCanvasElement, width: number, height: number): CanvasRenderingContext2D | null {
  const dpr = window.devicePixelRatio || 1
  if (canvas.width !== Math.round(width * dpr) || canvas.height !== Math.round(height * dpr)) {
    canvas.width = Math.round(width * dpr)
    canvas.height = Math.round(height * dpr)
    canvas.style.width = `${width}px`
    canvas.style.height = `${height}px`
  }
  const g = canvas.getContext('2d')
  g?.setTransform(dpr, 0, 0, dpr, 0, 0)
  return g
}

/** Single-plane display shared by image, k-space and DWI. The parent keys it by windowing context. */
export function ImageCanvas({ array, aspect, label, palette }: {
  array: ImagePlane | undefined
  aspect: number
  label: string
  palette: Palette
}) {
  const [box, size] = useSize<HTMLDivElement>()
  const canvas = useRef<HTMLCanvasElement>(null)
  const { zoom, pan, setPan, reset } = useZoom(canvas)
  const { width, height } = fitAspect({ width: size.width - 8, height: size.height - 8 }, aspect)
  const [window, setWindow] = useState<[number, number]>([0, 1])
  const drag = useRef<{ x: number; y: number; start?: [number, number] } | null>(null)
  useEffect(() => {
    const element = canvas.current
    if (element === null || width === 0 || height === 0) return
    const g = prepareCanvas(element, width, height)
    if (g === null) return
    g.fillStyle = palette.bg
    g.fillRect(0, 0, width, height)
    if (array === undefined) return
    const bitmap = document.createElement('canvas')
    bitmap.width = array.cols
    bitmap.height = array.rows
    bitmap.getContext('2d')!.putImageData(new ImageData(imagePixels(array, window) as Uint8ClampedArray<ArrayBuffer>, array.cols, array.rows), 0, 0)
    g.imageSmoothingEnabled = false
    const w = width * zoom
    const h = height * zoom
    g.drawImage(bitmap, (width - w) / 2 + pan.x, (height - h) / 2 + pan.y, w, h)
  }, [array, width, height, palette, window, zoom, pan])
  return (
    <div className={styles.canvasBox} ref={box}>
      <canvas ref={canvas} role="img" aria-label={label} data-loaded={array === undefined ? 'false' : 'true'}
        title={`${label}. Right-drag for window/level · Ctrl/⌘ + scroll to zoom · Shift-drag to pan`}
        onContextMenu={e => { e.preventDefault() }}
        onPointerDown={e => {
          if (e.shiftKey && e.button === 0) {
            e.currentTarget.setPointerCapture(e.pointerId)
            drag.current = { x: e.clientX - pan.x, y: e.clientY - pan.y }
            return
          }
          if (e.button !== 2) return
          e.currentTarget.setPointerCapture(e.pointerId)
          drag.current = { x: e.clientX, y: e.clientY, start: window }
        }}
        onPointerMove={e => {
          const d = drag.current
          if (!d) return
          if (!d.start) setPan({ x: e.clientX - d.x, y: e.clientY - d.y })
          else setWindow(dragWindow(d.start, [0, 1], e.clientX - d.x, e.clientY - d.y))
        }}
        onLostPointerCapture={() => { drag.current = null }}
      />
      {(zoom !== 1 || pan.x !== 0 || pan.y !== 0) && (
        <button type="button" className={styles.fitImage} onClick={reset}>Fit · {Number(zoom.toFixed(2))}×</button>
      )}
      {(window[0] !== 0 || window[1] !== 1) && (
        <button type="button" className={styles.resetWindow} onClick={() => { setWindow([0, 1]) }}>Reset window</button>
      )}
      {array === undefined && <span className={styles.overlay}><span className={styles.spinner} /></span>}
    </div>
  )
}
