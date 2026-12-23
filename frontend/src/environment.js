/**
 * The PAPER and LIVE environments (Prompt 87).
 *
 * A page belongs to one environment for as long as it is open: `?env=live`, and everything else is paper. Switching
 * loads the other environment as a new page, so nothing of the old one stays on screen. LIVE shows real accounts.
 * Whether an order can be sent from there is decided by the backend's locks, never here.
 */
export const PAPER = 'paper'
export const LIVE = 'live'
export const ENVIRONMENT_HEADER = 'X-Bullward-Environment'
export const MAIN_ENVIRONMENT_KEY = 'bullward-main-environment'
export const LIVE_ACCOUNT_ID = /^lv_[0-9a-f]{32}$/
const LIVE_ID_ANYWHERE = /lv_[0-9a-f]{32}/i
const POPOUT_NAME = /^bullward-(paper|live)-/

export const environmentFrom = value => String(value ?? '').trim().toLowerCase() === LIVE ? LIVE : PAPER

/** The URL decides. A pop-out whose URL lost the value keeps the one in its window name. */
export function pageEnvironment(win = globalThis.window) {
  if (!win?.location) return PAPER
  const params = new URLSearchParams(win.location.search)
  if (params.has('env')) return environmentFrom(params.get('env'))
  return (params.has('panel') && POPOUT_NAME.exec(win.name ?? '')?.[1]) || PAPER
}

export const PAGE_ENVIRONMENT = pageEnvironment()
export const IS_LIVE = PAGE_ENVIRONMENT === LIVE

export const popoutWindowName = (env, panel) => `bullward-${environmentFrom(env)}-${panel}`
/** The selected LIVE account of a profile. Paper keeps its own key (`portfolioKey` in accounts.js). */
export const liveAccountKey = profileId => 'bullward-live-account-' + profileId

// ---------------------------------------------------------------- what a pop-out knows about the main window

/** A main window says which environment it shows. The time makes each announcement a change that other windows hear. */
export function announceEnvironment(storage, env, now = Date.now()) {
  try { storage.setItem(MAIN_ENVIRONMENT_KEY, JSON.stringify({ env: environmentFrom(env), at: now })) } catch { /* storage blocked */ }
}

/** The environment of the window that opened this pop-out, else of the last main window. Null when unknown. */
export function mainEnvironment(win = globalThis.window) {
  try {
    const opener = win.opener
    if (opener && !opener.closed && opener.location.origin === win.location.origin) {
      return new URLSearchParams(opener.location.search).has('panel') ? mainEnvironment(opener) : pageEnvironment(opener)
    }
  } catch { /* the opener left this origin */ }
  try {
    const { env } = JSON.parse(win.localStorage.getItem(MAIN_ENVIRONMENT_KEY))
    return env === LIVE || env === PAPER ? env : null
  } catch { return null }
}

// ---------------------------------------------------------------- requests

export function isLivePath(url) {
  const origin = globalThis.location?.origin ?? 'http://localhost'
  try {
    const target = new URL(url, origin)
    return target.origin === origin && (target.pathname === '/api/live' || target.pathname.startsWith('/api/live/'))
  } catch { return false }
}

function readable(url) {
  try { return decodeURIComponent(url) } catch { return String(url) }
}

/** Fetch options with the LIVE header on `/api/live/` and on nothing else. Refuses to send a LIVE account id elsewhere. */
export function environmentRequest(url, options) {
  const headers = new Headers(options?.headers)
  if (isLivePath(url)) {
    headers.set(ENVIRONMENT_HEADER, LIVE)
    return { ...options, headers }
  }
  if (LIVE_ID_ANYWHERE.test(readable(url)) || (typeof options?.body === 'string' && LIVE_ID_ANYWHERE.test(options.body))) {
    throw new Error('A LIVE account cannot be used outside the LIVE pages. Nothing was sent.')
  }
  if (!headers.has(ENVIRONMENT_HEADER)) return options
  headers.delete(ENVIRONMENT_HEADER)
  return { ...options, headers }
}

const scopes = new Set()

/**
 * Requests that belong to what is on screen now. `next()` starts a new generation: open reads are aborted and any answer
 * that still arrives is dropped. Pass the signal to reads only, so a write that was sent is never cut off.
 */
export function createRequestScope() {
  let generation = 0
  let disposed = false
  let controller = new AbortController()
  const scope = {
    next() {
      generation += 1
      controller.abort()
      controller = new AbortController()
    },
    dispose() {
      disposed = true
      scope.next()
      scopes.delete(scope)
    },
    /** Resolves to true when the answer (or the failure) was applied, and to false when it came too late. */
    async run(work, done, failed = () => {}) {
      if (disposed) return false
      const mine = generation
      let value
      try {
        value = await work(controller.signal)
      } catch (error) {
        if (mine !== generation) return false
        failed(error)
        return true
      }
      if (mine !== generation) return false
      done(value)
      return true
    },
  }
  scopes.add(scope)
  return scope
}

/** Before a switch: whatever is still on its way belongs to the old environment. */
export function endEnvironment() {
  for (const scope of scopes) scope.next()
}

// ---------------------------------------------------------------- access

/** Chat belongs to an open profile: not behind a sign-in page, a LIVE gate or a page of the other environment. */
export function chatAllowed({ profile, screen, elsewhere, live, access }) {
  return Boolean(profile) && !screen && !elsewhere && (!live || access === 'ok')
}

/** LIVE says only that paper automation runs for this profile, never what it holds or does. */
export function paperRunning(workspace) {
  const { running = 0, waiting_open: waiting = 0 } = workspace?.automations_by_state ?? {}
  return running + waiting > 0
}

/** LIVE serves the signed-in profile only, so the profile on screen has to be that one. */
export function liveAccess({ loaded, profile, account }) {
  if (!loaded || !profile) return 'checking'
  if (account?.id === profile.id) return 'ok'
  if (account) return 'other_profile'
  return profile.has_credentials ? 'signed_out' : 'no_password'
}
