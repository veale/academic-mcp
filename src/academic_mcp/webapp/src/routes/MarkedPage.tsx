import { useState } from 'react'
import { exportCitations, fetchRelated } from '../api/research'
import { Layout } from '../components/Layout'
import { Busy, ErrorLine, ListTools, WorkList } from '../components/Bits'
import { useToast } from '../components/Toast'
import { marked, useMarked } from '../lib/marked'
import { addToZotero } from '../lib/zoteroSave'
import { fromRelated, type Work } from '../lib/works'

function download(name: string, text: string, type: string) {
  const a = document.createElement('a')
  a.href = URL.createObjectURL(new Blob([text], { type }))
  a.download = name
  a.click()
  setTimeout(() => URL.revokeObjectURL(a.href), 1000)
}

export function MarkedPage() {
  const list = useMarked()
  const toast = useToast()
  const [exported, setExported] = useState<{ fmt: string; text: string; unresolved: string[] } | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [related, setRelated] = useState<Work[] | null>(null)

  const withDoi = list.filter((w) => w.doi)
  const notInZotero = list.filter((w) => !w.in_zotero)

  async function doExport(fmt: 'bibtex' | 'csl-json') {
    setBusy(`Formatting ${withDoi.length} records`)
    setError(null)
    try {
      const r = await exportCitations(withDoi.map((w) => w.doi!), fmt)
      setExported({ fmt, ...r })
    } catch (e) {
      setError(e)
    } finally {
      setBusy(null)
    }
  }

  async function doRelated() {
    setBusy('Walking the citation graph from the marked works')
    setError(null)
    try {
      const r = await fetchRelated(withDoi.slice(0, 20).map((w) => w.doi!))
      if (r.error) throw new Error(r.error)
      const have = new Set(list.map((w) => w.key))
      setRelated(r.items.map(fromRelated).filter((w) => !have.has(w.key)))
    } catch (e) {
      setError(e)
    } finally {
      setBusy(null)
    }
  }

  return (
    <Layout title="Marked works">
      {list.length === 0 ? (
        <p>
          Nothing is marked. Tick the box beside any work in a list of results to put it here; the list is kept in this
          browser until you clear it.
        </p>
      ) : (
        <>
          <p>
            {list.length} marked work{list.length === 1 ? '' : 's'}: {list.length - notInZotero.length} in your Zotero library,{' '}
            {withDoi.length} with a DOI.
          </p>
          <fieldset>
            <legend>Do something with all of them</legend>
            <button type="button" disabled={!withDoi.length || !!busy} onClick={() => doExport('bibtex')}>
              BibTeX
            </button>{' '}
            <button type="button" disabled={!withDoi.length || !!busy} onClick={() => doExport('csl-json')}>
              CSL-JSON
            </button>{' '}
            <button
              type="button"
              disabled={!notInZotero.length || !!busy}
              onClick={() =>
                addToZotero(notInZotero)
                  .then((r) => r && toast.show(`Zotero: ${r.saved} added, ${r.skipped} skipped, ${r.failed} failed`, r.failed ? 'error' : 'success'))
                  .catch((e) => toast.show(`Zotero save failed: ${e instanceof Error ? e.message : e}`, 'error'))
              }
            >
              Add {notInZotero.length} to Zotero
            </button>{' '}
            <button type="button" disabled={!withDoi.length || !!busy} onClick={doRelated}>
              Find related work
            </button>{' '}
            <button
              type="button"
              onClick={() => {
                if (window.confirm(`Clear all ${list.length} marked works from this list? (Nothing is removed from Zotero.)`)) {
                  marked.clear()
                  setExported(null)
                  setRelated(null)
                }
              }}
            >
              Clear the list
            </button>
          </fieldset>
          {busy && <Busy>{busy}</Busy>}
          <ErrorLine error={error} />
          {exported && (
            <div>
              <p>
                {exported.fmt === 'bibtex' ? 'BibTeX' : 'CSL-JSON'}
                {exported.unresolved.length > 0 && <> — no record found for {exported.unresolved.join(', ')}</>}.{' '}
                <button
                  type="button"
                  onClick={() =>
                    navigator.clipboard.writeText(exported.text).then(
                      () => toast.show('Copied', 'success'),
                      () => toast.show('Copy failed', 'error'),
                    )
                  }
                >
                  Copy
                </button>{' '}
                <button
                  type="button"
                  onClick={() =>
                    download(
                      exported.fmt === 'bibtex' ? 'marked.bib' : 'marked.json',
                      exported.text,
                      exported.fmt === 'bibtex' ? 'application/x-bibtex' : 'application/json',
                    )
                  }
                >
                  Save as file
                </button>{' '}
                <button type="button" onClick={() => setExported(null)}>
                  Close
                </button>
              </p>
              <textarea className="mono" rows={14} readOnly value={exported.text} />
            </div>
          )}
          <WorkList works={list} />
          {related && (
            <>
              <h3>Related to the marked works</h3>
              {related.length === 0 ? (
                <p>Nothing new found.</p>
              ) : (
                <>
                  <ListTools works={related} />
                  <WorkList works={related} />
                </>
              )}
            </>
          )}
        </>
      )}
    </Layout>
  )
}
