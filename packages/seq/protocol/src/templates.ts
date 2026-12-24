/** A sequence template the viewer offers: a bundled recipe, built through the normal build path. */
export interface SequenceTemplate {
  /** Unique catalogue name, accepted by the build service. */
  name: string
  /** Bundled recipe behind a preset. Defaults to the catalogue name. */
  recipe?: string
  /** Starting values for this preset. Explicit build parameters take priority. */
  params?: Record<string, number>
  title: string
  description: string
  /** Where the recipe comes from: `pulseos`, or the pypulseq example it was vendored from. */
  origin: string
}
