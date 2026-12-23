/**
 * Pure helpers for the Charles Schwab OAuth/status shared contract.
 *
 * Contract:
 *   GET  /api/schwab/status
 *   POST /api/schwab/authorize  body: { "redirect_url": "<full callback URL>" }
 *   Response shape:
 *     { configured, authorized, state, access_expires_at, refresh_expires_at,
 *       refresh_days_left, auth_url } (order locks: GET /api/live/execution)
 *
 * Consumed defensively: missing endpoints (HTTP 404/501) or malformed payloads
 * degrade cleanly to an "unavailable" status and never throw uncaught errors.
 */

export const SCHWAB_STATUS_URL = '/api/schwab/status'
export const SCHWAB_AUTHORIZE_URL = '/api/schwab/authorize'
export const SCHWAB_LOGIN_URL = '/api/schwab/login'
export const SCHWAB_STATES = Object.freeze(['ok', 'expiring', 'expired', 'needs_login', 'unconfigured'])

function safeIso(value) {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  return trimmed && Number.isFinite(Date.parse(trimmed)) ? trimmed : null
}

function safeDays(value) {
  if (value === null || value === undefined || value === '') return null
  const num = Number(value)
  return Number.isFinite(num) ? num : null
}

/** Allow only the backend's own login page (it redirects to Schwab) or an https:// URL. */
export function safeAuthUrl(value) {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  if (!trimmed) return null
  if (trimmed === SCHWAB_LOGIN_URL) return trimmed
  try {
    const parsed = new URL(trimmed)
    return parsed.protocol === 'https:' ? parsed.toString() : null
  } catch {
    return null
  }
}

export function unavailableSchwabStatus(reason = 'Schwab status endpoint is not enabled on this backend.') {
  return {
    available: false,
    configured: false,
    authorized: false,
    state: 'unavailable',
    accessExpiresAt: null,
    refreshExpiresAt: null,
    refreshDaysLeft: null,
    authUrl: null,
    unavailableReason: reason,
  }
}

/** Normalize a response matching the shared Schwab status contract. */
export function normalizeSchwabStatus(data) {
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    return unavailableSchwabStatus('Invalid Schwab status payload.')
  }
  const rawState = typeof data.state === 'string' ? data.state.trim().toLowerCase() : ''
  const state = SCHWAB_STATES.includes(rawState)
    ? rawState
    : data.configured === false
      ? 'unconfigured'
      : data.authorized === true
        ? 'ok'
        : 'needs_login'
  return {
    available: true,
    configured: data.configured === true,
    authorized: data.authorized === true,
    state,
    accessExpiresAt: safeIso(data.access_expires_at),
    refreshExpiresAt: safeIso(data.refresh_expires_at),
    refreshDaysLeft: safeDays(data.refresh_days_left),
    authUrl: safeAuthUrl(data.auth_url),
    unavailableReason: '',
  }
}

export function formatDaysLeft(days) {
  if (days === null || days === undefined || !Number.isFinite(Number(days))) return ''
  const n = Number(days)
  if (n <= 0) return 'Expired'
  if (n < 1) return '< 1 day left'
  const rounded = n.toFixed(1)
  return `${rounded} ${rounded === '1.0' ? 'day' : 'days'} left`
}

/** Presentation summary for status chips and banners in both light and dark modes. */
export function summarizeSchwabStatus(status) {
  const s = status && typeof status === 'object' ? status : unavailableSchwabStatus()
  const daysText = formatDaysLeft(s.refreshDaysLeft)
  switch (s.state) {
    case 'ok':
      return {
        state: 'ok',
        tone: 'good',
        badge: daysText ? `Schwab · OK · ${daysText}` : 'Schwab · OK',
        label: 'Connected',
        detail: daysText
          ? `Schwab OAuth session is active (${daysText} on refresh token).`
          : 'Schwab OAuth session is active.',
        daysText,
        canConnect: Boolean(s.authUrl),
        needsAction: false,
      }
    case 'expiring':
      return {
        state: 'expiring',
        tone: 'warn',
        badge: daysText ? `Schwab · Expiring · ${daysText}` : 'Schwab · Expiring',
        label: 'Expiring soon',
        detail: daysText
          ? `Schwab 7-day refresh token is expiring (${daysText}). Reconnect to renew.`
          : 'Schwab 7-day refresh token is expiring soon. Reconnect to renew.',
        daysText,
        canConnect: Boolean(s.authUrl),
        needsAction: true,
      }
    case 'expired':
      return {
        state: 'expired',
        tone: 'bad',
        badge: 'Schwab · Expired',
        label: 'Expired',
        detail: 'Schwab refresh token has expired. Sign in to Schwab again.',
        daysText: 'Expired',
        canConnect: Boolean(s.authUrl),
        needsAction: true,
      }
    case 'needs_login':
      return {
        state: 'needs_login',
        tone: 'warn',
        badge: 'Schwab · Needs login',
        label: 'Login required',
        detail: 'Schwab credentials are configured. Sign in to Schwab and approve access. If this page does not notice by itself, paste the full redirect URL.',
        daysText: '',
        canConnect: Boolean(s.authUrl),
        needsAction: true,
      }
    case 'unconfigured':
      return {
        state: 'unconfigured',
        tone: 'neutral',
        badge: 'Schwab · Unconfigured',
        label: 'Not configured',
        detail: 'Set SCHWAB_CLIENT_ID and SCHWAB_CLIENT_SECRET in the backend .env file to enable Charles Schwab.',
        daysText: '',
        canConnect: false,
        needsAction: false,
      }
    default:
      return {
        state: 'unavailable',
        tone: 'neutral',
        badge: 'Schwab · Unavailable',
        label: 'Unavailable',
        detail: s.unavailableReason || 'Schwab status endpoint is unavailable on this backend.',
        daysText: '',
        canConnect: false,
        needsAction: false,
      }
  }
}

/** The login page answers a signed-out browser with a bare 401, so ask who is signed in before opening it. */
export async function checkSchwabSignIn(fetchAccount) {
  try {
    const { account } = await fetchAccount()
    if (account?.login) return { ok: true, reason: '', message: '' }
    return { ok: false, reason: 'signed_out', message: 'Connecting Schwab needs a signed-in profile with a password.' }
  } catch (error) {
    return { ok: false, reason: 'unreachable', message: error.message }
  }
}

/** Validate the callback URL pasted by the user after Schwab browser login. */
export function validateRedirectUrl(raw) {
  const trimmed = typeof raw === 'string' ? raw.trim() : ''
  if (!trimmed) return { ok: false, error: 'Paste the full redirect URL from your browser address bar.' }
  let parsed
  try {
    parsed = new URL(trimmed)
  } catch {
    return { ok: false, error: 'Enter a valid URL starting with https:// (for example https://127.0.0.1:8182/?code=...).' }
  }
  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
    return { ok: false, error: 'Redirect URL must use https://.' }
  }
  if (!parsed.searchParams.get('code')) {
    return { ok: false, error: 'The redirect URL is missing the OAuth code parameter (?code=...).' }
  }
  return { ok: true, url: trimmed }
}

async function readJsonSafe(response) {
  try {
    return await response.json()
  } catch {
    return null
  }
}

/** Defensive GET /api/schwab/status. Never throws on 404/501/network failure. */
export async function fetchSchwabStatus(fetchImpl = globalThis.fetch, { signal } = {}) {
  try {
    const response = await fetchImpl(SCHWAB_STATUS_URL, { signal })
    if (response.status === 404 || response.status === 405 || response.status === 501) {
      return unavailableSchwabStatus('Schwab status endpoint is not enabled on this backend yet.')
    }
    const body = await readJsonSafe(response)
    if (!response.ok) {
      const detail = typeof body?.detail === 'string' ? body.detail : `HTTP ${response.status}`
      return unavailableSchwabStatus(`Unable to read Schwab status (${detail}).`)
    }
    return normalizeSchwabStatus(body)
  } catch (error) {
    if (error?.name === 'AbortError') throw error
    return unavailableSchwabStatus('Schwab status endpoint could not be reached.')
  }
}

/** Defensive POST /api/schwab/authorize with { redirect_url }. */
export async function authorizeSchwab(redirectUrl, fetchImpl = globalThis.fetch) {
  const check = validateRedirectUrl(redirectUrl)
  if (!check.ok) return { ok: false, error: check.error, status: null }
  try {
    const response = await fetchImpl(SCHWAB_AUTHORIZE_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ redirect_url: check.url }),
    })
    const body = await readJsonSafe(response)
    if (response.status === 404 || response.status === 405 || response.status === 501) {
      return { ok: false, error: 'Schwab authorization endpoint is not enabled on this backend yet.', status: unavailableSchwabStatus() }
    }
    if (!response.ok) {
      const detail = typeof body?.detail === 'string' ? body.detail : `Authorization failed (HTTP ${response.status}).`
      return { ok: false, error: detail, status: null }
    }
    const status = normalizeSchwabStatus(body)
    if (!status.available) return { ok: false, error: 'Backend returned an invalid Schwab status payload.', status: null }
    return { ok: true, error: '', status }
  } catch {
    return { ok: false, error: 'Could not reach the backend to exchange the Schwab redirect URL.', status: null }
  }
}
