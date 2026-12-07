import { Fragment, useEffect, useState, type FormEvent } from 'react'
import { Link, useNavigate, useSearch } from '@tanstack/react-router'
import { useQuery } from '@tanstack/react-query'
import { fetchCitations, fetchPaperSummary, fetchRelated } from '../api/research'
import { Layout } from '../components/Layout'
import { useCapabilities } from '../lib/hooks'
import { Busy, ErrorLine, ListTools, Tag, WorkList, YearBars, ZoteroAction } from '../components/Bits'
import { readSearch } from '../lib/display'
import { fromCitation, fromRelated, sourceName, workKey, type Work } from '../lib/works'
import type { CitationsParams } from '../router'

const TABS: Array<['in' | 'out' | 'related', string]> = [
  ['in', 'Cited by'],
  ['out', 'References'],
  ['related', 'Related'],
]

function cleanDoi(s: string) {
  return s
    .trim()
    .replace(/^https?:\/\/(dx\.)?doi\.org\//i, '')
    .replace(/^doi:\s*/i, '')
}

function PaperHeader({ doi }: { doi: string }) {
  const { data, error, isLoading } = useQuery({
    queryKey: ['paper-summary', doi],
    queryFn: () => fetchPaperSummary(doi),
    staleTime: 30 * 60_000,
  })
  if (isLoading) return <Busy>Looking up {doi}</Busy>
  if (error || !data) return <ErrorLine error={error ?? 'No record'} />
  const p = data.paper
  const d = data.dimensions
  const year = typeof p.year === 'number' ? p.year : parseInt(String(p.year ?? ''), 10) || null
  const work: Work = {
    ...fromCitation({
      title: p.title,
      doi: p.doi ?? doi,
      openalex_id: null,
      authors: p.authors,
      year,
      venue: p.venue,
      cited_by_count: p.citation_count ?? 0,
      abstract: p.abstract,
      in_zotero: !!data.in_zotero,
      sources: [],
      work_type: d?.type ?? null,
      fcr: d?.fcr ?? null,
      isbns: d?.isbns ?? [],
    }),
    key: workKey(p.doi ?? doi, p.title, year),
  }
  const read = readSearch(work)
  return (
    <div className="box double">
      <p>
        <strong>{p.title}</strong>
        {d?.retracted && (
          <>
            {' '}
            <Tag inverse>retracted</Tag>
          </>
        )}
      </p>
      <p>
        <span className="byline">{p.authors.slice(0, 8).join(', ')}{p.authors.length > 8 && ' et al.'}</span>
        {p.venue && <>. {p.venue}</>}
        {p.year && <>, {p.year}</>}.
      </p>
      <table className="grid">
        <tbody>
          <tr>
            <th>Cited by</th>
            <td>
              {p.citation_count != null && <>{p.citation_count.toLocaleString()} (OpenAlex)</>}
              {d?.times_cited != null && <>; {d.times_cited.toLocaleString()} (Dimensions)</>}
              {d?.recent_citations != null && <>; {d.recent_citations} in the last two years</>}
            </td>
          </tr>
          {d?.fcr != null && (
            <tr>
              <th>Field citation ratio</th>
              <td>{d.fcr.toFixed(2)} (1.0 is the average for its field and year)</td>
            </tr>
          )}
          {p.reference_count != null && (
            <tr>
              <th>References</th>
              <td>{p.reference_count}</td>
            </tr>
          )}
          {data.policy_uptake && (
            <tr>
              <th>Policy uptake</th>
              <td>{data.policy_uptake}</td>
            </tr>
          )}
          {d?.book_title && (
            <tr>
              <th>In the book</th>
              <td>
                {d.book_title}
                {d.isbns.length > 0 && (
                  <>
                    {' '}
                    (ISBN {d.isbns.join(', ')}) —{' '}
                    <Link to="/article" search={{ isbn: d.isbns[0], q: p.title }}>
                      read the whole book
                    </Link>
                  </>
                )}
              </td>
            </tr>
          )}
          <tr>
            <th>Access</th>
            <td>
              {p.is_oa ? `open access${p.oa_type ? ` (${p.oa_type})` : ''}` : 'not known to be open access'}
              {p.pdf_urls.length > 0 && <>; {p.pdf_urls.length} candidate PDF link{p.pdf_urls.length === 1 ? '' : 's'}</>}
            </td>
          </tr>
        </tbody>
      </table>
      {p.abstract && (
        <details>
          <summary>Abstract</summary>
          <p className="abstract">{p.abstract}</p>
        </details>
      )}
      <p className="actions">
        {read && (
          <Link to="/article" search={read}>
            Read
          </Link>
        )}
        <a href={`https://doi.org/${doi}`} target="_blank" rel="noreferrer">
          doi:{doi}
        </a>
        <ZoteroAction work={work} />
      </p>
    </div>
  )
}

function GraphList({ doi, url }: { doi: string; url: CitationsParams }) {
  const navigate = useNavigate()
  const tab = url.tab ?? 'in'
  const limit = 50
  const graph = useQuery({
    queryKey: ['citations', doi, tab, url.keywords, url.keywords_in, url.start_year, url.end_year, limit],
    queryFn: ({ signal }) =>
      fetchCitations(
        {
          doi,
          direction: tab === 'out' ? 'out' : 'in',
          keywords: url.keywords,
          keywords_in: url.keywords_in,
          start_year: url.start_year,
          end_year: url.end_year,
          limit,
        },
        signal,
      ),
    enabled: tab !== 'related',
    staleTime: 30 * 60_000,
  })
  const related = useQuery({
    queryKey: ['related', doi],
    queryFn: ({ signal }) => fetchRelated([doi], signal),
    enabled: tab === 'related',
    staleTime: 30 * 60_000,
  })

  if (tab === 'related') {
    if (related.isFetching) return <Busy>Walking the citation graph</Busy>
    if (related.error) return <ErrorLine error={related.error} />
    if (related.data?.error) return <p className="error">{related.data.error}</p>
    const works = (related.data?.items ?? []).map(fromRelated)
    return (
      <>
        <p>
          Works that share references with this one or are cited alongside it, strongest connection first. These need not
          cite it or be cited by it.
        </p>
        <ListTools works={works} />
        <WorkList works={works} />
      </>
    )
  }

  if (graph.isFetching) return <Busy>Gathering {tab === 'in' ? 'citing works' : 'references'} from OpenAlex and Dimensions</Busy>
  if (graph.error) return <ErrorLine error={graph.error} />
  const r = graph.data
  if (!r) return null
  if (r.error) return <p className="error">{r.error}</p>
  const works = r.items.map(fromCitation)
  const years = new Map<number, number>()
  works.forEach((w) => w.year && years.set(w.year, (years.get(w.year) ?? 0) + 1))
  const totals = Object.entries(r.totals ?? {})
  return (
    <>
      <p>
        {tab === 'in' ? 'Citing works' : 'References'}: {r.total.toLocaleString()} in all
        {totals.length > 0 && (
          <>
            {' '}
            (
            {totals.map(([src, n], i) => (
              <Fragment key={src}>
                {i > 0 && '; '}
                {sourceName(src)} {n.toLocaleString()}
              </Fragment>
            ))}
            )
          </>
        )}
        ; showing {works.length}
        {r.dropped > 0 && <>, {r.dropped} without enough metadata left out</>}.
      </p>
      {r.notes.map((n, i) => (
        <p key={i} className="note">
          {n}
        </p>
      ))}
      {years.size > 1 && (
        <YearBars
          counts={Array.from(years.entries())}
          from={url.start_year}
          to={url.end_year}
          onPick={(y) => navigate({ to: '/citations', search: { ...url, start_year: y, end_year: y } })}
          caption="shown works by year; click to narrow"
        />
      )}
      <ListTools works={works} />
      <WorkList works={works} query={url.keywords} />
      {r.total > works.length && works.length >= limit && (
        <p className="note">
          Only the first {limit} are listed. Narrow by words or years above, or click a bar in the histogram.
        </p>
      )}
    </>
  )
}

export function CitationsPage() {
  const url = useSearch({ from: '/citations' })
  const navigate = useNavigate()
  const caps = useCapabilities()
  const [doi, setDoi] = useState(url.doi ?? '')
  const [kw, setKw] = useState(url.keywords ?? '')
  const [kwIn, setKwIn] = useState(url.keywords_in ?? 'title_abstract')
  useEffect(() => {
    setDoi(url.doi ?? '')
    setKw(url.keywords ?? '')
    setKwIn(url.keywords_in ?? 'title_abstract')
  }, [url.doi, url.keywords, url.keywords_in])
  const tab = url.tab ?? 'in'

  function submit(e: FormEvent) {
    e.preventDefault()
    const d = cleanDoi(doi)
    void navigate({
      to: '/citations',
      search: {
        ...url,
        doi: d || undefined,
        keywords: kw.trim() || undefined,
        keywords_in: kwIn === 'full_text' ? 'full_text' : undefined,
      },
    })
  }

  return (
    <Layout title="Citations">
      <form onSubmit={submit}>
        <fieldset>
          <legend>Work</legend>
          <label htmlFor="doi">DOI:</label>{' '}
          <input id="doi" type="text" size={44} value={doi} onChange={(e) => setDoi(e.target.value)} data-primary autoFocus={!url.doi} placeholder="10.1017/glj.2022.18" />{' '}
          <button type="submit" className="default">
            Look up
          </button>
          {tab !== 'related' && (
            <p>
              <label htmlFor="kw">Only those mentioning:</label>{' '}
              <input id="kw" type="text" size={30} value={kw} onChange={(e) => setKw(e.target.value)} placeholder='e.g. "Article 22"' />{' '}
              {tab === 'in' && caps?.dimensions && (
                <>
                  in{' '}
                  <select value={kwIn} onChange={(e) => setKwIn(e.target.value)}>
                    <option value="title_abstract">titles and abstracts</option>
                    <option value="full_text">the full text (Dimensions)</option>
                  </select>{' '}
                </>
              )}
              <button type="submit">Filter</button>
              {(url.keywords || url.start_year || url.end_year) && (
                <>
                  {' '}
                  <Link to="/citations" search={{ doi: url.doi, tab: url.tab }}>
                    clear filters
                  </Link>
                </>
              )}
            </p>
          )}
        </fieldset>
      </form>

      {!url.doi && (
        <p>
          Give a DOI to see the works citing it and the works it cites. Both lists merge OpenAlex with Dimensions
          {caps?.dimensions ? '' : ' (when configured)'}, which adds chapters, monographs and preprints that OpenAlex misses; each
          entry says which index found it. <em>Related</em> finds neighbours in the citation graph.
        </p>
      )}

      {url.doi && (
        <>
          <PaperHeader doi={url.doi} />
          <p>
            [{' '}
            {TABS.map(([t, label], i) => (
              <Fragment key={t}>
                {i > 0 && ' | '}
                {t === tab ? (
                  <strong>{label}</strong>
                ) : (
                  <Link to="/citations" search={{ ...url, tab: t === 'in' ? undefined : t }}>
                    {label}
                  </Link>
                )}
              </Fragment>
            ))}{' '}
            ]
          </p>
          <GraphList doi={url.doi} url={url} />
        </>
      )}
    </Layout>
  )
}
