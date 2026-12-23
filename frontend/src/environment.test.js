import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import {
  LIVE, PAPER, MAIN_ENVIRONMENT_KEY, announceEnvironment, chatAllowed, createRequestScope, endEnvironment, environmentRequest,
  isLivePath, liveAccess, liveAccountKey, mainEnvironment, pageEnvironment, paperRunning,
  popoutWindowName,
} from './environment.js'
import { portfolioKey } from './accounts.js'

const ID = 'lv_' + 'a'.repeat(32)
const page = (search, extra = {}) => ({ location: { origin: 'http://127.0.0.1:5175', search }, name: '', ...extra })
const store = (values = {}) => ({
  getItem: key => values[key] ?? null, setItem: (key, value) => { values[key] = String(value) }, values,
})
const later = () => {
  let settle
  const promise = new Promise((resolve, reject) => { settle = { resolve, reject } })
  return { promise, ...settle }
}

test('the URL decides the environment and a missing or unknown value is paper', () => {
  assert.equal(pageEnvironment(page('?source=accounts&env=live')), LIVE)
  assert.equal(pageEnvironment(page('?env=LIVE')), LIVE)
  assert.equal(pageEnvironment(page('?source=live')), PAPER)      // the chart view is called "live" and stays paper
  assert.equal(pageEnvironment(page('?env=paper')), PAPER)
  assert.equal(pageEnvironment(page('?env=production')), PAPER)
  assert.equal(pageEnvironment(undefined), PAPER)
})

test('a pop-out keeps the environment of its window name when its URL lost it', () => {
  assert.equal(popoutWindowName(LIVE, 'chart'), 'bullward-live-chart')
  assert.notEqual(popoutWindowName(LIVE, 'chart'), popoutWindowName(PAPER, 'chart'))
  assert.equal(pageEnvironment(page('?source=live&panel=chart', { name: 'bullward-live-chart' })), LIVE)
  assert.equal(pageEnvironment(page('?source=live&panel=chart', { name: 'bullward-paper-chart' })), PAPER)
  assert.equal(pageEnvironment(page('?source=live&panel=chart&env=live', { name: 'bullward-paper-chart' })), LIVE)
  // A normal page opened in a former pop-out window is not pinned.
  assert.equal(pageEnvironment(page('?source=live', { name: 'bullward-live-chart' })), PAPER)
})

test('a pop-out reads the main window environment and never changes its own', () => {
  const storage = store()
  const opener = page('?source=live')
  const popout = page('?source=live&panel=chart', { name: 'bullward-paper-chart', opener, localStorage: storage })
  assert.equal(mainEnvironment(popout), PAPER)
  opener.location.search = '?source=live&env=live'                 // the main window switched
  announceEnvironment(storage, LIVE, 1)
  assert.equal(mainEnvironment(popout), LIVE)
  assert.equal(pageEnvironment(popout), PAPER)
  // Another tab's switch does not matter while the opener is there. Without it, the last main window counts.
  announceEnvironment(storage, PAPER, 2)
  assert.equal(mainEnvironment(popout), LIVE)
  popout.opener = null
  assert.equal(mainEnvironment(popout), PAPER)
  storage.values[MAIN_ENVIRONMENT_KEY] = '{broken'
  assert.equal(mainEnvironment(popout), null)
})

test('announcing the same environment twice still changes the stored value, so open pop-outs hear it', () => {
  const storage = store()
  announceEnvironment(storage, LIVE, 1)
  const first = storage.values[MAIN_ENVIRONMENT_KEY]
  announceEnvironment(storage, LIVE, 2)
  assert.notEqual(storage.values[MAIN_ENVIRONMENT_KEY], first)
})

test('the selected account is stored per environment and profile', () => {
  assert.notEqual(liveAccountKey('p1'), portfolioKey('p1'))
  assert.notEqual(liveAccountKey('p1'), liveAccountKey('p2'))
})

test('only LIVE paths of this origin are LIVE', () => {
  for (const url of ['/api/live', '/api/live/accounts', '/api/live/accounts?days=1', '/api/live/brokers/schwab/connect']) {
    assert.equal(isLivePath(url), true, url)
  }
  for (const url of ['/api/liveness', '/api/paper?book=live', '/api/candles/live', '/api/paper/live/', '/api/live/../paper',
    'https://example.test/api/live/accounts', '//example.test/api/live/accounts', 'http://[']) {
    assert.equal(isLivePath(url), false, url)
  }
})

test('the environment header is on every LIVE request and on no other', () => {
  const header = options => new Headers(options?.headers).get('X-Bullward-Environment')
  assert.equal(header(environmentRequest('/api/live/accounts')), 'live')
  const sent = environmentRequest('/api/live/accounts', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })
  assert.equal(header(sent), 'live')
  assert.equal(sent.headers.get('content-type'), 'application/json')
  assert.equal(sent.method, 'POST')
  assert.equal(header(environmentRequest('/api/workspace')), null)
  assert.equal(header(environmentRequest('/api/paper', { headers: { 'x-bullward-environment': 'live' } })), null)
  const untouched = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }
  assert.equal(environmentRequest('/api/paper/orders', untouched), untouched)
})

test('a LIVE account id never leaves in a paper request', () => {
  assert.throws(() => environmentRequest('/api/paper?book=' + ID), /LIVE account/)
  assert.throws(() => environmentRequest('/api/paper?book=lv%5F' + 'a'.repeat(32)), /LIVE account/)
  assert.throws(() => environmentRequest('/api/paper/orders', { method: 'POST', body: JSON.stringify({ book: ID }) }), /LIVE account/)
  assert.throws(() => environmentRequest('/api/chart-agent', { method: 'POST', body: JSON.stringify({ question: 'What is ' + ID }) }), /LIVE account/)
  assert.doesNotThrow(() => environmentRequest(`/api/live/accounts/${ID}/holdings`))
})

test('a response that arrives after an account change is dropped and its request aborted', async () => {
  const scope = createRequestScope()
  const old = later()
  const seen = []
  let signal
  const first = scope.run(s => { signal = s; return old.promise }, value => seen.push(value), error => seen.push(error))
  scope.next()
  assert.equal(signal.aborted, true)
  const second = scope.run(async () => 'new account', value => seen.push(value))
  old.resolve('old account')
  assert.equal(await first, false)
  assert.equal(await second, true)
  assert.deepEqual(seen, ['new account'])
})

test('a late failure is dropped too, and a current one is reported', async () => {
  const scope = createRequestScope()
  const old = later()
  const errors = []
  const first = scope.run(() => old.promise, () => {}, error => errors.push(error.message))
  scope.next()
  old.reject(new Error('old'))
  assert.equal(await first, false)
  await scope.run(async () => { throw new Error('current') }, () => {}, error => errors.push(error.message))
  assert.deepEqual(errors, ['current'])
})

test('switching the environment drops every open request of the page', async () => {
  const scopes = [createRequestScope(), createRequestScope()]
  const answers = [later(), later()]
  const seen = []
  const runs = scopes.map((scope, i) => scope.run(() => answers[i].promise, value => seen.push(value)))
  endEnvironment()
  answers.forEach(answer => answer.resolve('late'))
  assert.deepEqual(await Promise.all(runs), [false, false])
  assert.deepEqual(seen, [])
})

test('a disposed scope never applies anything again', async () => {
  const scope = createRequestScope()
  const answer = later()
  const seen = []
  const run = scope.run(() => answer.promise, value => seen.push(value))
  scope.dispose()
  answer.resolve(1)
  assert.equal(await run, false)
  assert.equal(await scope.run(async () => 2, value => seen.push(value)), false)
  assert.deepEqual(seen, [])
})

test('LIVE needs the open profile to be the signed-in one, with a password', () => {
  const mine = { id: 'p1', has_credentials: true }
  const local = { id: 'p2', has_credentials: false }
  const account = { id: 'p1' }
  assert.equal(liveAccess({ loaded: false, profile: mine, account }), 'checking')
  assert.equal(liveAccess({ loaded: true, profile: undefined, account }), 'checking')
  assert.equal(liveAccess({ loaded: true, profile: mine, account }), 'ok')
  assert.equal(liveAccess({ loaded: true, profile: mine, account: null }), 'signed_out')
  assert.equal(liveAccess({ loaded: true, profile: local, account: null }), 'no_password')
  assert.equal(liveAccess({ loaded: true, profile: local, account }), 'other_profile')
})

test('chat is only there for a profile that is open', () => {
  const app = { profile: { id: 'p' }, screen: '', elsewhere: '', live: false, access: 'signed_out' }
  assert.equal(chatAllowed(app), true)
  assert.equal(chatAllowed({ ...app, screen: 'signin' }), false)
  assert.equal(chatAllowed({ ...app, elsewhere: 'live' }), false)
  assert.equal(chatAllowed({ ...app, profile: undefined }), false)
  for (const access of ['checking', 'signed_out', 'no_password', 'other_profile']) assert.equal(chatAllowed({ ...app, live: true, access }), false)
  assert.equal(chatAllowed({ ...app, live: true, access: 'ok' }), true)
})

test('LIVE only says that paper automation runs', () => {
  assert.equal(paperRunning(null), false)
  assert.equal(paperRunning({ automations_by_state: { running: 0, waiting_open: 0, paused: 2 } }), false)
  assert.equal(paperRunning({ automations_by_state: { running: 1, waiting_open: 0, paused: 0 } }), true)
  assert.equal(paperRunning({ automations_by_state: { running: 0, waiting_open: 1, paused: 0 } }), true)
})

test('the LIVE colors pass contrast in both themes and are not used for anything else', () => {
  const css = readFileSync(new URL('./style.css', import.meta.url), 'utf8')
  const block = selector => css.slice(css.indexOf(selector + ' {\n  --term-bg'), css.indexOf('}', css.indexOf(selector + ' {\n  --term-bg')))
  const light = block(':root'), dark = block(':root[data-theme=dark]')
  const token = (theme, name) => new RegExp(`--${name}: (#[0-9a-f]{6})`).exec(theme)?.[1]
  const luminance = hex => [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map(c => c <= .03928 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4)
    .reduce((sum, c, i) => sum + c * [.2126, .7152, .0722][i], 0)
  const contrast = (a, b) => {
    const [high, low] = [luminance(a), luminance(b)].sort((x, y) => y - x)
    return (high + .05) / (low + .05)
  }
  for (const theme of [light, dark]) {
    const live = token(theme, 'env-live')
    assert.ok(contrast(live, token(theme, 'env-live-text')) >= 4.5)
    assert.ok(contrast(token(theme, 'env-live-ink'), token(theme, 'term-surface')) >= 4.5)
    assert.ok(contrast(token(theme, 'env-live-ink'), token(theme, 'env-live-soft')) >= 4.5)
    assert.ok(contrast(live, token(theme, 'term-bg')) >= 3)
    for (const taken of ['term-accent', 'term-buy', 'term-sell', 'term-warn', 'term-pos', 'term-neg']) assert.notEqual(live, token(theme, taken))
  }
})
