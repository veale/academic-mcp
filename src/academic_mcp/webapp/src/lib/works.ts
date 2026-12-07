/**
 * One shape for every bibliographic row the interface shows: search hits,
 * Dimensions full-text hits, citing works, references, related work and
 * Google Books records all become a Work, so one component renders them and
 * one marked list can hold any of them.
 */

import type { SearchResult } from '../api/search'
import type { BookRecord, CitationItem, RelatedWork } from '../api/research'

export interface Work {
  key: string
  title: string
  authors: string[]
  year: number | null
  venue: string | null
  doi: string | null
  isbns: string[]
  work_type: string | null
  abstract: string | null
  in_zotero: boolean
  zotero_key: string | null
  zotero_library_type?: string | null
  zotero_group_id?: number | null
  url: string | null
  citations: number | null
  fcr: number | null
  retracted: boolean
  open_access: boolean
  found_in: string[]
  passages: string[]
  policy_citations: number | null
  scite: SearchResult['scite']
  reference_note: string | null
  container_title: string | null
  extra: string[]
}

function toYear(v: unknown): number | null {
  const n = typeof v === 'number' ? v : parseInt(String(v ?? ''), 10)
  return Number.isFinite(n) ? n : null
}

export function workKey(doi: string | null, title: string, year: number | null): string {
  if (doi) return `doi:${doi.toLowerCase()}`
  return `t:${title.toLowerCase().replace(/\W+/g, ' ').trim()}|${year ?? ''}`
}

const blank = {
  isbns: [] as string[],
  abstract: null,
  in_zotero: false,
  zotero_key: null,
  url: null,
  citations: null,
  fcr: null,
  retracted: false,
  open_access: false,
  found_in: [] as string[],
  passages: [] as string[],
  policy_citations: null,
  scite: null,
  reference_note: null,
  container_title: null,
  extra: [] as string[],
}

export function fromSearch(r: SearchResult): Work {
  const year = toYear(r.year)
  return {
    ...blank,
    key: workKey(r.doi, r.title, year),
    title: r.title,
    authors: r.authors ?? [],
    year,
    venue: r.venue,
    doi: r.doi,
    isbns: r.isbns ?? [],
    work_type: r.work_type,
    abstract: r.abstract,
    in_zotero: r.in_zotero,
    zotero_key: r.zotero_key,
    zotero_library_type: r.zotero_library_type,
    zotero_group_id: r.zotero_group_id,
    url: r.url,
    citations: r.citations,
    fcr: r.fcr ?? null,
    retracted: !!(r.retracted || r.scite?.retracted),
    open_access: r.has_oa_pdf,
    found_in: r.found_in ?? [],
    passages: r.semantic_snippets ?? [],
    policy_citations: r.policy_citations ?? null,
    scite: r.scite,
    reference_note: r.reference_note,
    container_title: r.container_title,
  }
}

export function fromCitation(c: CitationItem): Work {
  return {
    ...blank,
    key: workKey(c.doi, c.title, c.year),
    title: c.title,
    authors: c.authors ?? [],
    year: c.year,
    venue: c.venue,
    doi: c.doi,
    isbns: c.isbns ?? [],
    work_type: c.work_type,
    abstract: c.abstract,
    in_zotero: c.in_zotero,
    citations: c.cited_by_count,
    fcr: c.fcr,
    found_in: c.sources ?? [],
  }
}

export function fromRelated(r: RelatedWork): Work {
  const extra: string[] = []
  if (r.shared_references) extra.push(`shares ${r.shared_references} reference${r.shared_references === 1 ? '' : 's'}`)
  if (r.shared_citers) extra.push(`cited alongside by ${r.shared_citers} work${r.shared_citers === 1 ? '' : 's'}`)
  return {
    ...blank,
    key: workKey(r.doi, r.title, r.year),
    title: r.title,
    authors: r.authors ?? [],
    year: r.year,
    venue: r.venue,
    doi: r.doi,
    work_type: null,
    abstract: r.abstract,
    in_zotero: r.in_zotero,
    citations: r.cited_by_count,
    extra,
  }
}

export function fromBook(b: BookRecord): Work {
  return {
    ...blank,
    key: b.isbns[0] ? `isbn:${b.isbns[0]}` : workKey(null, b.title, b.year),
    title: b.title,
    authors: b.authors ?? [],
    year: b.year,
    venue: b.publisher || null,
    doi: null,
    isbns: b.isbns ?? [],
    work_type: 'book',
    abstract: b.description || null,
    in_zotero: !!b.zotero_key,
    zotero_key: b.zotero_key,
    url: b.info_link || null,
    open_access: b.public_domain,
  }
}

/** Human label for a work type, across OpenAlex, Crossref, Dimensions and Zotero spellings. */
export function typeLabel(t: string | null): string | null {
  if (!t) return null
  const map: Record<string, string> = {
    'journal-article': 'article', article: 'article', journalarticle: 'article',
    'proceedings-article': 'conference paper', proceeding: 'conference paper', conferencepaper: 'conference paper',
    'book-chapter': 'chapter', chapter: 'chapter', booksection: 'chapter',
    book: 'book', 'edited-book': 'edited book', edited_book: 'edited book', monograph: 'monograph',
    'reference-book': 'reference book', dataset: 'dataset',
    dissertation: 'thesis', thesis: 'thesis', report: 'report',
    'posted-content': 'preprint', preprint: 'preprint',
    'review-article': 'review', review: 'review', standard: 'standard',
    case: 'case', statute: 'legislation', bill: 'bill', hearing: 'hearing',
    newspaperarticle: 'news', magazinearticle: 'magazine', blogpost: 'blog post',
    webpage: 'web page', manuscript: 'manuscript', document: 'document',
  }
  return map[t.toLowerCase()] ?? t.replace(/[-_]/g, ' ').toLowerCase()
}

export function isPart(w: Work): boolean {
  const t = (w.work_type ?? '').toLowerCase()
  return t === 'book-chapter' || t === 'chapter' || t === 'booksection' || t === 'reference-entry'
}

export function authorLine(authors: string[], max = 4): string {
  if (authors.length === 0) return ''
  if (authors.length <= max) {
    return authors.length === 1 ? authors[0] : `${authors.slice(0, -1).join(', ')} and ${authors[authors.length - 1]}`
  }
  return `${authors.slice(0, max).join(', ')} et al.`
}

export const SOURCE_NAMES: Record<string, string> = {
  openalex: 'OpenAlex',
  openalex_law: 'OpenAlex (law)',
  semantic_scholar: 'Semantic Scholar',
  s2: 'Semantic Scholar',
  crossref: 'Crossref',
  dimensions: 'Dimensions',
  zotero: 'Zotero',
  semantic_zotero: 'Zotero (semantic)',
  zotero_semantic: 'Zotero (semantic)',
  primo: 'library catalogue',
  proquest: 'ProQuest',
  core: 'CORE',
  heinonline: 'HeinOnline',
  google_books: 'Google Books',
}

export const sourceName = (s: string) => SOURCE_NAMES[s] ?? s.replace(/_/g, ' ')
