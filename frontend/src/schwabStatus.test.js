import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  checkSchwabSignIn,
  SCHWAB_AUTHORIZE_URL,
  SCHWAB_STATUS_URL,
  authorizeSchwab,
  fetchSchwabStatus,
  formatDaysLeft,
  normalizeSchwabStatus,
  safeAuthUrl,
  summarizeSchwabStatus,
  validateRedirectUrl,
} from './schwabStatus.js'

test('normalizeSchwabStatus parses every contract state and rejects unsafe auth URLs', () => {
  const ok = normalizeSchwabStatus({
    configured: true,
    authorized: true,
    state: 'ok',
    access_expires_at: '2026-12-16T18:00:00Z',
    refresh_expires_at: '2026-12-22T18:00:00Z',
    refresh_days_left: 6.2,
    live_orders_enabled: false,
    auth_url: 'https://api.schwabapi.com/v1/oauth/authorize?client_id=abc',
  })
  assert.equal(ok.available, true)
  assert.equal(ok.state, 'ok')
  assert.equal(ok.refreshDaysLeft, 6.2)
  // The order locks come from GET /api/live/execution, so nothing here may claim to know them.
  assert.equal('liveOrdersEnabled' in ok, false)
  assert.equal('liveLabel' in summarizeSchwabStatus(ok), false)
  assert.equal(ok.authUrl, 'https://api.schwabapi.com/v1/oauth/authorize?client_id=abc')

  assert.equal(safeAuthUrl('javascript:alert(1)'), null)
  assert.equal(safeAuthUrl('http://insecure.example.com'), null)
  assert.equal(normalizeSchwabStatus({ state: 'needs_login', configured: true, auth_url: 'javascript:evil()' }).authUrl, null)
  assert.equal(normalizeSchwabStatus(null).available, false)
  assert.equal(normalizeSchwabStatus('bad').state, 'unavailable')
})

test('summarizeSchwabStatus formats every state tone and days-left label', () => {
  const ok = summarizeSchwabStatus(normalizeSchwabStatus({ configured: true, authorized: true, state: 'ok', refresh_days_left: 5.4 }))
  assert.equal(ok.tone, 'good')
  assert.match(ok.badge, /OK.*5\.4 days left/)
  assert.equal(ok.needsAction, false)

  const expiring = summarizeSchwabStatus(normalizeSchwabStatus({ configured: true, authorized: true, state: 'expiring', refresh_days_left: 0.7 }))
  assert.equal(expiring.tone, 'warn')
  assert.match(expiring.badge, /Expiring.*< 1 day left/)
  assert.equal(expiring.needsAction, true)

  const expired = summarizeSchwabStatus(normalizeSchwabStatus({ configured: true, authorized: false, state: 'expired', refresh_days_left: 0 }))
  assert.equal(expired.tone, 'bad')
  assert.equal(expired.badge, 'Schwab · Expired')
  assert.equal(expired.needsAction, true)

  const login = summarizeSchwabStatus(normalizeSchwabStatus({ configured: true, authorized: false, state: 'needs_login', auth_url: 'https://api.schwabapi.com/v1/oauth/authorize' }))
  assert.equal(login.tone, 'warn')
  assert.equal(login.canConnect, true)

  const unconfigured = summarizeSchwabStatus(normalizeSchwabStatus({ configured: false, authorized: false, state: 'unconfigured' }))
  assert.equal(unconfigured.tone, 'neutral')
  assert.equal(unconfigured.needsAction, false)

  assert.equal(formatDaysLeft(1), '1.0 day left')
  assert.equal(formatDaysLeft(-0.5), 'Expired')
  assert.equal(formatDaysLeft(null), '')
})

test('validateRedirectUrl checks URL syntax and required code parameter', () => {
  assert.equal(validateRedirectUrl('').ok, false)
  assert.equal(validateRedirectUrl('not a url').ok, false)
  assert.equal(validateRedirectUrl('https://127.0.0.1:8182/').ok, false)
  assert.equal(validateRedirectUrl('ftp://127.0.0.1:8182/?code=xyz').ok, false)
  const good = validateRedirectUrl('  https://127.0.0.1:8182/?code=C0.abc&session=s1  ')
  assert.equal(good.ok, true)
  assert.equal(good.url, 'https://127.0.0.1:8182/?code=C0.abc&session=s1')
})

test('fetchSchwabStatus degrades defensively when endpoint is missing or errors', async () => {
  const missing = await fetchSchwabStatus(async (url) => {
    assert.equal(url, SCHWAB_STATUS_URL)
    return { status: 404, ok: false, json: async () => ({ detail: 'Not Found' }) }
  })
  assert.equal(missing.available, false)
  assert.equal(missing.state, 'unavailable')

  const networkFail = await fetchSchwabStatus(async () => { throw new Error('offline') })
  assert.equal(networkFail.available, false)
  assert.equal(networkFail.state, 'unavailable')

  const ok = await fetchSchwabStatus(async () => ({
    status: 200,
    ok: true,
    json: async () => ({ configured: true, authorized: true, state: 'ok', refresh_days_left: 4.5, live_orders_enabled: false }),
  }))
  assert.equal(ok.available, true)
  assert.equal(ok.state, 'ok')
  assert.equal(ok.refreshDaysLeft, 4.5)
})

test('authorizeSchwab posts redirect_url and normalizes the returned status', async () => {
  let seen = null
  const result = await authorizeSchwab('https://127.0.0.1:8182/?code=abc123', async (url, init) => {
    seen = { url, init }
    return {
      status: 200,
      ok: true,
      json: async () => ({
        configured: true, authorized: true, state: 'ok',
        access_expires_at: '2026-12-16T18:30:00Z', refresh_expires_at: '2026-12-23T18:00:00Z',
        refresh_days_left: 7.0, live_orders_enabled: false, auth_url: null,
      }),
    }
  })
  assert.equal(seen.url, SCHWAB_AUTHORIZE_URL)
  assert.equal(seen.init.method, 'POST')
  assert.deepEqual(JSON.parse(seen.init.body), { redirect_url: 'https://127.0.0.1:8182/?code=abc123' })
  assert.equal(result.ok, true)
  assert.equal(result.status.state, 'ok')
  assert.equal(result.status.refreshDaysLeft, 7.0)

  const invalid = await authorizeSchwab('https://127.0.0.1:8182/', async () => { throw new Error('should not post') })
  assert.equal(invalid.ok, false)

  const notFound = await authorizeSchwab('https://127.0.0.1:8182/?code=abc', async () => ({
    status: 404, ok: false, json: async () => ({ detail: 'Not Found' }),
  }))
  assert.equal(notFound.ok, false)
  assert.match(notFound.error, /not enabled/i)
})

test('the backend login page is the only accepted path without https', () => {
  // The backend answers with this path since Prompt 87; it used to be dropped, which hid the Connect link.
  assert.equal(safeAuthUrl('/api/schwab/login'), '/api/schwab/login')
  for (const path of ['/api/schwab/login/../logout', '/api/schwab/login?next=//evil', '//evil.test/api/schwab/login', '/api/other']) {
    assert.equal(safeAuthUrl(path), null, path)
  }
  assert.equal(normalizeSchwabStatus({ configured: true, state: 'needs_login', auth_url: '/api/schwab/login' }).authUrl, '/api/schwab/login')
})

test('the Schwab sign-in opens only for a password-protected session', async () => {
  assert.deepEqual(await checkSchwabSignIn(async () => ({ account: { id: 'p1', login: 'owner' } })), { ok: true, reason: '', message: '' })
  const out = await checkSchwabSignIn(async () => ({ account: null }))
  assert.equal(out.ok, false)
  assert.equal(out.reason, 'signed_out')
  assert.match(out.message, /password/)
  const down = await checkSchwabSignIn(async () => { throw new Error('Backend unavailable.') })
  assert.deepEqual(down, { ok: false, reason: 'unreachable', message: 'Backend unavailable.' })
})
