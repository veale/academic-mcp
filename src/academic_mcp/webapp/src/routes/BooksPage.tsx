import { useEffect, useState, type FormEvent } from 'react'
import { Link, useNavigate, useSearch } from '@tanstack/react-router'
import { useQuery } from '@tanstack/react-query'
import { searchBooks, type BookRecord } from '../api/research'
import { Layout } from '../components/Layout'
import { useCapabilities } from '../lib/hooks'
import { Busy, ErrorLine, Tag, ZoteroAction } from '../components/Bits'
import { highlight } from '../lib/display'
import { authorLine, fromBook } from '../lib/works'
import { marked, useMarked } from '../lib/marked'
import type { BooksParams } from '../router'

function BookEntry({ b, q }: { b: BookRecord; q?: string }) {
  const w = fromBook(b)
  const isMarked = useMarked().some((m) => m.key === w.key)
  const [more, setMore] = useState(false)
  const desc = b.description || ''
  return (
    <li>
      <input type="checkbox" className="pick" checked={isMarked} onChange={() => marked.toggle(w)} aria-label={`Mark “${b.title}”`} />
      <span className="row">
        <strong>{highlight(b.title, q)}</strong>
      </span>
      <span className="row">
        {b.authors.length > 0 && <span className="byline">{authorLine(b.authors)}. </span>}
        {[b.publisher, b.published].filter(Boolean).join(', ')}
        {b.pages && <>, {b.pages} pages</>}.
      </span>
      <span className="row">
        {b.zotero_key && <Tag>in Zotero</Tag>}
        {b.public_domain && <Tag>public domain</Tag>}
        {b.viewability && b.viewability !== 'NO_PAGES' && <Tag>{b.viewability === 'ALL_PAGES' ? 'full view' : 'preview'}</Tag>}
        {b.isbns.length > 0 && <> ISBN {b.isbns.join(', ')}.</>}
        {b.categories.length > 0 && <> {b.categories.join('; ')}.</>}
      </span>
      {b.snippet && <blockquote>“{highlight(b.snippet.replace(/<[^>]+>/g, ''), q)}”</blockquote>}
      {desc && (
        <span className="row abstract">
          {more || desc.length < 420 ? desc : `${desc.slice(0, 400).replace(/\s+\S*$/, '')} …`}{' '}
          {desc.length >= 420 && (
            <button type="button" className="linkbutton" onClick={() => setMore((v) => !v)}>
              {more ? 'less' : 'more'}
            </button>
          )}
        </span>
      )}
      <span className="row actions">
        {b.isbns[0] && (
          <Link to="/article" search={{ isbn: b.isbns[0], q }} title="Fetch the book through every configured route">
            Read by ISBN
          </Link>
        )}
        {b.info_link && (
          <a href={b.info_link} target="_blank" rel="noreferrer">
            Google Books
          </a>
        )}
        {Object.entries(b.downloads ?? {}).map(([fmt, href]) => (
          <a key={fmt} href={href} target="_blank" rel="noreferrer">
            {fmt.toLowerCase()} download
          </a>
        ))}
        <ZoteroAction work={w} />
      </span>
    </li>
  )
}

export function BooksPage() {
  const url = useSearch({ from: '/books' })
  const navigate = useNavigate()
  const caps = useCapabilities()
  const [form, setForm] = useState<BooksParams>(url)
  useEffect(() => setForm(url), [url])
  const set = <K extends keyof BooksParams>(k: K, v: BooksParams[K]) => setForm((f) => ({ ...f, [k]: v }))

  const { data, isFetching, error } = useQuery({
    queryKey: ['books', url],
    queryFn: ({ signal }) =>
      searchBooks({ q: url.q!, start_year: url.start_year, end_year: url.end_year, free_only: url.free_only, order: url.order }, signal),
    enabled: !!url.q && caps?.google_books !== false,
    staleTime: 10 * 60_000,
  })

  function submit(e: FormEvent) {
    e.preventDefault()
    void navigate({ to: '/books', search: { ...form, q: form.q?.trim() || undefined } })
  }

  if (caps && !caps.google_books) {
    return (
      <Layout title="Books">
        <p>Book search uses Google Books, which is not enabled on this server (GOOGLE_BOOKS_API_KEY).</p>
      </Layout>
    )
  }

  return (
    <Layout title="Books (Google Books)">
      <form onSubmit={submit}>
        <fieldset>
          <legend>Find books, then read them by ISBN</legend>
          <label htmlFor="bq">Words:</label>{' '}
          <input id="bq" type="search" size={52} data-primary autoFocus={!url.q} value={form.q ?? ''} onChange={(e) => set('q', e.target.value)} placeholder='intitle:"data protection" inauthor:bygrave' />{' '}
          <button type="submit" className="default">
            Search
          </button>
          <p>
            Years <input type="number" value={form.start_year ?? ''} onChange={(e) => set('start_year', e.target.value ? +e.target.value : undefined)} /> to{' '}
            <input type="number" value={form.end_year ?? ''} onChange={(e) => set('end_year', e.target.value ? +e.target.value : undefined)} /> ·{' '}
            <label>
              <input type="checkbox" checked={!!form.free_only} onChange={(e) => set('free_only', e.target.checked || undefined)} /> free to read only
            </label>{' '}
            · order by{' '}
            <select value={form.order ?? 'relevance'} onChange={(e) => set('order', e.target.value === 'newest' ? 'newest' : undefined)}>
              <option value="relevance">relevance</option>
              <option value="newest">newest</option>
            </select>
          </p>
          <p className="note">
            Google's operators work here: intitle:, inauthor:, inpublisher:, subject:, isbn:. Reading by ISBN tries every
            route the server has for books, starting with your Zotero library.
          </p>
        </fieldset>
      </form>
      {isFetching && <Busy>Searching Google Books</Busy>}
      <ErrorLine error={error} />
      {data?.error && <p className="error">{data.error}</p>}
      {data && !data.error && !isFetching && (
        <>
          <p>
            About {data.total.toLocaleString()} books; the first {data.results.length} are listed.
          </p>
          <ol className="works">
            {data.results.map((b) => (
              <BookEntry key={b.id} b={b} q={url.q} />
            ))}
          </ol>
        </>
      )}
    </Layout>
  )
}
