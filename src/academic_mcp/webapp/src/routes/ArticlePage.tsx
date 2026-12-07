import { useState, useEffect, useCallback, useMemo, useRef, type FormEvent, type ReactNode } from 'react'
import { Link, useNavigate, useSearch } from '@tanstack/react-router'
import { useQuery } from '@tanstack/react-query'
import {
  fetchArticleMeta,
  fetchArticleText,
  fetchHighlights,
  articlePdfUrl,
  articleHtmlUrl,
  type ArticleMeta,
  type HighlightChunk,
} from '../api/article'
import { PdfViewer, type PageJump } from '../components/PdfViewer'
import { HtmlDivViewer } from '../components/HtmlViewer'
import { TxtViewer } from '../components/TxtViewer'
import { SectionOutline } from '../components/SectionOutline'
import { HighlightRail } from '../components/HighlightRail'
import { NavBar, Shortcuts } from '../components/Layout'
import { ZoteroAction } from '../components/Bits'
import { useToast } from '../components/Toast'
import { openPdfUrl as zoteroOpenPdf, selectUrl as zoteroSelect } from '../lib/zoteroDeeplink'
import { resolveViewer, storeViewer, type ViewerType } from '../lib/viewerSelection'
import { workKey, type Work } from '../lib/works'
import type { ArticleParams } from '../router'

function useElapsed(running: boolean) {
  const [t0, setT0] = useState(0)
  const [, tick] = useState(0)
  useEffect(() => {
    if (!running) return
    setT0(performance.now())
    const id = setInterval(() => tick((n) => n + 1), 500)
    return () => clearInterval(id)
  }, [running])
  return running && t0 ? (performance.now() - t0) / 1000 : 0
}

function str(v: unknown): string | undefined {
  return typeof v === 'string' && v.trim() ? v : undefined
}

function describe(v: unknown): ReactNode {
  if (v == null) return ''
  if (typeof v === 'object') return <span className="mono">{JSON.stringify(v)}</span>
  return String(v)
}

/** Where the text came from, and anything the pipeline wants the reader to know. */
function Provenance({ meta, open }: { meta: ArticleMeta; open?: boolean }) {
  const wv = meta.metadata?.whole_volume as Record<string, unknown> | undefined
  const warnings = meta.content_warnings ?? []
  const identity = meta.identity ?? null
  const rejected = meta.rejected_sources ?? []
  return (
    <details open={open || warnings.length > 0 || !!wv}>
      <summary>
        Provenance: {meta.source || 'unknown source'}
        {meta.word_count > 0 && <>, {meta.word_count.toLocaleString()} words</>}
        {meta.section_count > 0 && <>, {meta.section_count} sections</>}
        {meta.truncated && <>, truncated</>}
        {warnings.length > 0 && <>, {warnings.length} warning{warnings.length === 1 ? '' : 's'}</>}
      </summary>
      {wv && (
        <p className="box">
          This is the <strong>whole book</strong>: the part asked for
          {str(wv.part_title) && <> (“{str(wv.part_title)}”{str(wv.part_pages) && <>, pages {str(wv.part_pages)}</>})</>} could not be
          fetched on its own. Use the contents or the find box to go to it.
        </p>
      )}
      {warnings.length > 0 && (
        <ul>
          {warnings.map((w, i) => (
            <li key={i}>{w}</li>
          ))}
        </ul>
      )}
      <table className="grid">
        <tbody>
          <tr>
            <th>Source</th>
            <td>{meta.source || 'not recorded'}</td>
          </tr>
          <tr>
            <th>Identifier</th>
            <td>{meta.doi}</td>
          </tr>
          <tr>
            <th>Sections</th>
            <td>
              {meta.section_count} ({meta.section_detection || 'none'})
            </td>
          </tr>
          {identity &&
            Object.entries(identity).map(([k, v]) => (
              <tr key={k}>
                <th>Identity: {k.replace(/_/g, ' ')}</th>
                <td>{describe(v)}</td>
              </tr>
            ))}
        </tbody>
      </table>
      {rejected.length > 0 && (
        <>
          <p>Rejected as the wrong document:</p>
          <ul>
            {rejected.map((r, i) => (
              <li key={i}>{Object.entries(r).map(([k, v]) => `${k}: ${typeof v === 'object' ? JSON.stringify(v) : v}`).join('; ')}</li>
            ))}
          </ul>
        </>
      )}
    </details>
  )
}

function Failure({ meta, params }: { meta: ArticleMeta; params: ArticleParams }) {
  const wv = meta.metadata?.whole_volume
  const acq = meta.browser_acquisition
  const work: Work | null = params.doi
    ? {
        key: workKey(params.doi, str(meta.metadata?.title) ?? params.doi, null),
        title: str(meta.metadata?.title) ?? params.doi,
        authors: [],
        year: null,
        venue: null,
        doi: params.doi,
        isbns: [],
        work_type: null,
        abstract: null,
        in_zotero: false,
        zotero_key: null,
        url: null,
        citations: null,
        fcr: null,
        retracted: false,
        open_access: false,
        found_in: [],
        passages: [],
        policy_citations: null,
        scite: null,
        reference_note: null,
        container_title: null,
        extra: [],
      }
    : null
  return (
    <div className="page">
      <p className="error">{meta.error ?? 'The full text could not be fetched.'}</p>
      {!wv && params.doi && (
        <p>
          The DOI was tried against every configured route. If it is a chapter whose book has a known ISBN, the whole
          book was tried as well.
        </p>
      )}
      {acq && (
        <p className="box">
          A browser fetch has been queued ({String(acq.state)}, job {String(acq.id)}). It can take a few minutes; reload this
          page later.
        </p>
      )}
      {meta.failure_hints.length > 0 && (
        <>
          <h3>What each source said</h3>
          <pre className="box">{meta.failure_hints.join('').trim()}</pre>
        </>
      )}
      {(meta.rejected_sources ?? []).length > 0 && <Provenance meta={meta} open />}
      <p className="actions">
        {params.doi && (
          <a href={`https://doi.org/${params.doi}`} target="_blank" rel="noreferrer">
            Publisher's page
          </a>
        )}
        {params.url && !params.document && (
          <Link to="/article" search={{ url: params.url, document: true }}>
            Read the address as a plain document
          </Link>
        )}
        {params.doi && (
          <Link to="/citations" search={{ doi: params.doi }}>
            Citations
          </Link>
        )}
        {work && <ZoteroAction work={work} />}
      </p>
    </div>
  )
}

export function ArticlePage() {
  const params = useSearch({ from: '/article' })
  const { doi, zotero_key, url, isbn, ref, document: isDocument, q } = params
  const identifier = doi ?? zotero_key ?? isbn ?? url ?? ref ?? ''
  const toast = useToast()
  const navigate = useNavigate()

  const metaQ = useQuery({
    queryKey: ['article-meta', doi, zotero_key, url, isbn, ref, isDocument],
    queryFn: () => fetchArticleMeta({ doi, zotero_key, url, isbn, ref, document: isDocument }),
    enabled: !!identifier,
    staleTime: 30 * 60_000,
    refetchInterval: query => query.state.data?.pending ? 3000 : false,
  })
  const meta = metaQ.data
  const elapsed = useElapsed(metaQ.isLoading)

  const [viewer, setViewer] = useState<ViewerType | null>(null)
  const [currentPage, setCurrentPage] = useState(0)
  const [pageCount, setPageCount] = useState(0)
  const [jump, setJump] = useState<PageJump | null>(null)
  const [scrollToChar, setScrollToChar] = useState<number | null>(null)
  const [find, setFind] = useState(q ?? '')
  const [matchIdx, setMatchIdx] = useState(0)
  useEffect(() => setFind(q ?? ''), [q])

  useEffect(() => {
    if (meta?.cache_key) setViewer(resolveViewer(meta.viewers, meta.cache_key))
  }, [meta])

  const handleViewerChange = useCallback(
    (v: ViewerType) => {
      if (!meta) return
      storeViewer(meta.cache_key, v)
      setViewer(v)
    },
    [meta],
  )

  const needsText = viewer === 'txt' || (meta && meta.section_count > 0)
  const { data: articleText } = useQuery({
    queryKey: ['article-text', meta?.cache_key],
    queryFn: () => fetchArticleText(meta!.cache_key),
    enabled: !!(meta?.cache_key && needsText),
  })

  const hl = useQuery({
    queryKey: ['highlights', meta?.cache_key, q, zotero_key],
    queryFn: () => fetchHighlights(meta!.cache_key, q!, 20, zotero_key),
    enabled: !!(meta?.cache_key && q),
  })
  const highlights: HighlightChunk[] = useMemo(() => {
    if (viewer === 'txt' && articleText?.content_hash && hl.data?.content_hash !== articleText.content_hash) return []
    return hl.data?.chunks ?? []
  }, [hl.data, articleText, viewer])
  const pageDimensions = hl.data?.page_dimensions ?? {}

  const goToChunk = useCallback(
    (chunk: HighlightChunk) => {
      if (viewer === 'pdf' && chunk.page_rects.length > 0) {
        setJump((j) => ({ page: chunk.page_rects[0].page, n: (j?.n ?? 0) + 1 }))
      } else {
        setScrollToChar(null)
        requestAnimationFrame(() => setScrollToChar(chunk.char_start))
      }
    },
    [viewer],
  )

  // Arriving with a query: go to the best match once it is located.
  const didAutoJump = useRef<string | null>(null)
  useEffect(() => {
    if (!q || highlights.length === 0 || !viewer) return
    const token = `${meta?.cache_key}|${q}|${viewer}`
    if (didAutoJump.current === token) return
    didAutoJump.current = token
    setMatchIdx(0)
    goToChunk(highlights[0])
  }, [highlights, viewer, q, meta?.cache_key, goToChunk])

  // Matches in reading order, for previous / next.
  const ordered = [...highlights].sort((a, b) => a.char_start - b.char_start)
  function step(d: number) {
    if (ordered.length === 0) return
    const i = (matchIdx + d + ordered.length) % ordered.length
    setMatchIdx(i)
    goToChunk(ordered[i])
  }

  function submitFind(e: FormEvent) {
    e.preventDefault()
    void navigate({ to: '/article', search: { ...params, q: find.trim() || undefined }, replace: true })
  }

  function handleSectionSelect(charStart: number, id: string) {
    if (viewer === 'txt') setScrollToChar(charStart)
    else if (viewer === 'html') document.getElementById(id)?.scrollIntoView({ behavior: 'smooth' })
    else if (viewer === 'pdf' && articleText && pageCount > 0) {
      // No page map for sections: estimate from the position in the text.
      const page = Math.floor((charStart / Math.max(1, articleText.text.length)) * pageCount)
      setJump((j) => ({ page, n: (j?.n ?? 0) + 1 }))
    }
  }

  function copyPassages() {
    const title = str(meta?.metadata?.title) ?? identifier
    const lines = [`# ${title}`, doi ? `https://doi.org/${doi}` : '', '', ...ordered.flatMap((c, i) => [`## Passage ${i + 1}`, c.snippet.trim(), ''])]
    navigator.clipboard
      .writeText(lines.join('\n'))
      .then(() => toast.show('Passages copied as Markdown', 'success'))
      .catch(() => toast.show('Copy failed', 'error'))
  }

  if (!identifier) {
    return (
      <div className="page">
        <NavBar />
        <p className="error">No work was named: give a DOI, Zotero key, ISBN or address.</p>
      </div>
    )
  }

  if (metaQ.isLoading) {
    return (
      <div className="page">
        <NavBar />
        <hr />
        <p className="busy">
          Fetching {identifier} ({elapsed.toFixed(0)} s). The library comes first, then open-access copies, then the subscription
          routes; a first fetch can take a minute
        </p>
      </div>
    )
  }

  if (metaQ.error || !meta) {
    return (
      <div className="page">
        <NavBar />
        <hr />
        <p className="error">The server could not fetch {identifier}: {String(metaQ.error)}</p>
      </div>
    )
  }

  if (meta.pending) {
    return (
      <div className="page">
        <NavBar />
        <hr />
        <p className="busy">Still fetching {identifier}. {meta.fetch_job?.message}.</p>
        <p>The retrieval continues in the background. This page checks for the result automatically; you can return later.</p>
      </div>
    )
  }

  if (!meta.cache_key) {
    return (
      <>
        <div className="page">
          <NavBar />
          <hr />
          <h2>{str(meta.metadata?.title) ?? identifier}</h2>
        </div>
        <Failure meta={meta} params={params} />
      </>
    )
  }

  const md = meta.metadata ?? {}
  const title = str(md.title) ?? identifier
  const authors = Array.isArray(md.authors) ? (md.authors as unknown[]).map(String) : []
  const zoteroKey = str(md.key) ?? zotero_key
  const zctx = { libraryType: str(md.libraryType) ?? null, groupId: (md.groupID as number | undefined) ?? null }
  const sections = articleText?.sections ?? []
  const totalChars = articleText ? articleText.text.length : 0
  const railPages = pageCount || highlights.reduce((m, c) => Math.max(m, ...c.page_rects.map((p) => p.page + 1)), 1)
  const options: Array<[ViewerType, string, boolean]> = [
    ['pdf', 'PDF', meta.viewers.pdf],
    ['html', 'HTML', meta.viewers.html],
    ['txt', 'Text', meta.viewers.text],
  ]

  return (
    <div className="reader">
      <Shortcuts />
      <header>
        <NavBar />
        <h1>{title}</h1>
        {(authors.length > 0 || md.year != null || !!str(md.publicationTitle)) && (
          <p>
            {authors.length > 0 && <span className="byline">{authors.slice(0, 6).join(', ')}{authors.length > 6 && ' et al.'}</span>}
            {str(md.publicationTitle) && <>. {str(md.publicationTitle)}</>}
            {md.year != null && <>, {String(md.year)}</>}.
          </p>
        )}
        <Provenance meta={meta} />
        <div className="toolbar">
          <fieldset>
            <legend>View as</legend>
            {options.map(([key, label, ok]) => (
              <label key={key} title={ok ? `Show the ${label}` : `No ${label} copy was retrieved`}>
                <input type="radio" name="viewer" disabled={!ok} checked={viewer === key} onChange={() => handleViewerChange(key)} /> {label}{' '}
              </label>
            ))}
          </fieldset>
          <form onSubmit={submitFind}>
            <label htmlFor="find">Find:</label>{' '}
            <input id="find" type="search" size={28} value={find} onChange={(e) => setFind(e.target.value)} data-primary placeholder="words or a question" />{' '}
            <button type="submit">Find</button>
            {q && (
              <>
                {' '}
                {hl.isFetching ? (
                  <span className="busy">searching</span>
                ) : (
                  <>
                    {highlights.length} passage{highlights.length === 1 ? '' : 's'}{' '}
                    <button type="button" onClick={() => step(-1)} disabled={!highlights.length} title="Previous passage">
                      &lt;
                    </button>{' '}
                    <button type="button" onClick={() => step(1)} disabled={!highlights.length} title="Next passage">
                      &gt;
                    </button>{' '}
                    <button type="button" onClick={copyPassages} disabled={!highlights.length}>
                      Copy
                    </button>
                  </>
                )}
              </>
            )}
          </form>
          <span className="actions">
            {doi && !doi.startsWith('isbn:') && !doi.startsWith('doc:') && (
              <a href={`https://doi.org/${doi}`} target="_blank" rel="noreferrer">
                doi:{doi}
              </a>
            )}
            {doi && !doi.includes(':') && (
              <Link to="/citations" search={{ doi }}>
                Citations
              </Link>
            )}
            {zoteroKey && viewer === 'pdf' && <a href={zoteroOpenPdf(zoteroKey, currentPage + 1, zctx)}>Open in Zotero at this page</a>}
            {zoteroKey && <a href={zoteroSelect(zoteroKey, zctx)}>Show in Zotero</a>}
          </span>
        </div>
      </header>

      <div className="body">
        {sections.length > 0 && <SectionOutline sections={sections} activeChar={scrollToChar} onSelect={handleSectionSelect} />}
        <main className="viewer">
          {viewer === 'pdf' && (
            <PdfViewer
              url={articlePdfUrl(meta.cache_key)}
              highlights={highlights}
              pageDimensions={pageDimensions as Record<number, [number, number]>}
              jump={jump}
              onPageChange={setCurrentPage}
              onPages={setPageCount}
            />
          )}
          {viewer === 'html' && <HtmlDivViewer htmlUrl={articleHtmlUrl(meta.cache_key)} highlights={highlights} />}
          {viewer === 'txt' && articleText && (
            <div className="scroll">
              <TxtViewer text={articleText.text} sections={sections} highlights={highlights} scrollToChar={scrollToChar} />
            </div>
          )}
          {viewer === 'txt' && !articleText && <p className="busy note text-view">Loading the text</p>}
        </main>
        {highlights.length > 0 && viewer && (
          <HighlightRail chunks={highlights} totalChars={totalChars} totalPages={railPages} viewerType={viewer} onJump={goToChunk} />
        )}
      </div>
    </div>
  )
}
