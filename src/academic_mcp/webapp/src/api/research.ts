import { apiFetch } from './client'
import type { SearchResult } from './search'

export interface Capabilities {
  dimensions: boolean
  overton: boolean
  google_books: boolean
  proquest: boolean
  heinonline: boolean
  primo: boolean
  core: boolean
  fallback_service: boolean
  semantic_default: boolean
  reranker: string
}

export const fetchCapabilities = () => apiFetch<Capabilities>('/capabilities')

export interface AcquisitionJob {
  id: string
  doi: string | null
  url: string
  state: string
  worker: string | null
  age_seconds: number
  message: string
}
export interface AcquisitionStatus {
  counts: Record<string, number>
  jobs: AcquisitionJob[]
  blocked_by: AcquisitionJob[]
  message: string
}
export const fetchAcquisition = () => apiFetch<AcquisitionStatus>('/acquisition')
export const controlAcquisition = (id: string, action: 'defer' | 'resume' | 'cancel') =>
  apiFetch<AcquisitionJob>(`/acquisition/${encodeURIComponent(id)}`, { method: 'POST', body: JSON.stringify({ action }) })

// ── Dimensions full text ────────────────────────────────────────────────

export interface FulltextParams {
  q?: string
  cites_doi?: string
  similar_to?: string
  search_in?: string
  types?: string[]
  start_year?: number
  end_year?: number
  sort?: string
  by_year?: boolean
  limit?: number
  offset?: number
}

export interface FulltextResponse {
  total: number
  offset: number
  results: SearchResult[]
  by_year: Array<[number, number]>
  folded: number
  error: string | null
}

function qs(params: Record<string, unknown>): string {
  const out = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null || v === '' || v === false) continue
    out.set(k, Array.isArray(v) ? v.join(',') : String(v))
  }
  return out.toString()
}

export const searchFulltext = (p: FulltextParams, signal?: AbortSignal) =>
  apiFetch<FulltextResponse>(`/fulltext?${qs({ ...p })}`, { signal })

// ── Citations (OpenAlex + Dimensions, merged) ───────────────────────────

export interface CitationItem {
  title: string
  doi: string | null
  openalex_id: string | null
  authors: string[]
  year: number | null
  venue: string | null
  cited_by_count: number
  abstract: string | null
  in_zotero: boolean
  sources: string[]
  work_type: string | null
  fcr: number | null
  isbns: string[]
}

export interface CitationsResult {
  doi: string
  direction: 'citations' | 'references'
  total: number
  items: CitationItem[]
  dropped: number
  error: string | null
  totals: Record<string, number>
  notes: string[]
}

export interface CitationParams {
  doi: string
  direction: 'in' | 'out'
  keywords?: string
  keywords_in?: string
  start_year?: number
  end_year?: number
  limit?: number
}

export const fetchCitations = (p: CitationParams, signal?: AbortSignal) =>
  apiFetch<CitationsResult>(`/citations?${qs({ ...p })}`, { signal })

export interface RelatedWork {
  openalex_id: string
  title: string
  doi: string | null
  authors: string[]
  year: number | null
  venue: string | null
  cited_by_count: number
  abstract: string | null
  in_zotero: boolean
  shared_references: number
  shared_citers: number
}

export const fetchRelated = (dois: string[], signal?: AbortSignal) =>
  apiFetch<{ seeds: string[]; unresolved_seeds: string[]; items: RelatedWork[]; error: string | null }>(
    `/discover?${qs({ dois })}`,
    { signal },
  )

export interface PaperSummary {
  in_zotero?: boolean
  paper: {
    identifier: string
    title: string
    doi: string | null
    authors: string[]
    year: number | string | null
    venue: string | null
    citation_count: number | null
    reference_count: number | null
    abstract: string | null
    tldr: string | null
    pdf_urls: Array<{ url: string; source: string }>
    is_oa: boolean
    oa_type: string | null
    oa_container: string | null
  }
  dimensions: {
    id: string
    times_cited: number | null
    recent_citations: number | null
    fcr: number | null
    retracted: boolean
    isbns: string[]
    book_doi: string
    book_title: string
    type: string
  } | null
  policy_uptake: string | null
}

export const fetchPaperSummary = (doi: string) =>
  apiFetch<PaperSummary>(`/paper/summary?${qs({ doi })}`)

// ── Policy (Overton) ────────────────────────────────────────────────────

export interface PolicyMention {
  text: string
  page: string | null
  pdf_url: string | null
  doi: string | null
  contexts: Array<[string, string | null]>
}

export interface PolicyDocument {
  policy_document_id: string
  title: string
  translated_title: string
  source_id: string
  source_title: string
  country: string
  source_type: string
  published_on: string
  authors: string[]
  document_url: string
  pdf_url: string
  overton_url: string
  description: string
  topics: string[]
  citation_count: number
  mentions: PolicyMention[]
  scholarly_refs: Array<{ doi: string; title: string | null; journal: string | null; in_zotero: boolean }>
}

export interface PolicyParams {
  q?: string
  cites_doi?: string
  id?: string
  country?: string
  source_type?: string
  start_year?: number
  end_year?: number
  page?: number
}

export const searchPolicy = (p: PolicyParams, signal?: AbortSignal) =>
  apiFetch<{ total: number; page: number; pages: number; documents: PolicyDocument[]; error: string | null }>(
    `/policy?${qs({ ...p })}`,
    { signal },
  )

// ── Books (Google Books) ────────────────────────────────────────────────

export interface BookRecord {
  id: string
  title: string
  authors: string[]
  publisher: string
  published: string
  year: number | null
  isbns: string[]
  pages: number | null
  categories: string[]
  language: string
  description: string
  snippet: string
  viewability: string
  public_domain: boolean
  downloads: Record<string, string>
  info_link: string
  zotero_key: string | null
}

export const searchBooks = (
  p: { q: string; start_year?: number; end_year?: number; free_only?: boolean; order?: string },
  signal?: AbortSignal,
) => apiFetch<{ total: number; results: BookRecord[]; error: string | null }>(`/books?${qs({ ...p })}`, { signal })

// ── Export and Zotero ───────────────────────────────────────────────────

export const exportCitations = (dois: string[], fmt: 'bibtex' | 'csl-json' = 'bibtex') =>
  apiFetch<{ text: string; unresolved: string[] }>(`/export?${qs({ dois, fmt })}`)

export interface SaveItem {
  doi?: string | null
  title?: string
  authors?: string[]
  year?: string | number | null
  venue?: string | null
  work_type?: string | null
}

export interface SaveResult {
  items: Array<{ doi: string | null; title: string | null; status: string; zotero_key: string | null; reason: string | null }>
  saved: number
  skipped: number
  failed: number
  error: string | null
}

export const saveToZotero = (items: SaveItem[]) =>
  apiFetch<SaveResult>('/zotero/save', { method: 'POST', body: JSON.stringify({ items }) })

// ── Status ──────────────────────────────────────────────────────────────

export interface ProbeResult {
  name: string
  status: 'ok' | 'fail' | 'skipped'
  seconds: number
  detail: string
}

export interface HealthReport {
  ran_at: string | null
  full: boolean
  results: ProbeResult[]
}

export const fetchLastHealth = () => apiFetch<HealthReport>('/sources/health')
export const runHealth = (full: boolean) =>
  apiFetch<HealthReport>('/sources/health/run', { method: 'POST', body: JSON.stringify({ full }) })

export interface FeedbackRow {
  id: string
  created_at: string
  updated_at: string
  status: string
  category: string
  severity: string
  summary: string
  tool_name: string | null
}

export const fetchFeedback = (status = 'open') => apiFetch<FeedbackRow[]>(`/feedback?${qs({ status })}`)
