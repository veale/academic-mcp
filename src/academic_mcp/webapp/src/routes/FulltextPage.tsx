import { useEffect, useState, type FormEvent } from 'react'
import { useNavigate, useSearch } from '@tanstack/react-router'
import { useQuery } from '@tanstack/react-query'
import { searchFulltext } from '../api/research'
import { Layout } from '../components/Layout'
import { useCapabilities } from '../lib/hooks'
import { Busy, ErrorLine, ListTools, Pager, WorkList, YearBars } from '../components/Bits'
import { fromSearch } from '../lib/works'
import type { FulltextParams } from '../router'

const PAGE = 20
const TYPES: Array<[string, string]> = [
  ['article', 'articles'],
  ['chapter', 'chapters'],
  ['book', 'books'],
  ['monograph', 'monographs'],
  ['edited_book', 'edited books'],
  ['proceeding', 'conference papers'],
  ['preprint', 'preprints'],
]

function SyntaxHelp() {
  return (
    <details>
      <summary>Query syntax</summary>
      <table className="grid">
        <tbody>
          <tr>
            <td className="mono">"automated decision-making"</td>
            <td>the exact phrase</td>
          </tr>
          <tr>
            <td className="mono">"consent cookie"~5</td>
            <td>both words within five words of each other</td>
          </tr>
          <tr>
            <td className="mono">adtech AND (GDPR OR "data protection")</td>
            <td>boolean operators, with brackets; write AND, OR, NOT in capitals</td>
          </tr>
          <tr>
            <td className="mono">profil*</td>
            <td>any word starting “profil”</td>
          </tr>
          <tr>
            <td className="mono">"Article 22" NOT medical</td>
            <td>exclude a word</td>
          </tr>
        </tbody>
      </table>
      <p>
        <em>Full text</em> searches the body text of every publication Dimensions holds in full, as well as titles and abstracts. It finds works
        that discuss a provision, case or idea without naming it in the title — the passages themselves are not returned,
        so open a work to read where it says it. <em>Exact</em> turns off stemming.
      </p>
    </details>
  )
}

export function FulltextPage() {
  const url = useSearch({ from: '/fulltext' })
  const navigate = useNavigate()
  const caps = useCapabilities()
  const [form, setForm] = useState<FulltextParams>(url)
  useEffect(() => setForm(url), [url])
  const set = <K extends keyof FulltextParams>(k: K, v: FulltextParams[K]) => setForm((f) => ({ ...f, [k]: v }))

  const page = url.page ?? 1
  const types = (url.types ?? '').split(',').filter(Boolean)
  const ready = !!(url.q || url.cites || url.like)
  const { data, isFetching, error } = useQuery({
    queryKey: ['fulltext', url],
    queryFn: ({ signal }) =>
      searchFulltext(
        {
          q: url.q,
          cites_doi: url.cites,
          similar_to: url.like,
          search_in: url.search_in ?? 'full_text',
          types,
          start_year: url.start_year,
          end_year: url.end_year,
          sort: url.sort,
          by_year: page === 1 && !url.like,
          limit: PAGE,
          offset: (page - 1) * PAGE,
        },
        signal,
      ),
    enabled: ready && caps?.dimensions !== false,
    staleTime: 10 * 60_000,
  })
  // Keep the histogram from page 1 while paging.
  const [byYear, setByYear] = useState<Array<[number, number]>>([])
  useEffect(() => {
    if (data && page === 1) setByYear(data.by_year)
  }, [data, page])

  function submit(e?: FormEvent) {
    e?.preventDefault()
    void navigate({ to: '/fulltext', search: { ...form, page: undefined } })
  }
  function toggleType(t: string) {
    const cur = (form.types ?? '').split(',').filter(Boolean)
    const next = cur.includes(t) ? cur.filter((x) => x !== t) : [...cur, t]
    set('types', next.join(',') || undefined)
  }

  if (caps && !caps.dimensions) {
    return (
      <Layout title="Full-text search">
        <p>Full-text search needs a Dimensions API key (DIMENSIONS_API_KEY), and none is configured on this server.</p>
      </Layout>
    )
  }

  const works = (data?.results ?? []).map(fromSearch)
  const pages = data ? Math.min(250, Math.ceil(data.total / PAGE)) : 0

  return (
    <Layout title="Full-text search (Dimensions)">
      <form onSubmit={submit}>
        <fieldset>
          <legend>Search inside publications</legend>
          <table className="form">
            <tbody>
              <tr>
                <td>
                  <label htmlFor="ftq">Query:</label>
                </td>
                <td>
                  <input
                    id="ftq"
                    type="search"
                    size={58}
                    data-primary
                    autoFocus={!ready}
                    value={form.q ?? ''}
                    onChange={(e) => set('q', e.target.value)}
                    placeholder='"legitimate interest" AND "real-time bidding"'
                  />{' '}
                  <button type="submit" className="default">
                    Search
                  </button>
                </td>
              </tr>
              <tr>
                <td>Look in:</td>
                <td>
                  <select value={form.search_in ?? 'full_text'} onChange={(e) => set('search_in', e.target.value === 'full_text' ? undefined : e.target.value)}>
                    <option value="full_text">full text, titles and abstracts</option>
                    <option value="full_text_exact">full text, exact words (no stemming)</option>
                    <option value="title_abstract">titles and abstracts only</option>
                    <option value="title">titles only</option>
                  </select>
                </td>
              </tr>
              <tr>
                <td>
                  <label htmlFor="cites">Must cite:</label>
                </td>
                <td>
                  <input id="cites" type="text" size={40} value={form.cites ?? ''} onChange={(e) => set('cites', e.target.value.trim() || undefined)} placeholder="a DOI" />{' '}
                  <span className="note">— with a query, finds citing works that also discuss it</span>
                </td>
              </tr>
              <tr>
                <td>Kinds:</td>
                <td>
                  {TYPES.map(([v, label]) => (
                    <label key={v}>
                      <input type="checkbox" checked={(form.types ?? '').split(',').includes(v)} onChange={() => toggleType(v)} /> {label}{' '}
                    </label>
                  ))}
                  <span className="note">(none ticked means all)</span>
                </td>
              </tr>
              <tr>
                <td>Years:</td>
                <td>
                  from <input type="number" value={form.start_year ?? ''} onChange={(e) => set('start_year', e.target.value ? +e.target.value : undefined)} /> to{' '}
                  <input type="number" value={form.end_year ?? ''} onChange={(e) => set('end_year', e.target.value ? +e.target.value : undefined)} /> · order by{' '}
                  <select value={form.sort ?? 'relevance'} onChange={(e) => set('sort', e.target.value === 'citations' ? 'citations' : undefined)}>
                    <option value="relevance">relevance</option>
                    <option value="citations">times cited</option>
                  </select>
                </td>
              </tr>
            </tbody>
          </table>
          <details open={!!url.like}>
            <summary>Or: find publications similar to a passage</summary>
            <p>
              <textarea rows={4} value={form.like ?? ''} onChange={(e) => set('like', e.target.value || undefined)} placeholder="Paste an abstract or a paragraph." />
            </p>
            <p className="note">When a passage is given, the query box is ignored and results are ranked by similarity to it.</p>
          </details>
          <SyntaxHelp />
        </fieldset>
      </form>

      {isFetching && <Busy>Searching Dimensions</Busy>}
      <ErrorLine error={error} />
      {data?.error && <p className="error">{data.error}</p>}

      {data && !data.error && !isFetching && (
        <>
          <p>
            {data.total.toLocaleString()} publication{data.total === 1 ? '' : 's'} match
            {page > 1 && <>; showing {(page - 1) * PAGE + 1} onwards</>}.
            {data.folded > 0 && (
              <>
                {' '}
                {data.folded} preprint{data.folded === 1 ? '' : 's'} folded into the published version.
              </>
            )}
          </p>
          {byYear.length > 1 && (
            <YearBars
              counts={byYear}
              from={url.start_year}
              to={url.end_year}
              onPick={(y) => navigate({ to: '/fulltext', search: { ...url, start_year: y, end_year: y, page: undefined } })}
              caption="all matching publications by year; click to narrow"
            />
          )}
          <ListTools works={works} />
          <WorkList works={works} query={url.q} start={(page - 1) * PAGE + 1} />
          <Pager page={page} pages={pages} onPage={(p) => navigate({ to: '/fulltext', search: { ...url, page: p === 1 ? undefined : p } })} />
        </>
      )}
    </Layout>
  )
}
