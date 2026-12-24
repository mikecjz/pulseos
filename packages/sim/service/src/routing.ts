/** Read Pulseq acquisition metadata without inferring contrast from a file or sequence name. */
export function sequenceTags(text: string) {
  const fields = new Map<string, string>()
  let active = false
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.replace(/#.*/, '').trim()
    if (line.startsWith('[')) {
      if (active) break
      active = line.toUpperCase() === '[DEFINITIONS]'
    } else if (active) {
      const pair = /^(\S+)\s+(.+)$/.exec(line)
      if (pair) fields.set(pair[1]!.toLowerCase(), pair[2]!)
    }
  }
  const tags = new Set(['pulseostags', 'tags', 'trajectory', 'dimension', 'contrast']
    .flatMap(key => (fields.get(key) ?? '').toLowerCase().replace(/[-_]/g, '').split(/[\s,;]+/)))
  const contrasts = (['normal', 'cest', 'dwi'] as const).filter(name => tags.has(name))
  const bValues = fields.get('bvalues_s_mm2')?.split(/\s+/).map(Number)
  return {
    contrast: contrasts[0], conflict: contrasts.length > 1,
    offsets: fields.has('offsets_ppm'), bValues,
    volume: tags.has('3d'), nonCartesian: tags.has('noncartesian'),
  }
}
