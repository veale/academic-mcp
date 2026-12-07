import { Fragment, useEffect, useState, type ReactNode } from 'react'
import { Link, useNavigate } from '@tanstack/react-router'
import { useCapabilities } from '../lib/hooks'
import { logout } from '../api/auth'
import { useMarked } from '../lib/marked'

type NavTo = '/' | '/fulltext' | '/citations' | '/policy' | '/books' | '/marked' | '/status'

const SHORTCUTS: Array<[string, NavTo, string]> = [
  ['s', '/', 'Search'],
  ['f', '/fulltext', 'Full text'],
  ['c', '/citations', 'Citations'],
  ['p', '/policy', 'Policy'],
  ['b', '/books', 'Books'],
  ['m', '/marked', 'Marked'],
  ['t', '/status', 'Status'],
]

function typing(e: KeyboardEvent) {
  const t = e.target as HTMLElement | null
  return !!t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))
}

/** Single-key navigation when no field has focus; "/" jumps to the main field. */
function useShortcutsImpl(onHelp: () => void) {
  const navigate = useNavigate()
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.metaKey || e.ctrlKey || e.altKey || typing(e)) return
      if (e.key === '/') {
        const el = document.querySelector<HTMLElement>('[data-primary]')
        if (el) {
          e.preventDefault()
          el.focus()
          if (el instanceof HTMLInputElement) el.select()
        }
        return
      }
      if (e.key === '?') return onHelp()
      const hit = SHORTCUTS.find(([k]) => k === e.key)
      if (hit) {
        e.preventDefault()
        void navigate({ to: hit[1] })
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [navigate, onHelp])
}

export function NavBar() {
  const caps = useCapabilities()
  const navigate = useNavigate()
  const markedCount = useMarked().length
  const items: Array<[NavTo, string, boolean]> = [
    ['/', 'Search', true],
    ['/fulltext', 'Full text', !!caps?.dimensions],
    ['/citations', 'Citations', true],
    ['/policy', 'Policy', !!caps?.overton],
    ['/books', 'Books', !!caps?.google_books],
    ['/marked', `Marked (${markedCount})`, true],
    ['/status', 'Status', true],
  ]
  async function signOut() {
    await logout().catch(() => undefined)
    localStorage.removeItem('wa_logged_in')
    await navigate({ to: '/login' })
  }
  return (
    <nav className="bar">
      [{' '}
      {items
        .filter(([, , show]) => show)
        .map(([to, label], i) => (
          <Fragment key={to}>
            {i > 0 && <span className="sep">|</span>}
            <Link to={to} activeOptions={{ exact: true, includeSearch: false }} activeProps={{ style: { fontWeight: 'bold', textDecoration: 'none' } }}>
              {label}
            </Link>
          </Fragment>
        ))}{' '}
      ]{' '}
      <button type="button" className="linkbutton" onClick={signOut}>
        Sign out
      </button>
    </nav>
  )
}

export function Layout({ title, children, wide }: { title: string; children: ReactNode; wide?: boolean }) {
  const [help, setHelp] = useState(false)
  const caps = useCapabilities()
  useShortcutsImpl(() => setHelp((v) => !v))
  useEffect(() => {
    document.title = `${title} — Academic MCP`
  }, [title])
  return (
    <div className={wide ? 'page wide' : 'page'}>
      <header>
        <div className="masthead">
          <h1>
            <Link to="/">Academic MCP</Link>
          </h1>
          <span className="motto">a reading room for the scholarly record</span>
        </div>
        <NavBar />
        <hr className="double" />
      </header>
      <main>
        <h2>{title}</h2>
        {children}
      </main>
      <footer className="colophon">
        <hr />
        {help ? (
          <table className="grid">
            <caption className="note">Keyboard (when no field has focus)</caption>
            <tbody>
              <tr>
                <td><kbd>/</kbd></td>
                <td>jump to the main field</td>
              </tr>
              {SHORTCUTS.map(([k, , label]) => (
                <tr key={k}>
                  <td><kbd>{k}</kbd></td>
                  <td>{label}</td>
                </tr>
              ))}
              <tr>
                <td><kbd>?</kbd></td>
                <td>show or hide this table</td>
              </tr>
            </tbody>
          </table>
        ) : null}
        <address>
          Sources: your Zotero library, OpenAlex, Semantic Scholar, Crossref, Unpaywall, scite
          {[
            caps?.core && 'CORE',
            caps?.dimensions && 'Dimensions',
            caps?.overton && 'Overton',
            caps?.google_books && 'Google Books',
            caps?.primo && 'the library catalogue',
            caps?.proquest && 'ProQuest',
            caps?.heinonline && 'HeinOnline',
          ]
            .filter(Boolean)
            .map((s) => `, ${s}`)
            .join('')}
          . Press <kbd>?</kbd> for keyboard commands.
        </address>
      </footer>
    </div>
  )
}

/** Keyboard navigation for pages that do not use the Layout (the reader). */
export function Shortcuts() {
  useShortcutsImpl(() => undefined)
  return null
}
