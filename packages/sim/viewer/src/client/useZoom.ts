import { useEffect, useRef, useState, type RefObject } from 'react'

const fit = { zoom: 1, pan: { x: 0, y: 0 } }

export type SliceStep = ((direction: number) => void) | undefined

/** Use a native non-passive listener so scrolling a stack doesn't scroll the page as well. */
export function useSliceScroll(canvas: RefObject<HTMLCanvasElement | null>, step: SliceStep, zoom?: (event: WheelEvent) => void) {
  const handlers = useRef({ step, zoom })
  handlers.current = { step, zoom }
  useEffect(() => {
    const element = canvas.current
    if (element === null) return
    const wheel = (event: WheelEvent) => {
      if (!event.deltaY) return
      const { step: changeSlice, zoom: changeZoom } = handlers.current
      if (event.ctrlKey || event.metaKey) {
        if (!changeZoom) return
        event.preventDefault()
        changeZoom(event)
      } else if (changeSlice) {
        event.preventDefault()
        changeSlice(event.deltaY > 0 ? -1 : 1)
      }
    }
    element.addEventListener('wheel', wheel, { passive: false })
    return () => { element.removeEventListener('wheel', wheel) }
  }, [canvas])
}

/** Zoom about the pointer, keeping ordinary wheel events available for slice navigation. */
export function useZoom(canvas: RefObject<HTMLCanvasElement | null>, step?: SliceStep) {
  const [view, setView] = useState(fit)
  useSliceScroll(canvas, step, event => {
    const rect = (event.currentTarget as HTMLCanvasElement).getBoundingClientRect()
    const x = event.clientX - rect.left - rect.width / 2
    const y = event.clientY - rect.top - rect.height / 2
    const pixels = event.deltaY * (event.deltaMode === 0 ? 1 : event.deltaMode === 1 ? 32 : rect.height)
    const factor = 2 ** Math.max(-1, Math.min(1, -pixels / 100))
    setView(previous => {
      const zoom = Math.max(1, Math.min(8, previous.zoom * factor))
      if (zoom === 1) return fit
      const ratio = zoom / previous.zoom
      return { zoom, pan: { x: x + (previous.pan.x - x) * ratio, y: y + (previous.pan.y - y) * ratio } }
    })
  })
  const scale = (factor: number) => {
    const zoom = Math.max(1, Math.min(8, view.zoom * factor))
    const ratio = zoom / view.zoom
    setView(zoom === 1 ? fit : { zoom, pan: { x: view.pan.x * ratio, y: view.pan.y * ratio } })
  }
  return { ...view, scale, reset: () => { setView(fit) }, setPan: (pan: typeof fit.pan) => { setView({ ...view, pan }) } }
}
