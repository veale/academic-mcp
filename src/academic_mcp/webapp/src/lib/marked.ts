/**
 * The marked list: works ticked anywhere in the interface, kept in
 * localStorage so they survive navigation and reloads. Used for bulk export,
 * bulk "add to Zotero" and related-work discovery.
 */

import { useSyncExternalStore } from 'react'
import type { Work } from './works'

const KEY = 'wa_marked_v1'
const listeners = new Set<() => void>()
let cache: Work[] | null = null

function read(): Work[] {
  if (cache) return cache
  try {
    const raw = JSON.parse(localStorage.getItem(KEY) ?? '[]')
    cache = Array.isArray(raw) ? (raw as Work[]) : []
  } catch {
    cache = []
  }
  return cache
}

function write(next: Work[]) {
  cache = next
  try {
    localStorage.setItem(KEY, JSON.stringify(next))
  } catch {
    /* storage full or disabled: keep the in-memory copy */
  }
  listeners.forEach((l) => l())
}

function subscribe(l: () => void) {
  listeners.add(l)
  const onStorage = (e: StorageEvent) => {
    if (e.key === KEY) {
      cache = null
      l()
    }
  }
  window.addEventListener('storage', onStorage)
  return () => {
    listeners.delete(l)
    window.removeEventListener('storage', onStorage)
  }
}

export const marked = {
  all: read,
  has: (key: string) => read().some((w) => w.key === key),
  toggle(w: Work) {
    const list = read()
    write(list.some((x) => x.key === w.key) ? list.filter((x) => x.key !== w.key) : [...list, w])
  },
  addMany(ws: Work[]) {
    const list = read()
    const seen = new Set(list.map((w) => w.key))
    write([...list, ...ws.filter((w) => !seen.has(w.key))])
  },
  remove(keys: string[]) {
    const drop = new Set(keys)
    write(read().filter((w) => !drop.has(w.key)))
  },
  update(key: string, patch: Partial<Work>) {
    write(read().map((w) => (w.key === key ? { ...w, ...patch } : w)))
  },
  clear: () => write([]),
}

export function useMarked(): Work[] {
  return useSyncExternalStore(subscribe, read, read)
}
