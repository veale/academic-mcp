import { useEffect, useState, type FormEvent } from 'react'
import { Link, useNavigate, useSearch } from '@tanstack/react-router'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { searchPapers, type SearchDiagnostics, type SearchParams } from '../api/search'
import { deleteSavedSearch, fetchSavedSearches, saveSearch } from '../api/saved'
import { Layout } from '../components/Layout'
import { useCapabilities } from '../lib/hooks'
import { Busy, ErrorLine, ListTools, WorkList, YearBars } from '../components/Bits'
import { useToast } from '../components/Toast'
import { fromSearch, sourceName, type Work } from '../lib/works'
import type { SearchPageParams } from '../router'

const THIS_YEAR = new Date().getFullYear()

function Diagnostics({ d, seconds }: { d: SearchDiagnostics; seconds: number | null }) {
  const timings = d.timings ?? {}
  const counts = d.counts ?? {}
  const names = Array.from(new Set([...Object.keys(timings), ...Object.keys(counts)])).sort(
    (a, b) => (timings[b] ?? 0) - (timings[a] ?? 0),
  )
  const slowest = Math.max(0.001, ...names.map((n) => timings[n] ?? 0))
  return (
    <details>
      <summary>
        How this search ran{seconds != null && <> ({seconds.toFixed(1)} seconds in all)</>}
      </summary>
      <p>
        Domain: <strong>{d.domain ?? 'general'}</strong>
        {d.law_auto_reason && <> — law mode switched on because {d.law_auto_reason}</>}.
        {d.merged != null && <> {d.merged} records merged across sources.</>}
      </p>
      {names.length > 0 && (
        <table className="grid">
          <thead>
            <tr>
              <th>Source</th>
              <th className="num">Hits</th>
              <th className="num">Seconds</th>
              <th>Time taken</th>
            </tr>
          </thead>
          <tbody>
            {names.map((n) => {
              const c = counts[n]
              const t = timings[n]
              return (
                <tr key={n}>
                  <td>{sourceName(n)}</td>
                  <td className="num">{c == null ? '' : c < 0 ? 'failed' : c}</td>
                  <td className="num">{t == null ? '' : t.toFixed(2)}</td>
                  <td className="asciibar">{t == null ? '' : '#'.repeat(Math.max(1, Math.round((t / slowest) * 32)))}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      )}
    </details>
  )
}

function SavedSearches({ current }: { current: SearchPageParams }) {
  const qc = useQueryClient()
  const toast = useToast()
  const { data } = useQuery({ queryKey: ['saved-searches'], queryFn: fetchSavedSearches })
  const save = useMutation({
    mutationFn: () => saveSearch(current.q ?? '', current as Record<string, unknown>),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['saved-searches'] })
      toast.show('Search saved', 'success')
    },
    onError: () => toast.show('Could not save the search', 'error'),
  })
  const del = useMutation({
    mutationFn: (id: number) => deleteSavedSearch(id),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['saved-searches'] }),
  })
  return (
    <fieldset>
      <legend>Saved searches</legend>
      {current.q && (
        <p>
          <button type="button" onClick={() => save.mutate()} disabled={save.isPending}>
            Save “{current.q}”
          </button>
        </p>
      )}
      {(data ?? []).length === 0 ? (
        <p className="note">None yet.</p>
      ) : (
        <ul>
          {(data ?? []).map((s) => (
            <li key={s.id}>
              <Link to="/" search={{ ...(s.params as SearchPageParams), q: s.query }}>
                {s.query}
              </Link>{' '}
              <span className="note">({new Date(s.created_at).toLocaleDateString()})</span>{' '}
              <button type="button" className="linkbutton" onClick={() => del.mutate(s.id)}>
                delete
              </button>
            </li>
          ))}
        </ul>
      )}
    </fieldset>
  )
}

export function SearchPage() {
  const navigate = useNavigate()
  const url = useSearch({ from: '/' })
  const caps = useCapabilities()
  const semanticDefault = caps?.semantic_default ?? true

  const [form, setForm] = useState<SearchPageParams>(url)
  useEffect(() => setForm(url), [url])
  const set = <K extends keyof SearchPageParams>(k: K, v: SearchPageParams[K]) => setForm((f) => ({ ...f, [k]: v }))

  const q = (url.q ?? '').trim()
  const params: SearchParams = {
    q,
    semantic_query: url.ask,
    limit: url.limit ?? 10,
    zotero_only: url.zotero_only,
    exclude_local: url.exclude_local,
    semantic: url.semantic ?? semanticDefault,
    include_scite: url.include_scite,
    policy_counts: url.policy_counts ?? true,
    domain_hint: url.domain_hint ?? 'auto',
    source: url.source,
    start_year: url.start_year,
    end_year: url.end_year,
  }
  const [startedAt, setStartedAt] = useState<number | null>(null)
  const [took, setTook] = useState<number | null>(null)
  const { data, isFetching, error } = useQuery({
    queryKey: ['search', params],
    queryFn: async ({ signal }) => {
      const t0 = performance.now()
      setStartedAt(t0)
      const r = await searchPapers(params, signal)
      setTook((performance.now() - t0) / 1000)
      return r
    },
    enabled: q.length > 1,
    staleTime: 5 * 60_000,
    refetchInterval: query => query.state.data?.pending ? 3000 : false,
  })

  // A ticking clock while the sources answer: searches take several seconds.
  const [, tick] = useState(0)
  useEffect(() => {
    if (!isFetching) return
    const id = setInterval(() => tick((n) => n + 1), 250)
    return () => clearInterval(id)
  }, [isFetching])

  function submit(e?: FormEvent) {
    e?.preventDefault()
    void navigate({
      to: '/',
      search: {
        ...form,
        q: form.q?.trim() || undefined,
        ask: form.ask?.trim() || undefined,
        semantic: form.semantic === semanticDefault ? undefined : form.semantic,
      },
    })
  }

  const works: Work[] = (data?.results ?? []).map(fromSearch)
  const library = works.filter((w) => w.in_zotero)
  const elsewhere = works.filter((w) => !w.in_zotero)
  const years = new Map<number, number>()
  works.forEach((w) => w.year && years.set(w.year, (years.get(w.year) ?? 0) + 1))

  const sources: Array<[string, string, boolean]> = [
    ['all', 'all sources, fused and reranked', true],
    ['openalex', 'OpenAlex only', true],
    ['semantic_scholar', 'Semantic Scholar only', true],
    ['dimensions', 'Dimensions only', !!caps?.dimensions],
    ['zotero', 'Zotero library (keywords)', true],
    ['semantic_zotero', 'Zotero library (meaning)', true],
    ['primo', 'Library catalogue only', !!caps?.primo],
    ['proquest', 'ProQuest only', !!caps?.proquest],
  ]

  return (
    <Layout title="Search the literature">
      <form onSubmit={submit}>
        <fieldset>
          <legend>Query</legend>
          <table className="form">
            <tbody>
              <tr>
                <td>
                  <label htmlFor="q">Keywords:</label>
                </td>
                <td>
                  <input
                    id="q"
                    type="search"
                    size={58}
                    value={form.q ?? ''}
                    onChange={(e) => set('q', e.target.value)}
                    data-primary
                    autoFocus={!q}
                    placeholder='e.g. adtech "real-time bidding" GDPR'
                  />{' '}
                  <button type="submit" className="default">
                    Search
                  </button>
                </td>
              </tr>
              <tr>
                <td>
                  <label htmlFor="ask">Question:</label>
                </td>
                <td>
                  <input
                    id="ask"
                    type="text"
                    size={58}
                    value={form.ask ?? ''}
                    onChange={(e) => set('ask', e.target.value)}
                    placeholder="optional: the question in plain words, used to rank by meaning"
                  />
                </td>
              </tr>
            </tbody>
          </table>
        </fieldset>
        <details open={!!(url.source || url.domain_hint || url.start_year || url.end_year || url.exclude_local || url.zotero_only)}>
          <summary>Options</summary>
          <fieldset>
            <legend>Options</legend>
            <table className="form">
              <tbody>
                <tr>
                  <td>Field:</td>
                  <td>
                    <select value={form.domain_hint ?? 'auto'} onChange={(e) => set('domain_hint', e.target.value === 'auto' ? undefined : e.target.value)}>
                      <option value="auto">decide from the query</option>
                      <option value="law">law (adds law reviews and legal sources)</option>
                      <option value="general">general</option>
                    </select>
                  </td>
                </tr>
                <tr>
                  <td>Sources:</td>
                  <td>
                    <select value={form.source ?? 'all'} onChange={(e) => set('source', e.target.value === 'all' ? undefined : e.target.value)}>
                      {sources
                        .filter(([, , ok]) => ok)
                        .map(([v, label]) => (
                          <option key={v} value={v}>
                            {label}
                          </option>
                        ))}
                    </select>
                  </td>
                </tr>
                <tr>
                  <td>Years:</td>
                  <td>
                    from{' '}
                    <input type="number" min={1000} max={THIS_YEAR} value={form.start_year ?? ''} onChange={(e) => set('start_year', e.target.value ? +e.target.value : undefined)} />{' '}
                    to{' '}
                    <input type="number" min={1000} max={THIS_YEAR} value={form.end_year ?? ''} onChange={(e) => set('end_year', e.target.value ? +e.target.value : undefined)} />{' '}
                    <span className="note">(leave blank for any)</span>
                  </td>
                </tr>
                <tr>
                  <td>Results:</td>
                  <td>
                    <select value={form.limit ?? 10} onChange={(e) => set('limit', +e.target.value === 10 ? undefined : +e.target.value)}>
                      <option value={10}>10 from the library and 10 from elsewhere</option>
                      <option value={20}>20 from each</option>
                    </select>
                  </td>
                </tr>
                <tr>
                  <td>Ranking:</td>
                  <td>
                    <label className="block">
                      <input type="checkbox" checked={form.semantic ?? semanticDefault} onChange={(e) => set('semantic', e.target.checked)} /> rank by meaning
                      as well as words (reranker: {caps?.reranker ?? '…'})
                    </label>
                    <label className="block">
                      <input type="checkbox" checked={!!form.include_scite} onChange={(e) => set('include_scite', e.target.checked || undefined)} /> fetch scite
                      citation statements (slower)
                    </label>
                    {caps?.overton && (
                      <label className="block">
                        <input type="checkbox" checked={form.policy_counts ?? true} onChange={(e) => set('policy_counts', e.target.checked ? undefined : false)} /> count
                        citations in policy documents (Overton)
                      </label>
                    )}
                  </td>
                </tr>
                <tr>
                  <td>Library:</td>
                  <td>
                    <label className="block">
                      <input
                        type="checkbox"
                        checked={!!form.zotero_only}
                        onChange={(e) => setForm((f) => ({ ...f, zotero_only: e.target.checked || undefined, exclude_local: undefined }))}
                      />{' '}
                      only my Zotero library
                    </label>
                    <label className="block">
                      <input
                        type="checkbox"
                        checked={!!form.exclude_local}
                        onChange={(e) => setForm((f) => ({ ...f, exclude_local: e.target.checked || undefined, zotero_only: undefined }))}
                      />{' '}
                      only works not yet in my library
                    </label>
                  </td>
                </tr>
              </tbody>
            </table>
            <button type="submit">Search with these options</button>
          </fieldset>
        </details>
      </form>

      {!q && (
        <div className="box">
          <p>
            One query goes to every configured source at once — your Zotero library (by keyword and by meaning), OpenAlex,
            Semantic Scholar{caps?.dimensions && ', Dimensions'}
            {caps?.primo && ', the library catalogue'}
            {caps?.proquest && ', ProQuest'} — and the results are merged, de-duplicated and reranked. Legal queries switch on
            law sources automatically.
          </p>
          <p>
            Tick the box beside any result to put it on the <Link to="/marked">marked list</Link>, from which works can be
            exported as BibTeX, added to Zotero together, or used as seeds for related work.
          </p>
        </div>
      )}

      {isFetching && <Busy>Asking the sources{startedAt != null && ` (${((performance.now() - startedAt) / 1000).toFixed(1)} s)`}</Busy>}
      <ErrorLine error={error} />
      {data?.pending && <Busy>Comprehensive search continues. {data.fetch_job?.message}. This page checks for the complete results automatically.</Busy>}

      {data && !data.pending && !isFetching && (
        <>
          <p>
            {works.length === 0 ? (
              <>Nothing found for “{q}”.</>
            ) : (
              <>
                {library.length} in your library and {elsewhere.length} from elsewhere for “<strong>{q}</strong>”
                {url.ask && <> ranked against the question “{url.ask}”</>}.
              </>
            )}
          </p>
          {data.diagnostics && <Diagnostics d={data.diagnostics} seconds={took} />}
          {years.size > 1 && (
            <YearBars
              counts={Array.from(years.entries())}
              from={url.start_year}
              to={url.end_year}
              onPick={(y) => navigate({ to: '/', search: { ...url, start_year: y, end_year: y } })}
              caption="publication years of these results; click a bar to limit to that year"
            />
          )}
          <ListTools works={works} />
          {library.length > 0 && (
            <>
              <h3>In your library</h3>
              <WorkList works={library} query={q} />
            </>
          )}
          {elsewhere.length > 0 && (
            <>
              <h3>From elsewhere</h3>
              <WorkList works={elsewhere} query={q} start={library.length + 1} />
            </>
          )}
        </>
      )}

      <SavedSearches current={url} />
    </Layout>
  )
}
