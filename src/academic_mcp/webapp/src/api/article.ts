import { apiFetch } from './client'

export interface ArticleViewers {
  pdf: boolean
  html: boolean
  text: boolean
}

export interface ArticleMeta {
  doi: string
  cache_key: string
  source: string
  word_count: number
  section_count: number
  section_detection: string
  metadata: Record<string, unknown>
  viewers: ArticleViewers
  error: string | null
  failure_hints: string[]
  browser_acquisition?: { id: string; state: string; [k: string]: unknown } | null
  identity?: Record<string, unknown> | null
  content_warnings?: string[]
  rejected_sources?: Array<Record<string, unknown>>
  truncated?: boolean
  pending?: boolean
  fetch_job?: { id: string; state: string; elapsed_seconds: number; message: string } | null
}

export interface ArticleSection {
  title: string
  char_start: number
  char_end: number
  level: number
  keywords: string[]
  word_count: number
  is_infill: boolean
}

export interface ArticleText {
  doi: string
  cache_key: string
  text: string
  sections: ArticleSection[]
  section_detection: string
  word_count: number
  content_hash: string
}

export interface Rect {
  x0: number
  y0: number
  x1: number
  y1: number
}

export interface PageRects {
  page: number
  rects: Rect[]
}

export interface HighlightChunk {
  score: number
  char_start: number
  char_end: number
  snippet: string
  page_rects: PageRects[]
  match_type: 'semantic' | 'lexical'
}

export interface HighlightsResponse {
  cache_key: string
  content_hash: string
  chunks: HighlightChunk[]
  page_dimensions: Record<number, [number, number]>
}

export interface ArticleIdentifier {
  doi?: string
  zotero_key?: string
  url?: string
  isbn?: string
  ref?: string
  document?: boolean
  use_proxy?: boolean
}

export async function fetchArticleMeta(id: ArticleIdentifier): Promise<ArticleMeta> {
  const qs = new URLSearchParams()
  // Always send every identifier we have — short-DOI resolution can mismatch
  // SQLite, so the zotero_key is the most reliable way to find the PDF.
  if (id.doi) qs.set('doi', id.doi)
  if (id.zotero_key) qs.set('zotero_key', id.zotero_key)
  if (id.url) qs.set('url', id.url)
  if (id.isbn) qs.set('isbn', id.isbn)
  if (id.ref) qs.set('ref', id.ref)
  if (id.document) qs.set('document', 'true')
  if (id.use_proxy) qs.set('use_proxy', 'true')
  return apiFetch<ArticleMeta>(`/article?${qs}`)
}

export async function fetchArticleText(cacheKey: string): Promise<ArticleText> {
  return apiFetch<ArticleText>(`/article/text?cache_key=${encodeURIComponent(cacheKey)}`)
}

export async function fetchHighlights(
  cacheKey: string,
  q: string,
  k = 20,
  zoteroKey?: string,
): Promise<HighlightsResponse> {
  const qs = new URLSearchParams({ cache_key: cacheKey, q, k: String(k) })
  if (zoteroKey) qs.set('zotero_key', zoteroKey)
  return apiFetch<HighlightsResponse>(`/article/highlights?${qs}`)
}

export function articleHtmlUrl(cacheKey: string): string {
  return `/webapp/api/article/html?cache_key=${encodeURIComponent(cacheKey)}`
}

export function articlePdfUrl(cacheKey: string): string {
  return `/webapp/api/article/pdf?cache_key=${encodeURIComponent(cacheKey)}`
}
