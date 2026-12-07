import { useState, type FormEvent } from 'react'
import { useNavigate } from '@tanstack/react-router'
import { login } from '../api/auth'

export function LoginPage() {
  const navigate = useNavigate()
  const [password, setPassword] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  async function handleSubmit(e: FormEvent) {
    e.preventDefault()
    setError(null)
    setLoading(true)
    try {
      await login(password)
      localStorage.setItem('wa_logged_in', '1')
      const params = new URLSearchParams(window.location.search)
      // `next` is a path relative to the router basepath (/webapp). Guard
      // against absolute URLs and a stray /webapp prefix so we never produce
      // /webapp/webapp/... (which 404s).
      let next = params.get('next') ?? '/'
      if (!next.startsWith('/') || next.startsWith('//')) next = '/'
      next = next.replace(/^\/webapp(?=\/|$)/, '') || '/'
      await navigate({ to: next })
    } catch {
      setError('That key was not accepted.')
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="login">
      <h1>Academic MCP</h1>
      <p className="motto">a reading room for the scholarly record</p>
      <hr className="double" />
      <form onSubmit={handleSubmit}>
        <fieldset>
          <legend>Sign in</legend>
          <p>
            <label htmlFor="pw">Server key:</label>{' '}
            <input id="pw" type="password" size={30} value={password} onChange={(e) => setPassword(e.target.value)} autoFocus />{' '}
            <button type="submit" className="default" disabled={loading || !password}>
              {loading ? 'Signing in…' : 'Enter'}
            </button>
          </p>
          {error && <p className="error">{error}</p>}
          <p className="note">The key is the server's MCP_API_KEY.</p>
        </fieldset>
      </form>
    </div>
  )
}
