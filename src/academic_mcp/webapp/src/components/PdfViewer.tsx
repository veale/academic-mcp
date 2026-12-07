import { useEffect, useState, type FormEvent } from 'react'
import { Viewer, Worker, SpecialZoomLevel } from '@react-pdf-viewer/core'
import { highlightPlugin, Trigger } from '@react-pdf-viewer/highlight'
import { pageNavigationPlugin } from '@react-pdf-viewer/page-navigation'
import { zoomPlugin } from '@react-pdf-viewer/zoom'
import type { RenderHighlightsProps, HighlightArea } from '@react-pdf-viewer/highlight'
import '@react-pdf-viewer/core/lib/styles/index.css'
import type { HighlightChunk } from '../api/article'

// pdfjs-dist worker bundled locally
const WORKER_URL = new URL('pdfjs-dist/build/pdf.worker.min.js', import.meta.url).toString()

/** A request to show a page; `n` changes on every request so repeats still jump. */
export interface PageJump {
  page: number
  n: number
}

interface Props {
  url: string
  highlights: HighlightChunk[]
  pageDimensions: Record<number, [number, number]>
  jump?: PageJump | null
  onPageChange?: (page: number) => void
  onPages?: (count: number) => void
}

function chunksToAreas(highlights: HighlightChunk[], pageDimensions: Record<number, [number, number]>): HighlightArea[] {
  const areas: HighlightArea[] = []
  for (const chunk of highlights) {
    for (const pr of chunk.page_rects) {
      const dims = pageDimensions[pr.page]
      if (!dims) continue
      const [pdfW, pdfH] = dims
      for (const rect of pr.rects) {
        areas.push({
          pageIndex: pr.page,
          left: (rect.x0 / pdfW) * 100,
          top: (rect.y0 / pdfH) * 100,
          width: ((rect.x1 - rect.x0) / pdfW) * 100,
          height: ((rect.y1 - rect.y0) / pdfH) * 100,
        })
      }
    }
  }
  return areas
}

export function PdfViewer({ url, highlights, pageDimensions, jump, onPageChange, onPages }: Props) {
  const [page, setPage] = useState(0)
  const [pages, setPages] = useState(0)
  const [scale, setScale] = useState(1)
  const [pageInput, setPageInput] = useState('1')

  const highlightAreas = chunksToAreas(highlights, pageDimensions)
  // Matches are shown inverted, white on black, like a selection.
  const renderHighlights = (props: RenderHighlightsProps) => (
    <div style={{ pointerEvents: 'none' }}>
      {highlightAreas
        .filter((area) => area.pageIndex === props.pageIndex)
        .map((area, idx) => (
          <div
            key={idx}
            style={{
              ...props.getCssProperties(area, props.rotation),
              background: '#fff',
              mixBlendMode: 'difference',
              pointerEvents: 'none',
            }}
          />
        ))}
    </div>
  )

  const highlight = highlightPlugin({ trigger: Trigger.None, renderHighlights })
  const nav = pageNavigationPlugin()
  const zoom = zoomPlugin()
  const { jumpToPage } = nav

  useEffect(() => {
    if (jump && pages > 0) jumpToPage(Math.min(Math.max(0, jump.page), pages - 1))
    // Jump once per request, after the document has loaded.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jump?.n, pages])

  useEffect(() => setPageInput(String(page + 1)), [page])

  function goTo(e: FormEvent) {
    e.preventDefault()
    const n = parseInt(pageInput, 10)
    if (Number.isFinite(n)) jumpToPage(Math.min(Math.max(1, n), pages || 1) - 1)
  }

  return (
    <Worker workerUrl={WORKER_URL}>
      <div style={{ height: '100%', display: 'flex', flexDirection: 'column' }}>
        <form className="pdf-toolbar" onSubmit={goTo}>
          <button type="button" title="First page" onClick={() => jumpToPage(0)} disabled={page <= 0}>
            |&lt;
          </button>
          <button type="button" title="Previous page" onClick={() => nav.jumpToPreviousPage()} disabled={page <= 0}>
            &lt;
          </button>
          <label>
            Page <input type="number" min={1} max={pages || undefined} value={pageInput} onChange={(e) => setPageInput(e.target.value)} /> of{' '}
            {pages || '…'}
          </label>
          <button type="submit">Go</button>
          <button type="button" title="Next page" onClick={() => nav.jumpToNextPage()} disabled={pages > 0 && page >= pages - 1}>
            &gt;
          </button>
          <button type="button" title="Last page" onClick={() => jumpToPage(Math.max(0, pages - 1))} disabled={pages > 0 && page >= pages - 1}>
            &gt;|
          </button>
          <span>
            Zoom:{' '}
            <button type="button" onClick={() => zoom.zoomTo(Math.max(0.3, scale - 0.15))}>
              −
            </button>{' '}
            <span className="nowrap">{Math.round(scale * 100)}%</span>{' '}
            <button type="button" onClick={() => zoom.zoomTo(Math.min(4, scale + 0.15))}>
              +
            </button>{' '}
            <button type="button" onClick={() => zoom.zoomTo(SpecialZoomLevel.PageWidth)}>
              Width
            </button>{' '}
            <button type="button" onClick={() => zoom.zoomTo(SpecialZoomLevel.PageFit)}>
              Page
            </button>
          </span>
          <a href={url} target="_blank" rel="noreferrer">
            Open the PDF on its own
          </a>
        </form>
        <div style={{ flex: '1 1 auto', minHeight: 0 }}>
          <Viewer
            fileUrl={url}
            plugins={[highlight, nav, zoom]}
            defaultScale={SpecialZoomLevel.PageWidth}
            onDocumentLoad={(e) => {
              setPages(e.doc.numPages)
              onPages?.(e.doc.numPages)
            }}
            onZoom={(e) => setScale(e.scale)}
            onPageChange={(e) => {
              setPage(e.currentPage)
              onPageChange?.(e.currentPage)
            }}
          />
        </div>
      </div>
    </Worker>
  )
}
