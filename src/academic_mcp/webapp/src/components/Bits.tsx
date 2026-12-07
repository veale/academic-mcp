import { useState, type ReactNode } from 'react'
import { Link } from '@tanstack/react-router'
import { exportCitations } from '../api/research'
import { selectUrl as zoteroSelect } from '../lib/zoteroDeeplink'
import { marked, useMarked } from '../lib/marked'
import { addToZotero, useSaveState } from '../lib/zoteroSave'
import { authorLine, isPart, sourceName, typeLabel, type Work } from '../lib/works'
import { highlight, readSearch } from '../lib/display'
import { useToast } from './Toast'

export function Tag({ children, inverse }: { children: ReactNode; inverse?: boolean }) {
  return <span className={inverse ? 'tag inverse' : 'tag'}>[{children}]</span>
}

export function ErrorLine({ error }: { error: unknown }) {
  if (!error) return null
  let msg = error instanceof Error ? error.message : String(error)
  try {
    const parsed = JSON.parse(msg)
    if (parsed?.detail) msg = typeof parsed.detail === 'string' ? parsed.detail : JSON.stringify(parsed.detail)
  } catch {
    /* not JSON */
  }
  return <p className="error">{msg}</p>
}

export function Busy({ children }: { children: ReactNode }) {
  return <p className="busy note">{children}</p>
}

// ── Year histogram ─────────────────────────────────────────────────────────

export function YearBars({
  counts,
  from,
  to,
  onPick,
  caption,
}: {
  counts: Array<[number, number]>
  from?: number
  to?: number
  onPick?: (year: number) => void
  caption?: ReactNode
}) {
  const rows = counts.filter(([y]) => Number.isFinite(y)).sort((a, b) => a[0] - b[0])
  if (rows.length === 0) return null
  const lo = rows[0][0]
  const hi = rows[rows.length - 1][0]
  const byYear = new Map(rows)
  const span: Array<[number, number]> = []
  for (let y = lo; y <= hi; y++) span.push([y, byYear.get(y) ?? 0])
  const peak = Math.max(...span.map(([, n]) => n), 1)
  return (
    <div className="histogram" role="figure" aria-label="Works by year">
      <div className="cols">
        {span.map(([y, n]) => {
          const out = (from != null && y < from) || (to != null && y > to)
          return (
            <button
              key={y}
              type="button"
              className={out ? 'col out' : 'col'}
              style={{ height: n ? `${Math.max(4, (n / peak) * 100)}%` : '0' }}
              title={`${y}: ${n} work${n === 1 ? '' : 's'}${onPick ? ' — click to limit to this year' : ''}`}
              onClick={() => onPick?.(y)}
              aria-label={`${y}: ${n}`}
            />
          )
        })}
      </div>
      <div className="axis">
        <span>{lo}</span>
        {caption && <span className="note">{caption}</span>}
        <span>{hi}</span>
      </div>
    </div>
  )
}

// ── Pager ──────────────────────────────────────────────────────────────────

export function Pager({
  page,
  pages,
  onPage,
}: {
  page: number
  pages: number
  onPage: (p: number) => void
}) {
  if (pages <= 1) return null
  return (
    <p className="pager">
      <button type="button" disabled={page <= 1} onClick={() => onPage(page - 1)}>
        « Previous
      </button>
      <span>
        Page {page} of {pages.toLocaleString()}
      </span>
      <button type="button" disabled={page >= pages} onClick={() => onPage(page + 1)}>
        Next »
      </button>
    </p>
  )
}

// ── Add to Zotero ──────────────────────────────────────────────────────────

export function ZoteroAction({ work }: { work: Work }) {
  const state = useSaveState(work.key)
  const toast = useToast()
  const key = state?.zotero_key ?? work.zotero_key
  if (work.in_zotero || state?.status === 'saved') {
    return key ? (
      <a href={zoteroSelect(key, { libraryType: work.zotero_library_type, groupId: work.zotero_group_id })}
         title="Reveal this item in the Zotero application">
        Show in Zotero
      </a>
    ) : (
      <span>In Zotero</span>
    )
  }
  if (state?.status === 'saving') return <span className="busy">Adding to Zotero</span>
  const label = state?.status === 'failed' ? 'Add to Zotero (failed, retry)' : state?.status === 'skipped' ? 'Add to Zotero (skipped, retry)' : 'Add to Zotero'
  return (
    <button
      type="button"
      className="linkbutton"
      title={state?.reason ?? 'Save this work to your Zotero library'}
      onClick={() => {
        addToZotero([work])
          .then((r) => {
            if (!r) return
            const it = r.items[0]
            if (r.saved) toast.show(`Added to Zotero: ${work.title}`, 'success')
            else toast.show(`Not added: ${it?.reason ?? r.error ?? it?.status ?? 'unknown reason'}`, 'error')
          })
          .catch((e) => toast.show(`Zotero save failed: ${e instanceof Error ? e.message : e}`, 'error'))
      }}
    >
      {label}
    </button>
  )
}

// ── One bibliographic entry ────────────────────────────────────────────────

function MetricsLine({ w }: { w: Work }) {
  const bits: ReactNode[] = []
  if (w.citations != null) bits.push(`cited ${w.citations.toLocaleString()} time${w.citations === 1 ? '' : 's'}`)
  if (w.fcr != null) bits.push(<span title="Field Citation Ratio (Dimensions): citations relative to the field and year average of 1.0">field citation ratio {w.fcr.toFixed(1)}</span>)
  if (w.policy_citations) bits.push(`cited in ${w.policy_citations} policy document${w.policy_citations === 1 ? '' : 's'}`)
  if (w.scite && w.scite.total > 0)
    bits.push(`scite: ${w.scite.supporting} supporting, ${w.scite.contrasting} contrasting, ${w.scite.mentioning} mentioning`)
  if (w.found_in.length) bits.push(`found by ${Array.from(new Set(w.found_in.map((s) => sourceName(s).replace(/ \(.*\)$/, '')))).join(', ')}`)
  bits.push(...w.extra)
  if (bits.length === 0) return null
  return (
    <span className="row">
      {bits.map((b, i) => (
        <span key={i}>
          {i > 0 && '; '}
          {b}
        </span>
      ))}
      .
    </span>
  )
}

function Abstract({ text, query }: { text: string; query?: string }) {
  const [open, setOpen] = useState(false)
  const long = text.length > 420
  const shown = !long || open ? text : `${text.slice(0, 400).replace(/\s+\S*$/, '')} …`
  return (
    <span className="row abstract">
      {highlight(shown, query)}{' '}
      {long && (
        <button type="button" className="linkbutton" onClick={() => setOpen((v) => !v)}>
          {open ? 'less' : 'more'}
        </button>
      )}
    </span>
  )
}

export function WorkEntry({
  work: w,
  query,
  actions,
  hideCitations,
}: {
  work: Work
  query?: string
  actions?: ReactNode
  hideCitations?: boolean
}) {
  const markedList = useMarked()
  const isMarked = markedList.some((m) => m.key === w.key)
  const save = useSaveState(w.key)
  const [bib, setBib] = useState<string | null>(null)
  const [allPassages, setAllPassages] = useState(false)
  const toast = useToast()
  const read = readSearch(w)
  const kind = typeLabel(w.work_type)
  const where = [w.venue || w.container_title, w.year].filter(Boolean).join(', ')
  const passages = allPassages ? w.passages : w.passages.slice(0, 1)

  async function showBib() {
    if (bib != null) return setBib(null)
    if (!w.doi) return
    try {
      const r = await exportCitations([w.doi])
      setBib(r.text || `No record for ${w.doi}.`)
    } catch (e) {
      toast.show(`BibTeX failed: ${e instanceof Error ? e.message : e}`, 'error')
    }
  }

  return (
    <li>
      <input
        type="checkbox"
        className="pick"
        checked={isMarked}
        onChange={() => marked.toggle(w)}
        title="Mark for export, bulk Zotero saving and related-work discovery"
        aria-label={`Mark “${w.title}”`}
      />
      <span className="row">
        {read ? (
          <Link to="/article" search={read} className="title">
            {highlight(w.title, query)}
          </Link>
        ) : (
          <span className="title">{highlight(w.title, query)}</span>
        )}
        {w.retracted && (
          <>
            {' '}
            <Tag inverse>retracted</Tag>
          </>
        )}
      </span>
      {(w.authors.length > 0 || where) && (
        <span className="row">
          {w.authors.length > 0 && <span className="byline">{authorLine(w.authors)}</span>}
          {w.authors.length > 0 && where && '. '}
          {where}
          {kind && <> ({kind})</>}.
        </span>
      )}
      {w.reference_note && <span className="row note">{w.reference_note}</span>}
      <span className="row">
        {(w.in_zotero || save?.status === 'saved') && <Tag>in Zotero</Tag>}
        {w.open_access && <Tag>open access</Tag>}
        {isPart(w) && w.isbns.length > 0 && <Tag>part of a book</Tag>}{' '}
        {!hideCitations && <MetricsLine w={w} />}
      </span>
      {w.abstract && <Abstract text={w.abstract} query={query} />}
      {passages.map((p, i) => (
        <blockquote key={i}>
          “{highlight(p, query)}…”{' '}
          {read && (
            <Link to="/article" search={{ ...read, q: p.slice(0, 300) }} title="Open the text at this passage">
              read here
            </Link>
          )}
        </blockquote>
      ))}
      {w.passages.length > 1 && (
        <span className="row">
          <button type="button" className="linkbutton" onClick={() => setAllPassages((v) => !v)}>
            {allPassages ? 'Fewer passages' : `${w.passages.length - 1} more matching passage${w.passages.length === 2 ? '' : 's'}`}
          </button>
        </span>
      )}
      <span className="row actions">
        {read && (
          <Link to="/article" search={{ ...read, q: query }}>
            Read
          </Link>
        )}
        {isPart(w) && w.isbns[0] && (
          <Link to="/article" search={{ isbn: w.isbns[0], q: w.title }} title={`Fetch the whole book (ISBN ${w.isbns[0]})`}>
            Read whole book
          </Link>
        )}
        {w.doi && (
          <a href={`https://doi.org/${w.doi}`} target="_blank" rel="noreferrer" title="Publisher's page">
            doi:{w.doi}
          </a>
        )}
        {!w.doi && w.url && (
          <a href={w.url} target="_blank" rel="noreferrer">
            Web page
          </a>
        )}
        {w.doi && (
          <Link to="/citations" search={{ doi: w.doi, tab: 'in' }}>
            Cited by
          </Link>
        )}
        {w.doi && (
          <Link to="/citations" search={{ doi: w.doi, tab: 'out' }}>
            References
          </Link>
        )}
        {w.doi && (
          <Link to="/citations" search={{ doi: w.doi, tab: 'related' }}>
            Related
          </Link>
        )}
        {w.doi && (
          <button type="button" className="linkbutton" onClick={showBib}>
            {bib == null ? 'BibTeX' : 'Hide BibTeX'}
          </button>
        )}
        <ZoteroAction work={w} />
        {actions}
      </span>
      {bib != null && <pre className="box">{bib}</pre>}
    </li>
  )
}

export function WorkList({
  works,
  query,
  start = 1,
  hideCitations,
}: {
  works: Work[]
  query?: string
  start?: number
  hideCitations?: boolean
}) {
  return (
    <ol className="works" start={start}>
      {works.map((w) => (
        <WorkEntry key={w.key} work={w} query={query} hideCitations={hideCitations} />
      ))}
    </ol>
  )
}

/** "Mark all on this page" and a pointer to the marked list. */
export function ListTools({ works }: { works: Work[] }) {
  const list = useMarked()
  const toast = useToast()
  if (works.length === 0) return null
  const notInZotero = works.filter((w) => !w.in_zotero)
  return (
    <p className="actions">
      <button type="button" className="linkbutton" onClick={() => marked.addMany(works)}>
        Mark all {works.length}
      </button>
      {notInZotero.length > 0 && (
        <button
          type="button"
          className="linkbutton"
          onClick={() =>
            addToZotero(notInZotero)
              .then((r) => r && toast.show(`Zotero: ${r.saved} added, ${r.skipped} skipped, ${r.failed} failed`, r.failed ? 'error' : 'success'))
              .catch((e) => toast.show(`Zotero save failed: ${e instanceof Error ? e.message : e}`, 'error'))
          }
        >
          Add all {notInZotero.length} not in Zotero
        </button>
      )}
      {list.length > 0 && <Link to="/marked">Marked list ({list.length})</Link>}
    </p>
  )
}
