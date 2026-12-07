/**
 * "Add to Zotero": an explicit, confirmed action. Results are remembered per
 * work for the session so every list showing the same work agrees.
 */

import { useSyncExternalStore } from 'react'
import { saveToZotero, type SaveResult } from '../api/research'
import { marked } from './marked'
import type { Work } from './works'

export interface SaveState {
  status: 'saving' | 'saved' | 'skipped' | 'failed'
  zotero_key: string | null
  reason: string | null
}

const states = new Map<string, SaveState>()
const listeners = new Set<() => void>()
let version = 0

function set(key: string, s: SaveState) {
  states.set(key, s)
  version++
  listeners.forEach((l) => l())
}

function subscribe(l: () => void) {
  listeners.add(l)
  return () => listeners.delete(l)
}

export function useSaveState(key: string): SaveState | undefined {
  useSyncExternalStore(subscribe, () => version)
  return states.get(key)
}

function payload(w: Work) {
  return {
    doi: w.doi,
    title: w.title,
    authors: w.authors,
    year: w.year,
    venue: w.venue,
    work_type: w.work_type,
  }
}

/**
 * Save works to Zotero after the user confirms. Works already in the library
 * are left out. Returns the server's result, or null if the user declined.
 */
export async function addToZotero(works: Work[]): Promise<SaveResult | null> {
  const todo = works.filter((w) => !w.in_zotero && states.get(w.key)?.status !== 'saved')
  if (todo.length === 0) {
    window.alert('Every selected work is already in your Zotero library.')
    return null
  }
  const what =
    todo.length === 1
      ? `“${todo[0].title}”${todo[0].doi ? `\n(DOI ${todo[0].doi})` : ''}`
      : `${todo.length} works:\n\n${todo
          .slice(0, 12)
          .map((w) => `  · ${w.title}`)
          .join('\n')}${todo.length > 12 ? `\n  · … and ${todo.length - 12} more` : ''}`
  const noDoi = todo.filter((w) => !w.doi).length
  const caveat = noDoi
    ? `\n\n${noDoi === todo.length && noDoi === 1 ? 'It has' : `${noDoi} of them have`} no DOI and will be saved from the metadata shown.`
    : ''
  if (!window.confirm(`Add to your Zotero library:\n\n${what}${caveat}`)) return null

  todo.forEach((w) => set(w.key, { status: 'saving', zotero_key: null, reason: null }))
  let result: SaveResult
  try {
    result = await saveToZotero(todo.map(payload))
  } catch (e) {
    const reason = e instanceof Error ? e.message.slice(0, 200) : 'request failed'
    todo.forEach((w) => set(w.key, { status: 'failed', zotero_key: null, reason }))
    throw e
  }
  todo.forEach((w, i) => {
    const row =
      result.items.find((it) => it.doi && w.doi && it.doi.toLowerCase() === w.doi.toLowerCase()) ??
      result.items.find((it) => it.title && it.title === w.title) ??
      result.items[i]
    const status = (row?.status as SaveState['status']) ?? (result.error ? 'failed' : 'saved')
    const s = { status, zotero_key: row?.zotero_key ?? null, reason: row?.reason ?? result.error ?? null }
    set(w.key, s)
    if (status === 'saved') marked.update(w.key, { in_zotero: true, zotero_key: s.zotero_key })
  })
  return result
}
