import { useEffect, useRef, useState } from 'react'
import DOMPurify from 'dompurify'
import { markRangesInRoot, scrollToFirstMark } from '../lib/domHighlight'
import type { HighlightChunk } from '../api/article'

interface HtmlDivProps {
  htmlUrl: string
  highlights?: HighlightChunk[]
}

export function HtmlDivViewer({ htmlUrl, highlights = [] }: HtmlDivProps) {
  const containerRef = useRef<HTMLDivElement>(null)
  const cleanHtmlRef = useRef<string>('')
  const [ready, setReady] = useState(false)

  useEffect(() => {
    setReady(false)
    let cancelled = false
    fetch(htmlUrl, { credentials: 'include' })
      .then(r => r.text())
      .then(raw => {
        if (cancelled || !containerRef.current) return
        const clean = DOMPurify.sanitize(raw, {
          FORBID_TAGS: ['script', 'style', 'iframe'],
          FORBID_ATTR: ['onerror', 'onload', 'onclick'],
        })
        cleanHtmlRef.current = clean
        containerRef.current.innerHTML = clean
        setReady(true)
      })
      .catch(() => { if (!cancelled) setReady(true) })
    return () => { cancelled = true }
  }, [htmlUrl])

  useEffect(() => {
    if (!ready || !containerRef.current) return
    // Reset to clean HTML so re-renders don't stack multiple <mark> layers
    containerRef.current.innerHTML = cleanHtmlRef.current
    const snippets = highlights.map(h => h.snippet)
    markRangesInRoot(containerRef.current, snippets)
    scrollToFirstMark(containerRef.current)
  }, [highlights, ready])

  return (
    <div className="scroll">
      {!ready && <p className="busy note html-view">Loading</p>}
      <div
        ref={containerRef}
        className="html-view"
        style={ready ? undefined : { display: 'none' }}
      />
    </div>
  )
}

