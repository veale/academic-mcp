import type { ReactNode } from 'react'
import type { Work } from './works'

/** Wrap the query's words in <mark>, so it is visible which words matched. */
export function highlight(text: string, query: string | undefined): ReactNode {
  if (!query) return text
  const terms = (query.match(/[\p{L}\p{N}]+/gu) ?? [])
    .filter((t) => t.length > 2 && !/^(and|or|not|the|of|in|for|with)$/i.test(t))
    .map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
  if (terms.length === 0) return text
  const re = new RegExp(`(${terms.join('|')})`, 'giu')
  return text.split(re).map((part, i) => (i % 2 === 1 ? <mark key={i}>{part}</mark> : part))
}

/** Reader search parameters for a work, by the best identifier it has. */
export function readSearch(w: Work, q?: string) {
  if (w.doi) return { doi: w.doi, zotero_key: w.zotero_key ?? undefined, q }
  if (w.zotero_key) return { zotero_key: w.zotero_key, q }
  if (w.isbns[0]) return { isbn: w.isbns[0], q }
  if (w.url) return { url: w.url, q }
  return null
}

