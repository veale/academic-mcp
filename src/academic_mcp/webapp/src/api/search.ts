import { apiFetch } from './client'

export interface ScitePayload {
  supporting: number
  contrasting: number
  mentioning: number
  citing: number
  total: number
  retracted: boolean
}

export interface SearchResult {
  title: string
  authors: string[]
  year: string | number | null
  doi: string | null
  zotero_key: string | null
  abstract: string | null
  citations: number | null
  venue: string | null
  found_in: string[]
  in_zotero: boolean
  has_oa_pdf: boolean
  s2_id: string | null
  url: string | null
  work_type: string | null
  container_title: string | null
  reference_note: string | null
  semantic_snippets: string[]
  zotero_library_type: string | null
  zotero_group_id: number | null
  semantic_similarity: number | null
  semantic_zotero_score: number | null
  scite_adjust: number | null
  primo_proxy_url: string | null
  primo_oa_url: string | null
  scite: ScitePayload | null
  isbns?: string[]
  lexical_score?: number | null
  openalex_id?: string | null
  policy_citations?: number | null
  dimensions_id?: string | null
  fcr?: number | null
  rcr?: number | null
  recent_citations?: number | null
  retracted?: boolean | null
  dimensions_adjust?: number | null
}

export interface SearchDiagnostics {
  domain?: string
  law_auto_reason?: string
  timings?: Record<string, number>
  counts?: Record<string, number>
  merged?: number
}

export interface SearchResponse {
  results: SearchResult[]
  query: string
  diagnostics?: SearchDiagnostics | null
  pending?: boolean
  fetch_job?: { id: string; state: string; elapsed_seconds: number; message: string } | null
}

export interface SearchParams {
  q: string
  semantic_query?: string
  limit?: number
  zotero_only?: boolean
  exclude_local?: boolean
  semantic?: boolean
  include_scite?: boolean
  domain_hint?: string
  source?: string
  policy_counts?: boolean
  start_year?: number
  end_year?: number
  venue?: string
}

export async function searchPapers(params: SearchParams, signal?: AbortSignal): Promise<SearchResponse> {
  const qs = new URLSearchParams()
  qs.set('q', params.q)
  if (params.semantic_query) qs.set('semantic_query', params.semantic_query)
  if (params.exclude_local) qs.set('exclude_local', 'true')
  if (params.source && params.source !== 'all') qs.set('source', params.source)
  if (params.policy_counts === false) qs.set('policy_counts', 'false')
  if (params.limit !== undefined) qs.set('limit', String(params.limit))
  if (params.zotero_only) qs.set('zotero_only', 'true')
  // Always send the explicit value so the user can actually turn semantic OFF
  // (the server otherwise defaults it ON).
  if (params.semantic != null) qs.set('semantic', String(params.semantic))
  else qs.set('semantic', 'true')
  if (params.include_scite) qs.set('include_scite', 'true')
  if (params.domain_hint) qs.set('domain_hint', params.domain_hint)
  if (params.start_year != null) qs.set('start_year', String(params.start_year))
  if (params.end_year != null) qs.set('end_year', String(params.end_year))
  if (params.venue) qs.set('venue', params.venue)
  return apiFetch<SearchResponse>(`/search?${qs}`, { signal })
}

export async function searchInCitations(
  doi: string,
  q: string,
  direction: 'in' | 'out' = 'out',
  limit = 25,
): Promise<SearchResponse> {
  const qs = new URLSearchParams({ doi, q, direction, limit: String(limit) })
  return apiFetch<SearchResponse>(`/citations/search?${qs}`)
}
