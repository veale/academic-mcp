import { createRootRoute, createRoute, createRouter, Outlet, redirect } from '@tanstack/react-router'
import { LoginPage } from './routes/LoginPage'
import { SearchPage } from './routes/SearchPage'
import { ArticlePage } from './routes/ArticlePage'
import { StatusPage } from './routes/StatusPage'
import { FulltextPage } from './routes/FulltextPage'
import { CitationsPage } from './routes/CitationsPage'
import { PolicyPage } from './routes/PolicyPage'
import { BooksPage } from './routes/BooksPage'
import { MarkedPage } from './routes/MarkedPage'

function requireAuth() {
  if (localStorage.getItem('wa_logged_in') !== '1') {
    throw redirect({ to: '/login' })
  }
}

const str = (v: unknown) => (typeof v === 'string' && v.trim() ? v : undefined)
const bool = (v: unknown) => (v === true || v === 'true' ? true : v === false || v === 'false' ? false : undefined)
function int(v: unknown): number | undefined {
  const n = typeof v === 'number' ? v : typeof v === 'string' ? parseInt(v, 10) : NaN
  return Number.isFinite(n) ? n : undefined
}

const rootRoute = createRootRoute({ component: Outlet })

const loginRoute = createRoute({ getParentRoute: () => rootRoute, path: '/login', component: LoginPage })

export interface SearchPageParams {
  q?: string
  ask?: string
  semantic?: boolean
  zotero_only?: boolean
  exclude_local?: boolean
  include_scite?: boolean
  policy_counts?: boolean
  domain_hint?: string
  source?: string
  limit?: number
  start_year?: number
  end_year?: number
}

const indexRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/',
  beforeLoad: requireAuth,
  validateSearch: (s: Record<string, unknown>): SearchPageParams => ({
    q: str(s.q),
    ask: str(s.ask),
    semantic: bool(s.semantic),
    zotero_only: bool(s.zotero_only) || undefined,
    exclude_local: bool(s.exclude_local) || undefined,
    include_scite: bool(s.include_scite) || undefined,
    policy_counts: bool(s.policy_counts) === false ? false : undefined,
    domain_hint: s.domain_hint === 'law' || s.domain_hint === 'general' ? s.domain_hint : undefined,
    source: str(s.source),
    limit: int(s.limit),
    start_year: int(s.start_year),
    end_year: int(s.end_year),
  }),
  component: SearchPage,
})

export interface ArticleParams {
  doi?: string
  zotero_key?: string
  url?: string
  isbn?: string
  ref?: string
  document?: boolean
  q?: string
}

export const articleRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/article',
  beforeLoad: requireAuth,
  validateSearch: (s: Record<string, unknown>): ArticleParams => ({
    doi: str(s.doi),
    zotero_key: str(s.zotero_key),
    url: str(s.url),
    isbn: str(s.isbn),
    ref: str(s.ref),
    document: bool(s.document) || undefined,
    q: str(s.q),
  }),
  component: ArticlePage,
})

export interface FulltextParams {
  q?: string
  search_in?: string
  cites?: string
  like?: string
  types?: string
  start_year?: number
  end_year?: number
  sort?: string
  page?: number
}

const fulltextRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/fulltext',
  beforeLoad: requireAuth,
  validateSearch: (s: Record<string, unknown>): FulltextParams => ({
    q: str(s.q),
    search_in: str(s.search_in),
    cites: str(s.cites),
    like: str(s.like),
    types: str(s.types),
    start_year: int(s.start_year),
    end_year: int(s.end_year),
    sort: s.sort === 'citations' ? 'citations' : undefined,
    page: int(s.page),
  }),
  component: FulltextPage,
})

export interface CitationsParams {
  doi?: string
  tab?: 'in' | 'out' | 'related'
  keywords?: string
  keywords_in?: string
  start_year?: number
  end_year?: number
}

const citationsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/citations',
  beforeLoad: requireAuth,
  validateSearch: (s: Record<string, unknown>): CitationsParams => ({
    doi: str(s.doi),
    tab: s.tab === 'out' || s.tab === 'related' ? s.tab : s.tab === 'in' ? 'in' : undefined,
    keywords: str(s.keywords),
    keywords_in: s.keywords_in === 'full_text' ? 'full_text' : undefined,
    start_year: int(s.start_year),
    end_year: int(s.end_year),
  }),
  component: CitationsPage,
})

export interface PolicyParams {
  q?: string
  cites?: string
  country?: string
  source_type?: string
  start_year?: number
  end_year?: number
  page?: number
}

const policyRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/policy',
  beforeLoad: requireAuth,
  validateSearch: (s: Record<string, unknown>): PolicyParams => ({
    q: str(s.q),
    cites: str(s.cites),
    country: str(s.country),
    source_type: str(s.source_type),
    start_year: int(s.start_year),
    end_year: int(s.end_year),
    page: int(s.page),
  }),
  component: PolicyPage,
})

export interface BooksParams {
  q?: string
  start_year?: number
  end_year?: number
  free_only?: boolean
  order?: string
}

const booksRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/books',
  beforeLoad: requireAuth,
  validateSearch: (s: Record<string, unknown>): BooksParams => ({
    q: str(s.q),
    start_year: int(s.start_year),
    end_year: int(s.end_year),
    free_only: bool(s.free_only) || undefined,
    order: s.order === 'newest' ? 'newest' : undefined,
  }),
  component: BooksPage,
})

const markedRoute = createRoute({ getParentRoute: () => rootRoute, path: '/marked', beforeLoad: requireAuth, component: MarkedPage })
const statusRoute = createRoute({ getParentRoute: () => rootRoute, path: '/status', beforeLoad: requireAuth, component: StatusPage })
// The old address of the status page.
const healthRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/health',
  beforeLoad: () => {
    throw redirect({ to: '/status' })
  },
})

const routeTree = rootRoute.addChildren([
  loginRoute,
  indexRoute,
  articleRoute,
  fulltextRoute,
  citationsRoute,
  policyRoute,
  booksRoute,
  markedRoute,
  statusRoute,
  healthRoute,
])

export const router = createRouter({ routeTree, basepath: '/webapp' })

declare module '@tanstack/react-router' {
  interface Register {
    router: typeof router
  }
}
