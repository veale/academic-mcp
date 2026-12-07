import { useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { fetchIndexStatus } from '../api/health'
import { fetchFeedback, fetchLastHealth, runHealth, fetchAcquisition, controlAcquisition, type HealthReport } from '../api/research'
import { Layout } from '../components/Layout'
import { useCapabilities } from '../lib/hooks'
import { Busy, ErrorLine } from '../components/Bits'

function IndexStatus() {
  const { data, error, isLoading, refetch, isFetching } = useQuery({
    queryKey: ['health-status'],
    queryFn: fetchIndexStatus,
    refetchInterval: (q) => (q.state.data?.in_progress ? 5000 : false),
  })
  if (isLoading) return <Busy>Reading the index</Busy>
  if (error || !data) return <ErrorLine error={error ?? 'No answer'} />
  const done = data.count ?? 0
  const pending = data.pending ?? 0
  const state =
    data.available === false
      ? 'unavailable'
      : data.in_progress
        ? `building: ${done.toLocaleString()} of ${(done + pending).toLocaleString()} (${Math.round((100 * done) / Math.max(1, done + pending))}%)`
        : 'ready'
  const rows: Array<[string, string | number | undefined]> = [
    ['State', state],
    ['Passages indexed', data.indexed_count?.toLocaleString()],
    ['Waiting to be indexed', pending ? pending.toLocaleString() : undefined],
    ['Embedding provider', data.configured_provider ?? data.provider],
    ['Model', data.configured_model ?? data.model],
    ['Last synchronised', data.last_sync],
    ['Build started', data.started_at],
    ['Zotero mirror synchronised', data.mirror_last_sync_utc],
    ['Mirror age', data.mirror_age_seconds != null ? `${Math.round(data.mirror_age_seconds / 60)} minutes` : undefined],
  ]
  return (
    <>
      <table className="grid">
        <tbody>
          {rows
            .filter(([, v]) => v !== undefined && v !== null && v !== '')
            .map(([k, v]) => (
              <tr key={k}>
                <th>{k}</th>
                <td>{v}</td>
              </tr>
            ))}
        </tbody>
      </table>
      {data.error && <p className="error">{data.error}</p>}
      <button type="button" onClick={() => void refetch()} disabled={isFetching}>
        Refresh
      </button>
    </>
  )
}

function Capabilities() {
  const caps = useCapabilities()
  if (!caps) return <Busy>Asking the server</Busy>
  const rows: Array<[string, boolean, string]> = [
    ['Dimensions', caps.dimensions, 'full-text search, merged citations, field citation ratios'],
    ['Overton', caps.overton, 'policy documents and policy uptake'],
    ['Google Books', caps.google_books, 'book search'],
    ['Library catalogue (Primo)', caps.primo, 'holdings and proxied links'],
    ['ProQuest', caps.proquest, 'theses, Policy File, full text'],
    ['HeinOnline', caps.heinonline, 'law reviews'],
    ['CORE', caps.core, 'open-access full text'],
    ['Fallback service', caps.fallback_service, 'last-resort lookups by DOI or ISBN'],
  ]
  return (
    <table className="grid">
      <thead>
        <tr>
          <th>Source</th>
          <th>Configured</th>
          <th>Used for</th>
        </tr>
      </thead>
      <tbody>
        {rows.map(([name, on, what]) => (
          <tr key={name}>
            <td>{name}</td>
            <td>{on ? 'yes' : 'no'}</td>
            <td>{what}</td>
          </tr>
        ))}
        <tr>
          <td>Reranker</td>
          <td colSpan={2}>{caps.reranker}</td>
        </tr>
      </tbody>
    </table>
  )
}

function SourceHealth() {
  const qc = useQueryClient()
  const last = useQuery({ queryKey: ['source-health'], queryFn: fetchLastHealth })
  const run = useMutation({
    mutationFn: (full: boolean) => runHealth(full),
    onSuccess: (r) => qc.setQueryData(['source-health'], r),
  })
  const report: HealthReport | undefined = run.data ?? last.data
  const failed = report?.results.filter((r) => r.status === 'fail').length ?? 0
  return (
    <>
      <p>
        Each source is asked one small, known question.{' '}
        <button type="button" disabled={run.isPending} onClick={() => run.mutate(false)}>
          Quick check
        </button>{' '}
        <button type="button" disabled={run.isPending} onClick={() => run.mutate(true)} title="Also fetches a known article through each full-text route">
          Full check (slower)
        </button>
      </p>
      {run.isPending && <Busy>Checking every source</Busy>}
      <ErrorLine error={run.error} />
      {report && report.ran_at && (
        <>
          <p>
            {report.full ? 'Full' : 'Quick'} check at {report.ran_at}: {report.results.length - failed} of {report.results.length} answered
            {failed > 0 && <>; <strong>{failed} failed</strong></>}.
          </p>
          <table className="grid">
            <thead>
              <tr>
                <th>Source</th>
                <th>Result</th>
                <th className="num">Seconds</th>
                <th>Detail</th>
              </tr>
            </thead>
            <tbody>
              {report.results.map((r) => (
                <tr key={r.name}>
                  <td>{r.name}</td>
                  <td>{r.status === 'fail' ? <strong>failed</strong> : r.status === 'ok' ? 'ok' : 'skipped'}</td>
                  <td className="num">{r.seconds.toFixed(2)}</td>
                  <td>{r.detail}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
      {report && !report.ran_at && !run.isPending && <p className="note">Not checked since the server started.</p>}
    </>
  )
}

function Feedback() {
  const [status, setStatus] = useState('open')
  const { data, error, isFetching } = useQuery({ queryKey: ['feedback', status], queryFn: () => fetchFeedback(status) })
  return (
    <>
      <p>
        Reports filed by agents with <code>submit_feedback</code>. Show{' '}
        <select value={status} onChange={(e) => setStatus(e.target.value)}>
          {['open', 'triaged', 'in_progress', 'resolved', 'wont_fix', 'all'].map((s) => (
            <option key={s} value={s}>
              {s.replace('_', ' ')}
            </option>
          ))}
        </select>
      </p>
      {isFetching && <Busy>Reading the queue</Busy>}
      <ErrorLine error={error} />
      {data && data.length === 0 && <p className="note">None.</p>}
      {data && data.length > 0 && (
        <table className="grid">
          <thead>
            <tr>
              <th>Filed</th>
              <th>Status</th>
              <th>Kind</th>
              <th>Severity</th>
              <th>Tool</th>
              <th>Summary</th>
            </tr>
          </thead>
          <tbody>
            {data.map((f) => (
              <tr key={f.id}>
                <td className="nowrap">{f.created_at?.slice(0, 10)}</td>
                <td>{f.status?.replace('_', ' ')}</td>
                <td>{f.category}</td>
                <td>{f.severity}</td>
                <td>{f.tool_name ?? ''}</td>
                <td>{f.summary}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </>
  )
}

function Acquisitions() {
  const qc = useQueryClient()
  const queue = useQuery({ queryKey: ['acquisitions'], queryFn: fetchAcquisition, refetchInterval: 10000 })
  const change = useMutation({
    mutationFn: ({ id, action }: { id: string; action: 'defer' | 'resume' | 'cancel' }) => controlAcquisition(id, action),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['acquisitions'] }),
  })
  if (!queue.data) return <ErrorLine error={queue.error} />
  const shown = [...new Map([...queue.data.blocked_by, ...queue.data.jobs].map(j => [j.id, j])).values()]
    .filter(j => ['needs_login', 'needs_review', 'deferred', 'queued', 'claimed', 'failed'].includes(j.state))
  return (
    <>
      <p>{queue.data.message}</p>
      <p>{Object.entries(queue.data.counts).map(([state, n]) => `${state.replace(/_/g, ' ')}: ${n}`).join(' · ')}</p>
      <ErrorLine error={queue.error || change.error} />
      {shown.length > 0 && <table className="grid"><thead><tr><th>Work</th><th>State</th><th>Waiting</th><th>Action</th></tr></thead>
        <tbody>{shown.map(j => <tr key={j.id}>
          <td>{j.doi || j.url}<p className="note">{j.message}</p></td>
          <td>{j.state.replace(/_/g, ' ')}{j.worker ? ` (${j.worker})` : ''}</td>
          <td>{Math.round(j.age_seconds / 60)} min</td>
          <td>
            {['needs_login', 'needs_review'].includes(j.state) && <button disabled={change.isPending} onClick={() => change.mutate({ id: j.id, action: 'defer' })}>Defer</button>}
            {['deferred', 'needs_login', 'needs_review', 'failed'].includes(j.state) && <button disabled={change.isPending} onClick={() => change.mutate({ id: j.id, action: 'resume' })}>Resume</button>}
          </td>
        </tr>)}</tbody>
      </table>}
    </>
  )
}

export function StatusPage() {
  return (
    <Layout title="Status">
      <h3>Semantic index of the Zotero library</h3>
      <IndexStatus />
      <h3>Configured sources</h3>
      <Capabilities />
      <h3>Source health</h3>
      <SourceHealth />
      <h3>Desktop acquisitions</h3>
      <Acquisitions />
      <h3>Feedback queue</h3>
      <Feedback />
    </Layout>
  )
}
