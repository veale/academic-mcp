import type { HighlightChunk } from '../api/article'

interface Props {
  chunks: HighlightChunk[]
  totalChars: number
  totalPages?: number
  viewerType: 'pdf' | 'html' | 'txt'
  onJump: (chunk: HighlightChunk) => void
}

// A strip down the right-hand side marking where the matches fall in the
// document. Each mark spans the passage's real extent; the darker the mark,
// the stronger the match relative to the best one.
export function HighlightRail({ chunks, totalChars, totalPages, viewerType, onJump }: Props) {
  if (chunks.length === 0) return null
  const scores = chunks.map((c) => c.score)
  const minScore = Math.min(...scores)
  const scoreRange = Math.max(1e-6, Math.max(...scores) - minScore)

  const span = (chunk: HighlightChunk): { top: number; height: number } => {
    if (viewerType === 'pdf' && totalPages && chunk.page_rects.length > 0) {
      const first = Math.min(...chunk.page_rects.map((p) => p.page))
      const last = Math.max(...chunk.page_rects.map((p) => p.page))
      return { top: (first / totalPages) * 100, height: Math.max(0.6, ((last - first + 1) / totalPages) * 100) }
    }
    if (totalChars > 0) {
      return {
        top: (chunk.char_start / totalChars) * 100,
        height: Math.max(0.6, ((chunk.char_end - chunk.char_start) / totalChars) * 100),
      }
    }
    return { top: 0, height: 0.6 }
  }

  return (
    <div className="rail" title="Where the matches are; darker is stronger. Click to go there.">
      {chunks.map((chunk, i) => {
        const { top, height } = span(chunk)
        const norm = (chunk.score - minScore) / scoreRange
        return (
          <button
            key={i}
            type="button"
            onClick={() => onJump(chunk)}
            title={`${chunk.match_type === 'semantic' ? 'Match by meaning' : 'Match by words'}, ${(chunk.score * 100).toFixed(0)}%: ${chunk.snippet.slice(0, 120)}`}
            style={{ top: `${top}%`, height: `${height}%`, opacity: 0.25 + 0.75 * norm }}
          />
        )
      })}
    </div>
  )
}
