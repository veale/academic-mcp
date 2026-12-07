import { useEffect, useState, type FormEvent } from 'react'
import { Link, useNavigate, useSearch } from '@tanstack/react-router'
import { useQuery } from '@tanstack/react-query'
import { searchPolicy, type PolicyDocument } from '../api/research'
import { Layout } from '../components/Layout'
import { useCapabilities } from '../lib/hooks'
import { Busy, ErrorLine, Pager, Tag, ZoteroAction } from '../components/Bits'
import { highlight } from '../lib/display'
import { workKey, type Work } from '../lib/works'
import type { PolicyParams } from '../router'

function asWork(d: PolicyDocument): Work {
  const year = parseInt(d.published_on.slice(0, 4), 10) || null
  return {
    key: workKey(null, d.title, year),
    title: d.title,
    authors: d.authors,
    year,
    venue: d.source_title,
    doi: null,
    isbns: [],
    work_type: 'report',
    abstract: d.description,
    in_zotero: false,
    zotero_key: null,
    url: d.document_url || d.pdf_url,
    citations: d.citation_count,
    fcr: null,
    retracted: false,
    open_access: true,
    found_in: ['overton'],
    passages: [],
    policy_citations: null,
    scite: null,
    reference_note: null,
    container_title: null,
    extra: [],
  }
}

function PolicyEntry({ d, q }: { d: PolicyDocument; q?: string }) {
  const read = d.pdf_url || d.document_url
  const mentions = d.mentions.filter((m) => m.text)
  return (
    <li>
      <span className="row">
        <strong>
          {d.overton_url ? (
            <a href={d.overton_url} target="_blank" rel="noreferrer">
              {highlight(d.title, q)}
            </a>
          ) : (
            highlight(d.title, q)
          )}
        </strong>
        {d.translated_title && d.translated_title !== d.title && <> (“{d.translated_title}”)</>}
      </span>
      <span className="row">
        <em>{d.source_title}</em>
        {d.country && <>, {d.country}</>}
        {d.published_on && <>, {d.published_on}</>}
        {d.source_type && <> ({d.source_type})</>}.
        {d.authors.length > 0 && <> By {d.authors.slice(0, 4).join(', ')}{d.authors.length > 4 && ' et al.'}.</>}
      </span>
      <span className="row">
        {d.citation_count > 0 && <Tag>cited by {d.citation_count} policy document{d.citation_count === 1 ? '' : 's'}</Tag>}
        {d.topics.slice(0, 4).map((t) => (
          <Tag key={t}>{t}</Tag>
        ))}
      </span>
      {d.description && <span className="row abstract">{highlight(d.description, q)}</span>}
      {mentions.slice(0, 2).map((m, i) => (
        <blockquote key={i}>
          “{highlight(m.text, q)}”{m.page && <> (page {m.page})</>}
        </blockquote>
      ))}
      {d.scholarly_refs.length > 0 && (
        <details>
          <summary>
            Cites {d.scholarly_refs.length} scholarly work{d.scholarly_refs.length === 1 ? '' : 's'}
            {d.scholarly_refs.some((r) => r.in_zotero) && <> ({d.scholarly_refs.filter((r) => r.in_zotero).length} in your library)</>}
          </summary>
          <ul>
            {d.scholarly_refs.map((r) => (
              <li key={r.doi}>
                {r.title ?? r.doi}
                {r.journal && <em>, {r.journal}</em>} —{' '}
                <Link to="/article" search={{ doi: r.doi }}>
                  read
                </Link>{' '}
                · <Link to="/citations" search={{ doi: r.doi }}>citations</Link>
                {r.in_zotero && (
                  <>
                    {' '}
                    <Tag>in Zotero</Tag>
                  </>
                )}
              </li>
            ))}
          </ul>
        </details>
      )}
      <span className="row actions">
        {read && (
          <Link to="/article" search={{ url: read, document: true, q }}>
            Read here
          </Link>
        )}
        {d.document_url && (
          <a href={d.document_url} target="_blank" rel="noreferrer">
            Publisher's page
          </a>
        )}
        {d.pdf_url && (
          <a href={d.pdf_url} target="_blank" rel="noreferrer">
            PDF
          </a>
        )}
        <ZoteroAction work={asWork(d)} />
      </span>
    </li>
  )
}

export function PolicyPage() {
  const url = useSearch({ from: '/policy' })
  const navigate = useNavigate()
  const caps = useCapabilities()
  const [form, setForm] = useState<PolicyParams>(url)
  useEffect(() => setForm(url), [url])
  const set = <K extends keyof PolicyParams>(k: K, v: PolicyParams[K]) => setForm((f) => ({ ...f, [k]: v }))
  const page = url.page ?? 1
  const ready = !!(url.q || url.cites)

  const { data, isFetching, error } = useQuery({
    queryKey: ['policy', url],
    queryFn: ({ signal }) =>
      searchPolicy(
        {
          q: url.q,
          cites_doi: url.cites,
          country: url.country,
          source_type: url.source_type,
          start_year: url.start_year,
          end_year: url.end_year,
          page,
        },
        signal,
      ),
    enabled: ready && caps?.overton !== false,
    staleTime: 10 * 60_000,
  })

  function submit(e: FormEvent) {
    e.preventDefault()
    void navigate({ to: '/policy', search: { ...form, q: form.q?.trim() || undefined, cites: form.cites?.trim() || undefined, page: undefined } })
  }

  if (caps && !caps.overton) {
    return (
      <Layout title="Policy documents">
        <p>Policy search needs an Overton API key (OVERTON_API_KEY), and none is configured on this server.</p>
      </Layout>
    )
  }

  return (
    <Layout title="Policy documents (Overton)">
      <form onSubmit={submit}>
        <fieldset>
          <legend>Search government, parliamentary, regulatory and think-tank documents</legend>
          <table className="form">
            <tbody>
              <tr>
                <td>
                  <label htmlFor="pq">Words:</label>
                </td>
                <td>
                  <input id="pq" type="search" size={52} data-primary autoFocus={!ready} value={form.q ?? ''} onChange={(e) => set('q', e.target.value)} placeholder='"age assurance" OR "age verification"' />{' '}
                  <button type="submit" className="default">
                    Search
                  </button>
                </td>
              </tr>
              <tr>
                <td>
                  <label htmlFor="pc">Citing DOI:</label>
                </td>
                <td>
                  <input id="pc" type="text" size={40} value={form.cites ?? ''} onChange={(e) => set('cites', e.target.value || undefined)} placeholder="documents that cite this work" />
                </td>
              </tr>
              <tr>
                <td>Publisher:</td>
                <td>
                  country <input type="text" size={8} value={form.country ?? ''} onChange={(e) => set('country', e.target.value || undefined)} placeholder="UK, EU, IGO" /> · kind{' '}
                  <select value={form.source_type ?? ''} onChange={(e) => set('source_type', e.target.value || undefined)}>
                    <option value="">any</option>
                    <option value="government">government</option>
                    <option value="igo">intergovernmental</option>
                    <option value="think tank">think tank</option>
                    <option value="other">other</option>
                  </select>{' '}
                  · years <input type="number" value={form.start_year ?? ''} onChange={(e) => set('start_year', e.target.value ? +e.target.value : undefined)} /> to{' '}
                  <input type="number" value={form.end_year ?? ''} onChange={(e) => set('end_year', e.target.value ? +e.target.value : undefined)} />
                </td>
              </tr>
            </tbody>
          </table>
        </fieldset>
      </form>

      {isFetching && <Busy>Searching Overton</Busy>}
      <ErrorLine error={error} />
      {data?.error && <p className="error">{data.error}</p>}
      {data && !data.error && !isFetching && (
        <>
          <p>
            {data.total.toLocaleString()} document{data.total === 1 ? '' : 's'}
            {url.cites && <> citing {url.cites}</>}.
          </p>
          <ol className="works" start={(page - 1) * 20 + 1}>
            {data.documents.map((d) => (
              <PolicyEntry key={d.policy_document_id} d={d} q={url.q} />
            ))}
          </ol>
          <Pager page={page} pages={data.pages} onPage={(p) => navigate({ to: '/policy', search: { ...url, page: p === 1 ? undefined : p } })} />
        </>
      )}
    </Layout>
  )
}
