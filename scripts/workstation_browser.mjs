import assert from 'node:assert/strict'
import { mkdir, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'

const [endpoint, base] = process.argv.slice(2)
const socket = new WebSocket(endpoint)
const pending = new Map()
let id = 0
let sessionId
const demoRequests = []
let trackDemo = false
// Page API reads still running (Fetch/XHR), so a check can wait for the app's startup reads to settle.
const apiInFlight = new Map()

socket.addEventListener('message', ({ data }) => {
  const reply = JSON.parse(data)
  if (reply.sessionId === sessionId) {
    const { requestId, type, request } = reply.params ?? {}
    if (reply.method === 'Network.requestWillBeSent' && ['Fetch', 'XHR'].includes(type)) apiInFlight.set(requestId, request.url)
    else if (['Network.loadingFinished', 'Network.loadingFailed'].includes(reply.method)) apiInFlight.delete(requestId)
  }
  if (trackDemo && reply.sessionId === sessionId) {
    const url = reply.params?.request?.url ?? reply.params?.url
    if (url && ['Network.requestWillBeSent', 'Network.webSocketCreated'].includes(reply.method)) {
      demoRequests.push({ url, headers: reply.params?.request?.headers ?? {} })
    }
  }
  const command = pending.get(reply.id)
  if (!command) return
  if (reply.error) command.reject(new Error(reply.error.message))
  else command.resolve(reply.result)
})
socket.addEventListener('close', () => {
  for (const command of pending.values()) command.reject(new Error('Browser connection closed'))
})

function send(method, params = {}, attached = true) {
  const requestId = ++id
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Browser command timed out: ' + method)), 8000)
    pending.set(requestId, {
      resolve: (value) => { clearTimeout(timer); resolve(value) },
      reject: (error) => { clearTimeout(timer); reject(error) },
    })
    socket.send(JSON.stringify({ id: requestId, method, params, sessionId: attached ? sessionId : undefined }))
  }).finally(() => pending.delete(requestId))
}

async function evaluate(fn, ...args) {
  const { result, exceptionDetails } = await send('Runtime.evaluate', {
    expression: '(' + fn.toString() + ')(...' + JSON.stringify(args) + ')',
    userGesture: true,
    returnByValue: true,
    awaitPromise: true,
  })
  if (exceptionDetails) throw new Error(result.description || exceptionDetails.text)
  return result.value
}

async function wait(description, fn, ...args) {
  const deadline = Date.now() + 15_000
  while (Date.now() < deadline) {
    const value = await evaluate(fn, ...args).catch(error => {
      // A link or reload can replace the document between two polling attempts.
      if (/Inspected target navigated|Execution context was destroyed|Cannot find context/.test(error.message)) return false
      throw error
    })
    if (value) return value
    await delay(100)
  }
  throw new Error('Timed out waiting for ' + description)
}

async function button(name) {
  await wait('enabled ' + name, (label) => {
    const target = [...document.querySelectorAll('button')].find((item) =>
      !item.disabled && item.getClientRects().length &&
      (item.getAttribute('aria-label') ?? item.innerText.trim()) === label)
    if (!target) return false
    target.click()
    return true
  }, name)
}

async function submitManualOrder(action) {
  if (action === 'Close position') {
    await button('Close position')
  } else {
    await button(action)
    await button('Review ' + action)
  }
  await wait('confirm ' + action, () => {
    const btn = document.querySelector('[data-testid="order-confirm-submit"]')
    if (!btn || btn.disabled) return false
    btn.click()
    return true
  })
}

async function field(selector, value) {
  await wait(selector, (query, input) => {
    const target = document.querySelector(query)
    if (!target || target.disabled) return false
    target.value = input
    target.dispatchEvent(new Event('input', { bubbles: true }))
    target.dispatchEvent(new Event('change', { bubbles: true }))
    return true
  }, selector, value)
}

async function text(selector, expected, exact = false) {
  await wait(selector + ' to show ' + expected, (query, value, exact) => {
    const element = document.querySelector(query)
    if (!element?.getClientRects().length) return false
    return exact ? element.innerText.trim() === value : element.innerText.includes(value)
  }, selector, expected, exact)
}

// Sets the details element that is, or contains-nearest, the selector. Waits for it to exist.
async function openDisclosure(selector) {
  await wait('open ' + selector, query => {
    const details = document.querySelector(query)?.closest('details')
    if (!details) return false
    details.open = true
    return true
  }, selector)
}

async function step(time) {
  await button('Next observation')
  await text('.replay-progress dd', 'T' + time)
}

async function selectCandle(time) {
  if (!await evaluate(() => !!document.querySelector('#candle-data'))) await button('Show more candles')
  await wait('selectable candle ' + time, (value) => {
    const button = [...document.querySelectorAll('.time-button')]
      .find((item) => item.innerText.endsWith(value))
    if (!button) return false
    button.click()
    return button.getClientRects().length > 0
  }, time)
}

async function indicator(value, name = 'Smoke SMA') {
  await wait(name + ' value ' + value, (expected, name) => {
    const label = [...document.querySelectorAll('.indicator-values dt')]
      .find((item) => item.innerText === name)
    return label?.nextElementSibling.innerText === expected
  }, value, name)
}

async function checkIndicatorGuidance() {
  await send('Page.navigate', { url: base + '/?source=replay' })
  await button('Restart replay')
  await text('.replay-progress dd', 'T14:30:05')
  await wait('highlighted replay dates at the chart', () => {
    const label = document.querySelector('.chart-panel .replay-range')
    return label?.getClientRects().length && /Replay of Nov 9, 2026\s+– Nov 9, 2026 UTC/.test(label.textContent)
  })
  for (const time of ['14:31:05', '14:32:05', '14:33:05']) await step(time)
  await wait('sample chart', () => !!document.querySelector('.chart-panel canvas'))
  assert.equal(await evaluate(() => !!document.querySelector('#indicator-heading')), false, 'Indicators settings panel must be removed')
  assert.equal((await fetch(base + '/api/indicators', { method: 'POST' })).status, 404)
  await field('#candle-time', '2026-11-09T14:32:00Z')
  await evaluate(() => document.querySelector('.chart-indicators summary').click())
  for (const label of ['EMA', 'RSI', 'VWAP', 'MACD']) await button(label)
  await indicator('Unavailable', 'EMA (20)')
  await indicator('Unavailable', 'RSI (14)')
  await indicator('65.00 · partial session', 'Session VWAP')
  await indicator('Unavailable', 'MACD (12/26/9) · MACD')
  await indicator('Unavailable', 'MACD (12/26/9) · Signal')
  await indicator('Unavailable', 'MACD (12/26/9) · Histogram')
  await text('.indicator-legend', 'Session VWAP')
  assert.equal(await evaluate(() => document.querySelector('.chart-canvas').style.getPropertyValue('--oscillator-height')), '200px')
  await button('RSI')
  await wait('RSI pane hidden', () =>
    document.querySelector('.chart-canvas').style.getPropertyValue('--oscillator-height') === '100px')
  await button('RSI')
  await wait('RSI pane restored', () =>
    document.querySelector('.chart-canvas').style.getPropertyValue('--oscillator-height') === '200px')
  for (const label of ['EMA', 'RSI', 'VWAP', 'MACD']) await button(label)
  await wait('oscillator panes closed', () =>
    document.querySelector('.chart-canvas').style.getPropertyValue('--oscillator-height') === '0px')
  await evaluate(() => document.querySelector('.chart-indicators summary').click())
  console.log('Browser PASS: indicator settings panel removed; EMA, RSI, VWAP and MACD toggle directly from the chart menu with oscillator panes.')
}

async function checkTimeControls() {
  const above = '[aria-label="Chart time controls (above)"]'
  const below = '[aria-label="Chart time controls (below)"]'
  const replayProgress = '.replay-progress dd'
  await selectCandle('14:42')
  const pixels = () => [...document.querySelectorAll('.chart-panel canvas')].map(canvas => canvas.toDataURL()).join('')
  const initial = await evaluate(pixels)
  await evaluate((query) => document.querySelector(query + ' [aria-label="All loaded candles"]').click(), below)
  await wait('matching All preset above and below', (top, bottom) =>
    [top, bottom].every(query => document.querySelector(query + ' [aria-label="All loaded candles"]').ariaPressed === 'true'),
  above, below)
  await wait('All preset redraws the viewport', (initial) =>
    [...document.querySelectorAll('.chart-panel canvas')].map(canvas => canvas.toDataURL()).join('') !== initial,
  initial)
  await evaluate((query) => document.querySelector(query + ' [aria-label="Last day"]').click(), below)
  await wait('replayed 5m frame at the current receipt', () =>
    document.querySelector('#timeframe-below')?.value === '5m' &&
    document.querySelector('.chart-panel .interval')?.innerText.includes('5 minutes') &&
    [...document.querySelectorAll('#candle-time option')].length === 3)
  await text(replayProgress, 'T14:43:05')
  await text('.replay-controls', 'Replay complete')
  await field('#timeframe', '1m')
  await wait('matching 1m selectors with the day range retained', (query) =>
    document.querySelector('#timeframe-below')?.value === '1m' &&
    document.querySelector(query + ' [aria-label="Last day"]').ariaPressed === 'true' &&
    [...document.querySelectorAll('#candle-time option')].length > 3, below)
  await text(replayProgress, 'T14:43:05')
  console.log('Browser PASS: synchronized range controls redraw the chart; switching between 5m and 1m preserves the replay receipt.')
}

async function fixture(path, method = 'GET') {
  const response = await fetch(new URL('/api/workstation-smoke/' + path, base), {
    method, signal: AbortSignal.timeout(5000),
  })
  assert.equal(response.status, 200, path)
  return response.json()
}

async function counts(orders, fills) {
  const state = await fixture('state')
  assert.deepEqual([state.orders, state.fills], [orders, fills])
  return state
}

async function job(time, action, status, detail = '') {
  await openDisclosure('[data-testid="paper-replay-history-disclosure"]')
  return wait('automation ' + time + ' ' + action + ' ' + status + ' ' + detail, (time, action, status, detail) => {
    const row = [...document.querySelectorAll('[aria-label="Paper automation history"] tbody tr')]
      .find((item) => item.cells[0].innerText.includes(time))
    return row?.cells[2].innerText === action && row.cells[4].querySelector('strong').innerText === status
      && row.innerText.includes(detail)
  }, time, action, status, detail)
}

async function checkDisclosureControls() {
  assert.deepEqual(await evaluate(() => [!!document.querySelector('#crossover-list'), !!document.querySelector('#candle-data')]), [false, false], 'Lists must be absent from DOM by default')
  await wait('available crossovers', () => document.querySelector('[aria-controls="crossover-list"]')?.innerText.match(/\([1-9]/))
  await evaluate(() => document.querySelector('[aria-controls="crossover-list"]').click())
  await wait('rendered crossover list', () => document.querySelectorAll('#crossover-list button').length > 0)
  await evaluate(() => document.querySelector('[aria-controls="crossover-list"]').click())
  assert.equal(await evaluate(() => document.querySelector('#crossover-list')), null)
  await button('Show more candles')
  await wait('rendered candle rows', () => document.querySelectorAll('#candle-data tbody tr').length > 0)
  await button('Show fewer candles')
  assert.equal(await evaluate(() => document.querySelector('#candle-data')), null)
  const pixels = () => [...document.querySelectorAll('.chart-panel canvas')].map(canvas => canvas.toDataURL()).join('')
  const before = await evaluate(pixels)
  await evaluate(() => document.querySelector('.chart-indicators summary').click())
  await button('SMA')
  await wait('SMA legend hidden', () => !document.querySelector('.indicator-legend').innerText.includes('Short SMA'))
  await button('SMA')
  await text('.indicator-legend', 'Short SMA')
  await button('Show SMA markers')
  await wait('visible marker toggle active', () => document.querySelector('.marker-toggle')?.getAttribute('aria-pressed') === 'true')
  await delay(300)
  assert.notEqual(await evaluate(pixels), before, 'Showing SMA markers must change rendered chart pixels')
  await button('Hide SMA markers')
  await wait('marker toggle inactive', () => document.querySelector('.marker-toggle')?.getAttribute('aria-pressed') === 'false')
  await evaluate(() => document.querySelector('.chart-indicators summary').click())
  console.log('Browser PASS: crossover and candle lists absent until expanded and removed when collapsed; prominent marker toggle changes chart pixels.')
}

async function checkChart() {
  await selectCandle('14:34')
  assert.equal(await evaluate(() => !!document.querySelector('#indicator-heading')), false)
  await indicator('87.50', 'Short SMA (2)')
  await indicator('78.33', 'Long SMA (3)')
  console.log('Browser PASS: built-in Short SMA (87.50) and Long SMA (78.33) appear without an Indicators editor panel.')
}

async function checkAutomation() {
  await button('Restart replay')
  await text('.replay-progress dd', 'T14:30:05')
  for (const time of ['14:31:05', '14:32:05', '14:33:05', '14:34:05']) await step(time)
  await button('Start paper automation')
  await text('[aria-labelledby="automation-heading"] [role="status"]', 'Paper automation on')
  await text('[data-testid="automation-cash"]', '$1,000.00', true)
  await text('[data-testid="automation-shares"]', '0', true)
  await text('[aria-labelledby="paper-heading"]', 'zero fees')
  await counts(0, 0)

  await step('14:35:05')
  await job('14:34:00', 'buy', 'pending')
  await counts(1, 0)
  await step('14:35:15')
  await job('14:34:00', 'buy', 'filled', '4 share(s) at $100.00')
  const before = await counts(1, 1)
  assert.deepEqual(await fixture('duplicate', 'POST'), { row_id: null })
  assert.deepEqual(await counts(1, 1), before, 'Duplicate price changed the ledger or provider calls')

  await step('14:36:05')
  await job('14:35:00', 'hold', 'no_order')
  await step('14:37:05')
  await job('14:36:00', 'sell', 'pending')
  await counts(2, 1)
  await step('14:37:15')
  await job('14:36:00', 'sell', 'filled', '1 share(s) at $110.00')
  await step('14:37:25')
  await step('14:38:05')
  await job('14:37:00', 'hold', 'no_order')
  await step('14:39:05')
  await job('14:38:00', 'buy', 'skipped', 'reject_unsupported_signal')
  await counts(2, 2)

  await step('14:40:05')
  await job('14:39:00', 'hold', 'no_order')
  await step('14:41:05')
  await job('14:40:00', 'close', 'pending')
  await counts(3, 2)
  await step('14:41:15')
  await job('14:40:00', 'close', 'filled', '3 share(s) at $105.00')
  await text('[data-testid="paper-cash"]', '$1,025.00', true)
  await text('[data-testid="paper-shares"]', '0', true)
  const last = await wait('last fill P&L', () => {
    const rows = [...document.querySelectorAll('[aria-label="Paper profit and loss"] tbody tr')]
    const fill = rows.find((row) => row.cells[2].innerText === 'Fill' && row.cells[4].innerText === '$105.00')
    return fill && [...fill.cells].slice(5).map((cell) => cell.innerText)
  })
  assert.deepEqual(last, ['$1,025.00', '0', '$25.00', '$0.00', '$25.00'])

  await button('Stop paper automation')
  await text('[aria-labelledby="automation-heading"] [role="status"]', 'Paper automation off')
  const stopped = await counts(3, 3)
  await step('14:42:05')
  await step('14:43:05')
  await text('.replay-controls', 'Replay complete')
  await selectCandle('14:42')
  await text('.inspector-note', 'Interval ended')
  await evaluate(() => document.querySelector('[aria-controls="crossover-list"]').click())
  await text('.indicator-legend', 'SMA crossed up · Nov 9, 2026 14:42 UTC')
  assert.deepEqual(await counts(3, 3), stopped, 'A completed candle after Stop changed paper or model state')
  console.log('Browser PASS: 4 at $100, 1 at $110, 3 at $105; $1,025 cash, 0 shares, $25 realized, $0 unrealized; duplicate, veto and Stop added no fill.')
}

async function link(name) {
  await wait('link ' + name, (label) => {
    const target = [...document.querySelectorAll('a[href]')].find((item) =>
      item.getClientRects().length && (item.getAttribute('aria-label') ?? item.innerText.trim()) === label)
    if (!target) {
      // Replay, Backtest and Chat & voice live in the left menu drawer.
      const drawer = document.getElementById('nav-drawer')
      const button = document.querySelector('.menu-button')
      if (drawer && button?.getAttribute('aria-expanded') !== 'true' &&
          [...drawer.querySelectorAll('a[href]')].some((item) => item.textContent.trim() === label)) button.click()
      return false
    }
    target.click()
    return true
  }, name)
}

/** Runs checks in the window whose address contains `part`, and returns to this one. */
async function inWindow(part, work) {
  const main = sessionId
  let target
  for (const deadline = Date.now() + 15_000; !target; await delay(100)) {
    if (Date.now() > deadline) throw new Error('Timed out waiting for a window with ' + part)
    target = (await send('Target.getTargets', {}, false)).targetInfos.find(item => item.type === 'page' && item.url.includes(part))
  }
  sessionId = (await send('Target.attachToTarget', { targetId: target.targetId, flatten: true }, false)).sessionId
  try { await work() } finally { sessionId = main }
  return () => send('Target.closeTarget', { targetId: target.targetId }, false)
}

async function checkListPopout() {
  await button('Pop out holdings')
  const marked = expected => wait('the pop-out marks ' + (expected || 'no ticker'), ticker =>
    (document.querySelector('.viewer-row[aria-current]')?.querySelector('.viewer-name strong').innerText ?? '') === ticker &&
      document.querySelectorAll('.viewer-row').length === 1, expected)
  const close = await inWindow('panel=holdings', async () => {
    await marked('SPY')
    assert.deepEqual(await evaluate(() => [document.title, Boolean(document.querySelector('.chart-panel, #manual-order, .app-header')),
      document.documentElement.scrollWidth > innerWidth]), ['Holdings · Bullward', false, false])
  })
  await field('#manual-order input[maxlength="16"]', 'AAPL')
  await button('Show in chart')
  await wait('the chart on AAPL', () => new URL(location.href).searchParams.get('symbol') === 'AAPL')
  await inWindow('panel=holdings', async () => {
    await marked('')
    await evaluate(() => document.querySelector('.viewer-row').click())
    await marked('SPY')
  })
  await wait('the chart back on SPY', () => new URL(location.href).searchParams.get('symbol') === 'SPY')
  await text('.stock-summary', 'SPY')
  await close()
  console.log('Browser PASS: Holdings in their own window follow the chart and choose its ticker.')
}

async function labeledField(name, value = null, optionLabel = null) {
  return wait(optionLabel ?? name, (name, value, optionLabel) => {
    const label = [...document.querySelectorAll('label')].find(item => item.control && item.getClientRects().length &&
      [...item.childNodes].filter(node => node !== item.control).map(node => node.textContent).join('').trim() === name)
    const control = label?.control ?? document.querySelector(`[aria-label="${name}"]`)
    if (!control || control.disabled || !control.getClientRects().length) return false
    if (optionLabel !== null) {
      return [...(control.options ?? [])].find(option => option.textContent.includes(optionLabel))?.value
    }
    if (value !== null) {
      if (control.options && ![...control.options].some(option => option.value === value)) return false
      control.value = value
      control.dispatchEvent(new Event('input', { bubbles: true }))
      control.dispatchEvent(new Event('change', { bubbles: true }))
    }
    return {
      value: control.value,
      options: [...(control.options ?? [])].map(option => ({ value: option.value, label: option.textContent.trim() })),
    }
  }, name, value, optionLabel)
}

async function workspace() {
  return evaluate(async () => {
    const profile = localStorage.getItem('invest-workspace-profile')
    const response = await fetch('/api/workspace' + (profile ? '?profile_id=' + encodeURIComponent(profile) : ''),
      { signal: AbortSignal.timeout(5000) })
    if (!response.ok) throw new Error('Workspace returned ' + response.status)
    return response.json()
  })
}

async function checkProfilesAndPortfolios() {
  await send('Page.navigate', { url: base + '/?source=live' })
  const defaults = await labeledField('Paper portfolio')
  assert.equal(defaults.value, 'live')
  assert.equal(defaults.options.length, 1)
  assert.match(defaults.options[0].label, /^\S+\s+Default.*\$1,000\.00.*0\.00%/)
  const initial = await workspace()
  const defaultProfile = initial.default_profile_id
  assert.deepEqual(initial.profiles.map(profile => profile.id), [defaultProfile])

  await link('User accounts')
  await text('h1', 'User accounts', true)
  await wait('right-aligned portfolios and avatar-only user account', () => {
    const header = document.querySelector('.app-header')
    const actions = document.querySelector('.header-actions')
    const avatar = actions?.querySelector('.profile-button')
    const nav = actions?.closest('nav')
    if (!header || !actions || !avatar || !nav) return false
    const box = header.getBoundingClientRect()
    const items = [...nav.children, ...header.querySelectorAll('.header-start, nav a, .header-actions > *')]
    const inside = items.every(el => {
      const rect = el.getBoundingClientRect()
      return rect.width === 0 || (rect.top >= box.top - 1 && rect.bottom <= box.bottom + 1)
    })
    return inside && avatar.children.length === 1 && actions.firstElementChild.classList.contains('paper-nav') &&
      Math.abs(actions.getBoundingClientRect().right - nav.getBoundingClientRect().right) < 2
  })
  try {
    await send('Emulation.setDeviceMetricsOverride', { width: 1920, height: 1080, deviceScaleFactor: 1, mobile: false })
    await wait('wide desktop top nav stays on one aligned row without clipping', () => {
      const header = document.querySelector('.app-header')
      const actions = document.querySelector('.header-actions')
      const links = [...document.querySelectorAll('.app-header nav > a')]
      if (!header || !actions || !links.length) return false
      const box = header.getBoundingClientRect()
      const firstMid = links[0].getBoundingClientRect().top + links[0].getBoundingClientRect().height / 2
      const actBox = actions.getBoundingClientRect()
      const actMid = actBox.top + actBox.height / 2
      return box.height <= 84 &&
        links.every(el => {
          const r = el.getBoundingClientRect()
          return r.top >= box.top - 1 && r.bottom <= box.bottom + 1 && Math.abs((r.top + r.height / 2) - firstMid) < 8
        }) &&
        actBox.top >= box.top - 1 && actBox.bottom <= box.bottom + 1 && Math.abs(actMid - firstMid) < 10
    })
  } finally {
    await send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false })
  }
  await link('Manage paper portfolios')
  await text('h1', 'Paper portfolios', true)
  await button('New paper portfolio')
  await text('#portfolio-details', 'Create a paper portfolio', true)
  await labeledField('Portfolio name', 'Smoke portfolio')
  await labeledField('Starting funds (USD)', '1200')
  const symbols = await labeledField('Portfolio symbol')
  const symbol = symbols.options.find(option => option.value !== symbols.value).value
  await labeledField('Portfolio symbol', symbol)
  await button('Create paper portfolio')
  const createdPortfolio = await labeledField('Paper portfolio', null, 'Smoke portfolio')
  const afterPortfolio = await workspace()
  assert.deepEqual(afterPortfolio.profiles.map(profile => profile.id), [defaultProfile])
  assert.equal(afterPortfolio.portfolios.length, 2)
  await labeledField('Paper portfolio', createdPortfolio)
  await text('[data-testid="paper-cash"]', '$1,200.00', true)
  assert.equal(await evaluate(() => Boolean(document.querySelector('[aria-labelledby="paper-heading"] form'))), false)
  await link('Chart')
  await field('[aria-labelledby="paper-heading"] input[type="number"]', '2')
  await submitManualOrder('Buy')
  // Outside regular hours the notice says what the order waits for.
  await wait('the order to be accepted', () => /pending|next regular open/.test(
    document.querySelector('[aria-labelledby="paper-heading"] [role="status"]')?.innerText ?? ''))
  assert.ok(Number.isSafeInteger((await fixture('portfolio-price/fill', 'POST')).row_id))
  await text('[data-testid="paper-shares"]', '2', true)
  await text('[data-testid="paper-cash"]', '$950.00', true)
  await text('[data-testid="held-shares"]', 'You own 2 shares of SPY in this account')
  await text('[data-testid="held-shares"]', '2 shares in all 2 paper accounts')
  await text('.alerts', 'BUY 2 SPY')
  await link('Dashboard')
  await text('.holdings', 'SPY')
  await text('.holdings', '2 shares')
  await link('Paper portfolios')
  await text('[aria-label="Positions"]', 'SPY')
  assert.ok(Number.isSafeInteger((await fixture('portfolio-price/mark', 'POST')).row_id))
  await labeledField('Paper portfolio', null, '$1,250.00 · +4.17%')
  await labeledField('Additional funds (USD)', '100')
  await button('Add simulated funds')
  await text('.portfolio-summary [role="status"]', '$100.00 added')
  await text('[data-testid="paper-cash"]', '$1,050.00', true)
  await labeledField('Paper portfolio', null, '$1,350.00 · +4.17%')
  const funded = (await workspace()).portfolios.find(item => item.id === createdPortfolio)
  assert.deepEqual([funded.starting_cash, funded.extra_funds, funded.total_contributed, funded.gain_loss].map(Number),
    [1200, 100, 1300, 50])

  await labeledField('Portfolio name', 'Smoke portfolio edited')
  await button('Save portfolio')
  await labeledField('Paper portfolio', null, 'Smoke portfolio edited')
  await labeledField('Paper portfolio', 'live')
  await text('[data-testid="paper-cash"]', '$1,000.00', true)
  await text('[aria-labelledby="portfolio-positions"]', 'No open positions.')

  await link('User accounts')
  await button('New user account')
  await text('#profile-form-heading', 'Create a user account', true)
  await labeledField('User display name', 'Smoke profile')
  const avatars = await labeledField('Profile picture')
  const avatar = avatars.options.find(option => option.value !== avatars.value).value
  await labeledField('Profile picture', avatar)
  await labeledField('Bio', 'Created in the workstation browser.')
  await button('Create user account')
  const newProfile = await labeledField('Active user account', null, 'Smoke profile')
  await labeledField('Active user account', newProfile)
  await labeledField('User display name', 'Smoke profile edited')
  await labeledField('Bio', 'Edited in the workstation browser.')
  await button('Save user account')
  await wait('renamed active profile in header', () =>
    document.querySelector('header [aria-label="User accounts"]')?.title === 'Smoke profile edited')
  await link('Chart')
  const other = await labeledField('Paper portfolio')
  assert.notEqual(other.value, 'live')
  assert.equal(other.options.length, 1)
  assert.match(other.options[0].label, /^\S+\s+Default.*\$1,000\.00.*0\.00%/)
  await send('Page.reload')
  await wait('active profile restored after reload', () =>
    document.querySelector('header [aria-label="User accounts"]')?.title === 'Smoke profile edited')
  assert.equal((await labeledField('Paper portfolio')).value, other.value)

  await link('User accounts')
  await labeledField('Active user account', defaultProfile)
  await link('Paper portfolios')
  await labeledField('Paper portfolio', createdPortfolio)
  await text('[aria-label="Positions"] tbody tr td', '2 shares', true)
  await link('Chart')
  assert.equal((await labeledField('Paper portfolio')).value, createdPortfolio)
  await send('Page.reload')
  assert.equal((await labeledField('Paper portfolio')).value, createdPortfolio)
  const state = await workspace()
  assert.equal(state.portfolios.find(item => item.id === createdPortfolio).symbol, symbol)
  assert.equal(state.profiles.find(item => item.id === newProfile).avatar, avatar)
  console.log('Browser PASS: custom starting funds, separate contributions and gains, isolated positions and active user after reload.')
}

async function checkDiscussion() {
  const url = new URL(base)
  const vetoed = url.searchParams.get('vetoed')
  await send('Page.navigate', { url: base })
  await text('.voice-findings', 'filled')
  for (const [question, selector, expected] of [
    ['What filled?', '[role=log]', '$993'],
    ['What was left?', '[role=log]', 'What was left?'],
    ['Fail', '[aria-label="Decision chat"] [role=alert]', 'could not reach'],
    ['Malformed', '[aria-label="Decision chat"] [role=alert]', 'no complete text'],
  ]) {
    await labeledField('Question', question)
    await button('Send question')
    await text(selector, expected)
  }
  for (const end of ['End voice', 'Disconnect fixture peer']) {
    await button('Start voice')
    await text('.automation-controls', 'Voice connected')
    await wait('remote audio', () => !!document.querySelector('audio')?.srcObject?.getAudioTracks().length)
    await button(end)
    await text('#voice-fixture-status', 'track ended')
    await text('.automation-controls', end === 'End voice' ? 'Voice ended' : 'Voice disconnected')
  }
  url.searchParams.set('decision', vetoed)
  url.searchParams.set('voice_fixture', 'failed')
  await send('Page.navigate', { url: url.href })
  await text('.voice-findings', 'skipped')
  await button('Start voice')
  await text('[role=alert]', 'HTTP 503')
  await text('#voice-fixture-status', 'track ended')
  url.searchParams.set('voice_fixture', 'denied')
  await send('Page.navigate', { url: url.href })
  await text('.voice-findings', 'skipped')
  await button('Start voice')
  await text('[role=alert]', 'denied')
  await text('.automation-controls', 'Microphone off')
  console.log('Browser PASS: controlled grounded chat, follow-up, malformed reply, outage, synthetic WebRTC, stop, disconnect, failed signaling and microphone denial.')
}

async function checkPlaybackAndBacktest() {
  await labeledField('Start date (UTC)', '2026-11-09')
  await labeledField('Through date (UTC)', '2026-11-09')
  await button('Play')
  await text('.replay-progress dd', 'T14:')
  await link('Dashboard')
  await text('.overview', 'Paper portfolios')
  await wait('dashboard chat at bottom right', () => {
    const box = document.querySelector('.chat-launch')?.getBoundingClientRect()
    return box && innerWidth-box.right < 40 && innerHeight-box.bottom < 40
  })
  await button('Toggle chart chat')
  await text('#chart-agent-title', 'Chat')
  await button('Close chat')
  await text('.markets', 'S&P 500 ETF')
  await text('.markets', '$500.00')
  await text('.markets', 'Oil ETF')
  await text('.markets', 'Bitcoin ETF')
  await text('.markets', 'Schwab quote service with Webull fallback')
  await button('Edit')
  await text('.market-editor', 'Customize dashboard cards')
  await field('.market-editor textarea', 'MSFT')
  await wait('paper portfolio market choice', () => !!document.querySelector('.portfolio-choices input'))
  await evaluate(() => document.querySelector('.portfolio-choices input').click())
  await button('Save cards')
  await text('.markets', 'MSFT')
  await text('.markets', '$250.00')
  await text('.markets', '$1,000.00')
  assert.equal(await evaluate(()=>document.querySelectorAll('.markets svg[role=img]').length),0)
  await text('.holdings', 'No open positions')
  await wait('dashboard without chart', () => !document.querySelector('.chart-panel, .replay-controls'))
  await text('.engine-status-toggle', 'Server · Feed off')
  await evaluate(() => document.querySelector('.engine-status-toggle').click())
  await text('#engine-status-panel', 'Backend reachable')
  await text('#engine-status-panel', 'Live feed disabled')
  await text('#engine-status-panel', 'Not enabled for')
  await text('#engine-status-panel', 'Paper simulation only')
  await send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
  await send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
  await wait('telemetry panel closed with focus restored', () =>
    !document.querySelector('#engine-status-panel') &&
    document.activeElement === document.querySelector('.engine-status-toggle'))
  await link('Technical')
  await text('.overview', 'SPY chart')
  await text('.overview', 'Webull OpenAPI')
  await send('Page.navigate', { url: base + '/?source=unknown-view' })
  await text('.route-notice', 'Unknown view')
  await text('.overview', 'Paper portfolios')
  // An unsupported ticker in a link says so instead of silently opening the default chart.
  await send('Page.navigate', { url: base + '/?source=live&symbol=%2FES' })
  await text('.route-notice', 'not a supported US stock or ETF ticker')
  await text('.market-session', 'SPY')
  await link('Dashboard')
  await link('Return to replay')
  await text('.replay-controls', 'Replay complete')
  await text('.replay-progress dd', 'T14:43:05')
  await link('Backtest')
  await button('Run backtest')
  await text('.backtest-result', '5 orders · 4 fills')
  await text('.backtest-result .paper-balances dd', '$1,040.00', true)
  await text('[aria-label="Backtest trades"]', 'filled')
  await link('Replay')
  await text('.replay-progress dd', 'T14:43:05')
  await send('Page.reload')
  await text('.replay-controls', 'Replay complete')
  await text('.replay-progress dd', 'T14:43:05')
  await submitManualOrder('Buy')
  await text('[data-testid="paper-shares"]', '1', true)
  await text('[data-testid="paper-cash"]', '$890.00', true)
  await text('.replay-progress dd', 'T14:43:05')
  await submitManualOrder('Close position')
  await text('[data-testid="paper-shares"]', '0', true)
  await button('Restart replay')
  await text('.replay-progress dd', 'T14:30:05')
  await submitManualOrder('Buy')
  await text('[data-testid="paper-cash"]', '$920.00', true)
  await text('.replay-progress dd', 'T14:30:05')
  await labeledField('Execution', 'next')
  await submitManualOrder('Close position')
  await text('[aria-labelledby="paper-heading"] [role="status"]', 'pending')
  await wait('fill existing pending manual order', () => {
    const target = [...document.querySelectorAll('button')].find(b => b.innerText.includes('now at $80.00'))
    if (!target || target.disabled) return false
    target.click()
    return true
  })
  await text('[data-testid="paper-cash"]', '$1,000.00', true)
  await text('.replay-progress dd', 'T14:30:05')
  console.log('Browser PASS: dashboard, technical status, replay restoration, paused and final fills, backtest and indicators.')
}

async function checkWebullChart() {
  const paper = new URL(base).searchParams.has('paper')
  await send('Page.navigate', { url: new URL('/?source=live' + (paper ? '&feed=paper' : ''), base).href })
  await wait('all sessions by default', () => document.querySelector('.stock-search select')?.value === 'ALL')
  if (paper) {
    await text('.market-session', 'PaperTrade sandbox')
    await wait('sandbox chart without execution', () => !!document.querySelector('.chart-panel canvas') &&
      !document.querySelector('.automation-controls, [aria-controls="chart-decision"]'))
  }
  for (const [session, interval] of [['RTH','1m'], ['PRE','1m'], ['ATH','1m'], ['OVN','1m'], ['ALL','1m'], ['RTH','5m'], ['RTH','1d']]) {
    const response = await fetch(new URL('/api/history?session=' + session + '&interval=' + interval + '&paper=' + paper, base))
    assert.equal(response.status, 200)
    const { candles } = await response.json()
    assert.ok(candles.length, 'No bars for ' + session)
    await field('.stock-search select', session)
    await field('#timeframe', interval)
    const last = candles.at(-1).candle
    await wait('rendered chart and matching inspector', (count, stamp, close) =>
      document.querySelector('.chart-panel canvas')?.width > 0 &&
      document.querySelector('#candle-time')?.options.length === Math.min(100, count) &&
      document.querySelector('#candle-time')?.value === stamp &&
      document.querySelector('[data-testid="selected-close"]')?.innerText === close,
      candles.length, last.timestamp, last.close.toFixed(2))
    await text('.indicator-legend', 'Short SMA')
    console.log('Chart PASS', session, interval, candles.length, last.timestamp, last.close)
  }
}

async function checkLongChart() {
  assert.equal(await fixture('long-chart', 'POST'), 1950)
  await send('Page.navigate', { url: base + '/?source=live' })
  await text('.market-session', '1,972 candles')
  await wait('live status and compact inspector without candle table', () =>
    document.querySelector('#candle-time')?.options.length === 100 &&
    !!document.querySelector('.market-state') &&
    !document.querySelector('.data-panel, .inspector .candle-pages'))
  await text('.stock-search select', '☾ Overnight')

  await evaluate(() => document.querySelector('.chart-canvas').scrollIntoView({ block: 'center' }))
  const point = await wait('visible price pane', () => {
    const canvas = [...document.querySelectorAll('.chart-canvas canvas')]
      .find(item => item.clientWidth > 150 && item.clientHeight > 100)
    if (!canvas) return false
    const { left, top, width } = canvas.getBoundingClientRect()
    const x = Math.floor(left + width / 2)
    const y = Math.floor(top + 60)
    return document.elementFromPoint(x, y)?.closest('.chart-canvas') ? { x, y } : false
  })
  const pixels = () => [...document.querySelectorAll('.chart-canvas canvas')].map(canvas => canvas.toDataURL()).join('')
  let previous = await evaluate(pixels)
  await send('Input.dispatchMouseEvent', { type: 'mouseWheel', ...point, deltaX: 0, deltaY: -120 })
  await wait('wheel zoom redraws the large chart', before =>
    [...document.querySelectorAll('.chart-canvas canvas')].map(canvas => canvas.toDataURL()).join('') !== before, previous)
  await send('Input.dispatchMouseEvent', { type: 'mouseMoved', ...point })
  await evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
  previous = await evaluate(pixels)
  await send('Input.dispatchMouseEvent', { type: 'mousePressed', ...point, button: 'left', buttons: 1, clickCount: 1 })
  for (const distance of [20, 45, 85]) {
    await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: point.x + distance, y: point.y, buttons: 1 })
  }
  await wait('drag redraws the large chart', before =>
    [...document.querySelectorAll('.chart-canvas canvas')].map(canvas => canvas.toDataURL()).join('') !== before, previous)
  await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: point.x + 85, y: point.y, button: 'left', clickCount: 1 })
  console.log('Browser PASS: live status, hidden table, wheel zoom and drag on 1,972 candles.')
}

try {
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Browser could not open DevTools connection')), 8000)
    socket.addEventListener('open', () => { clearTimeout(timer); resolve() }, { once: true })
    socket.addEventListener('error', () => { clearTimeout(timer); reject(new Error('Browser DevTools connection failed')) }, { once: true })
  })
  const { targetId } = await send('Target.createTarget', { url: 'about:blank' }, false)
  const attached = await send('Target.attachToTarget', { targetId, flatten: true }, false)
  sessionId = attached.sessionId
  await send('Page.enable')
  if (new URL(base).searchParams.has('check-appearance')) {
    await send('Page.navigate',{url:base})
    await wait('automation controls with gaps',()=>{
      const row=document.querySelector('.automation-actions')
      return row && row.querySelectorAll('button').length>=2 && getComputedStyle(row).gap==='8px'
    })
    await button('Dark mode')
    await wait('dark theme and sun',()=>document.documentElement.dataset.theme==='dark' && !!document.querySelector('.theme-toggle circle'))
    await button('Light mode')
    await wait('light theme and moon',()=>document.documentElement.dataset.theme==='light' && !!document.querySelector('.theme-toggle svg > path'))
    console.log('Browser PASS: theme controls and automation gaps.')
  } else if (new URL(base).searchParams.has('vetoed')) await checkDiscussion()
  else if (new URL(base).searchParams.has('check-bars')) await checkWebullChart()
  else if (new URL(base).searchParams.has('check-demo')) await checkDemo()
  else if (new URL(base).searchParams.has('check-standing')) {
    await send('Page.navigate', { url: new URL('/', base).href })
    await wait('default local profile', () => localStorage.getItem('invest-workspace-profile'))
    await checkStandingAutomation()
  }
  else await checkWorkstation()
} catch (error) {
  console.error(error)
  if (sessionId) {
    try {
      console.error('Visible dashboard at failure:\n' + await evaluate(() => document.body.innerText.slice(0, 6500)))
    } catch { /* the browser may already have exited */ }
  }
  process.exitCode = 1
} finally {
  if (socket.readyState === WebSocket.OPEN) {
    await send('Browser.close', {}, false).catch(() => {})
    socket.close()
  }
}

async function checkWorkstation() {
  await send('Page.navigate', { url: base + '/?source=replay' })
  await button('Start paused')
  await text('.replay-progress dd', 'T14:30:05')
  for (const time of ['14:31:05', '14:32:05', '14:33:05', '14:34:05', '14:35:05']) await step(time)
  await checkDisclosureControls()
  await checkChart()
  await checkAutomation()
  await text('[aria-label="Paper automation history"]', 'Analyst call')
  await text('[aria-label="Paper automation history"]', 'Reviewer call')
  await selectCandle('14:41')
  const beforeManual = await counts(3, 3)
  assert.ok(await evaluate(()=>document.querySelector('#candle-inspector').getClientRects().length))
  await button('Ask about chart')
  await wait('visible analysis drawer', () => document.querySelector('.side-open #decision-title')?.getBoundingClientRect().top < innerHeight)
  await text('#chart-decision [role="alert"]', 'temporarily rate-limiting')
  await wait('retained chart and disabled retry during provider wait', () =>
    !!document.querySelector('#chart-decision figure img') &&
    !!document.querySelector('#chart-decision [role="alert"] button:disabled'))
  await button('Retry analysis of this chart')
  await text('#chart-decision', 'Final check · valid')
  await text('#chart-decision time', 'UTC')
  const attempts = (await counts(3, 3)).calls.slice(beforeManual.calls.length)
  assert.deepEqual(attempts.map(call => call.role), ['analyst', 'analyst', 'reviewer'])
  assert.equal(new Set(attempts.map(call => call.sha256)).size, 1)
  await checkAskAboutChartCard()
  await checkChartAgentChat()
  assert.equal((await fetch(base + '/api/chart-exercise', { method: 'POST' })).status, 404)
  assert.ok(Array.isArray((await (await fetch(base + '/api/history')).json()).candles))
  await checkTimeControls()
  await checkIndicatorGuidance()
  await checkPlaybackAndBacktest()
  await checkProfilesAndPortfolios()
  assert.equal(await fixture('chart-bars', 'POST'), 20)
  await checkWebullChart()
  await checkLongChart()
  await checkTickerSelection()
  await labeledField('Refresh','15')
  assert.equal(await evaluate(()=>localStorage.getItem('chart-refresh')),'15')
  await labeledField('Refresh','5')
  await button('Options chain')
  await text('.chain','15 min delay')
  await button('CALL 19 ask 2')
  await text('.chain','$200.00 at limit')
  const look=()=>[...document.querySelectorAll('.chain button[aria-pressed=true], #manual-order .term-mode-tabs button[aria-pressed=true]')]
    .map(item=>item.innerText.replace(/\s+/g,' ').trim().toLowerCase())
  assert.deepEqual(await evaluate(look),['options chain','2','ask 2.00'])
  await evaluate(()=>[...document.querySelectorAll('.term-picks button')].find(item=>/mid/i.test(item.innerText)).click())
  await text('.chain','$195.00 at limit')
  assert.deepEqual(await evaluate(look),['options chain','mid 1.95'])
  assert.equal(await evaluate(()=>!!document.querySelector('[data-testid="limit-misses"]')),
    await evaluate(()=>/Local paper/.test(document.querySelector('.chain form').innerText)))
  assert.equal(await evaluate(()=>document.querySelectorAll('.chain svg').length),2)
  const dated=await evaluate(()=>{
    const head=document.querySelector('[data-testid="chain-expiry"]'),day=head.querySelector('strong')
    return {text:head.innerText.replace(/\s+/g,' '),larger:parseFloat(getComputedStyle(day).fontSize)>=18}
  })
  assert.match(dated.text,/^[A-Z][a-z]{2}, [A-Z][a-z]{2} \d+, 20\d\d \d+ DTE /)
  assert.ok(dated.larger)
  await wait('the next expiration',()=>{
    const next=[...document.querySelectorAll('.chain button')].find(item=>/^Next expiration · Fri, Dec 23, 2039 · \d+ DTE$/.test(item.innerText.trim()))
    next?.click()
    return Boolean(next)
  })
  await wait('two expiration groups',()=>document.querySelectorAll('.chain tbody').length===2)
  await button('Shares')
  await checkVoiceHistory()
  await checkListsAndDesk()
  await checkWelcomeBack()
  await checkStrategyGateSettings()
  await checkHorizonPicker()
  await checkRecommendationsAndGate()
  await checkBacktestComparison()
  await checkAnalyzerFlow()
  await checkSchwabAndNews()
  await checkWatchlistScanner()
  await checkComparison()
  await checkHoldings()
  await checkSmallFeatures()
  await checkAllPortfoliosPositions()
  await checkAccountsAndOnboarding()
  await checkStandingAutomation()
  await checkFillAlerts()
  await checkCsvImports()
}

// Prompt 87 B-ui: Update on a paper portfolio and Append on a watchlist through the preview. Both targets are new, and no
// price is stored for their tickers, so every figure comes from the files. `check()` in workstation_fixture.py reads
// SQLite after the browser ends.
async function checkCsvImports() {
  const importer = '[data-testid="csv-import"]'
  const profile = await evaluate(() => localStorage.getItem('invest-workspace-profile'))
  const target = await evaluate(async owner => {
    const post = async (path, body) => {
      const response = await fetch('/api/profiles/' + owner + path, { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      if (!response.ok) throw new Error(path + ' returned ' + response.status)
      return response.json()
    }
    const portfolio = await post('/portfolios', { name: 'CSV import desk', symbol: '◆', starting_cash: '500',
      holdings_csv: 'Symbol,Quantity,Price,Cost Basis\nZZZA,2,50,90' })
    const list = await post('/watchlists', { name: 'CSV import list', tag: null, symbols: ['ZZZA'], data: '' })
    localStorage.setItem('invest-workspace-profile', owner)
    localStorage.setItem('invest-workspace-portfolio-' + owner, portfolio.id)
    return { portfolio: portfolio.id, list: list.id }
  }, profile)
  const upload = data => evaluate((query, rows) => {
    const transfer = new DataTransfer()
    transfer.items.add(new File([rows], 'import.csv'))
    const input = document.querySelector(query + ' input[type=file]')
    input.files = transfer.files
    input.dispatchEvent(new Event('change', { bubbles: true }))
  }, importer, data)
  const portfolio = async () => (await workspace()).portfolios.find(item => item.id === target.portfolio)
  const holdings = item => item.position_details.map(row => [row.symbol, row.shares, Number(row.basis)]).sort()
  const { orders, fills } = await fixture('state')

  await send('Page.navigate', { url: new URL('/?source=paper', base).href })
  await text('#portfolio-details', 'CSV import desk')
  const before = await portfolio()
  assert.deepEqual(holdings(before), [['ZZZA', 2, 90]])
  await openDisclosure(importer)
  await text(importer, 'recorded as money moved in or out, not as a gain or loss')
  await button('Update')
  await upload('Symbol,Quantity,Price,Cost Basis\nZZZA,5,50,240\nZZZB,3,20,60')
  await text(importer, 'Stock value $100.00 → $310.00 · $210.00 moves in')
  await text(importer + ' [data-group="modified"]', '2 → 5')
  await text(importer + ' [data-group="added"]', '+$60.00')
  assert.deepEqual(holdings(await portfolio()), holdings(before), 'a preview must change nothing')
  await button('Apply import')
  await text(importer, 'Import applied: 1 added, 1 changed. $210.00 moved in.')
  await text('[aria-label="Positions"]', 'ZZZB')
  await text('[aria-labelledby="portfolio-funding"]', '$210.00')
  const after = await portfolio()
  assert.deepEqual(holdings(after), [['ZZZA', 5, 240], ['ZZZB', 3, 60]])
  assert.deepEqual([Number(after.import_flow), Number(after.gain_loss) - Number(before.gain_loss)], [210, 0])
  await counts(orders, fills)

  await send('Page.navigate', { url: new URL('/?source=watchlists', base).href })
  await wait('the imported watchlist tab', () => {
    const tab = [...document.querySelectorAll('.wl-tab')].find(item => item.innerText.includes('CSV import list'))
    if (tab && tab.getAttribute('aria-selected') !== 'true') tab.click()
    return document.querySelector('.wl-main-panel h2')?.innerText.trim() === 'CSV import list'
  })
  await openDisclosure(importer)
  await button('Add new only')
  await upload('Symbol\nZZZA\nZZZC')
  await text(importer, 'Tickers 1 → 2')
  await text(importer + ' [data-group="rejected"]', 'ZZZA')
  await button('Apply import')
  await text(importer, 'Import applied: 1 added, 1 skipped.')
  await text('[data-testid="watchlist-table"]', 'ZZZC')
  const lists = await evaluate(async owner => (await fetch('/api/profiles/' + owner + '/watchlists')).json(), profile)
  assert.deepEqual(lists.find(list => list.id === target.list).rows.map(row => row.symbol), ['ZZZA', 'ZZZC'])
  console.log('Browser PASS: CSV Update on a paper portfolio and Append on a watchlist preview first, then apply as shown; no order, fill or gain.')
}

async function checkFillAlerts() {
  const script = await send('Page.addScriptToEvaluateOnNewDocument', { source: `(() => {
    const fetchApi = window.fetch.bind(window);
    window.fillNotifications = [];
    window.Notification = class {
      static permission = 'granted';
      constructor(title, options) { window.fillNotifications.push({ title, ...options }); }
    };
    window.fetch = (url, options) => {
      if (!String(url).includes('/fills?after=')) return fetchApi(url, options);
      const fills = [1, 2, 3, 4].map(id => ({
        id, name: 'Fixture Paper', side: id % 2 ? 'buy' : 'sell', quantity: 1,
        symbol: 'SPY', price: id + 100, executed_at: new Date(id * 1000).toISOString(),
        realized_pnl: id === 4 ? '-12.50' : '5.25',
      }));
      return Promise.resolve(Response.json({ cursor: 4, fills: window.fillNotifications.length ? [] : fills }));
    };
  })();` })
  await send('Page.navigate', { url: base + '/' })
  await text('.alerts .overflow', '(1 more notification)', true)
  assert.deepEqual(await evaluate(() => [...document.querySelectorAll('.alerts button strong')].map(node => node.className)),
    ['sell', 'buy', 'sell'])
  for (const theme of ['light', 'dark']) {
    const colors = await evaluate((mode) => {
      document.documentElement.dataset.theme = mode
      return [...document.querySelectorAll('.alerts button strong, .alerts button span.buy, .alerts button span.sell')]
        .map(node => getComputedStyle(node).color)
    }, theme)
    assert.deepEqual(colors, ['rgb(255, 115, 123)', 'rgb(255, 115, 123)', 'rgb(81, 227, 145)',
      'rgb(255, 115, 123)', 'rgb(81, 227, 145)'], theme + ' fill alert colors')
  }
  await text('.alerts button:first-child', 'Realized P&L -$12.50')
  await text('.alerts button:nth-child(3)', 'Realized P&L +$5.25')
  await wait('fill age updates', () => document.querySelector('.alerts time')?.textContent.includes('s ago'))
  await button('(1 more notification)')
  await text('.alerts button:nth-child(4)', 'BUY 1 SPY at $101.00')
  const notifications = await evaluate(() => window.fillNotifications)
  assert.equal(notifications.length, 4)
  assert.equal(notifications[3].body, 'Fixture Paper · Sold 1 SPY at $104.00')
  assert.equal(notifications[3].title, 'Paper trade filled')
  await send('Page.removeScriptToEvaluateOnNewDocument', script)
  console.log('Browser PASS: fill alert age, side colors, sell P&L, newest-first order, overflow, and desktop messages.')
}

async function standingEnabledBadge() {
  await wait('enabled running or waiting-open automation', () => [...document.querySelectorAll('main [role=status]')]
    .some(node => /\(AUTO TRADING\) · (Running|Waiting for the open)/.test(node.textContent)))
}

async function checkStandingAutomation() {
  const profile = await evaluate(() => localStorage.getItem('invest-workspace-profile'))
  const setup = await fixture('standing?profile=' + encodeURIComponent(profile), 'POST')
  await evaluate((profileId, book) => localStorage.setItem('invest-workspace-portfolio-' + profileId, book),
    profile, setup.books[0])
  await send('Page.navigate', { url: new URL('/?source=automation', base).href })
  await wait('active standing run on the selected paper portfolio', () => {
    return Boolean(document.querySelector('.standing-heading > span'))
  })
  await openDisclosure('[data-testid="standing-history-disclosure"]')
  await text('.standing-days summary', '$12.00')
  await openDisclosure('[data-testid="standing-settings-disclosure"]')
  await labeledField('Daily loss %', '1.5')
  await button('Save automation settings')
  await text('.standing-form h3', 'Settings · v2')
  const state = await evaluate(async (first, second) => {
    const [history, run] = await Promise.all([
      fetch('/api/paper/automation/' + first + '/history').then(response => response.json()),
      fetch('/api/paper/automation/' + second).then(response => response.json()),
    ])
    return [history.version, history.settings.daily_loss, run.run.enabled]
  }, ...setup.runs)
  assert.deepEqual(state, [2, .015, 1])
  const pictures = process.env.INVEST_STANDING_SCREENSHOTS
  if (pictures) {
    await mkdir(pictures, { recursive: true })
    for (const theme of ['light', 'dark']) {
      if (await evaluate(() => document.documentElement.dataset.theme) !== theme) {
        await button(theme === 'dark' ? 'Dark mode' : 'Light mode')
      }
      for (const [width, height] of [[1440, 900], [390, 844]]) {
        await send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: false })
        await wait('standing history fits the viewport', async () => {
          const panel = document.querySelector('.standing-automation')
          panel.scrollIntoView({ block: 'start' })
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
          return panel.scrollWidth <= panel.clientWidth + 1 && panel.getBoundingClientRect().right <= innerWidth + 1
        })
        const { data } = await send('Page.captureScreenshot', { format: 'png' })
        await writeFile(join(pictures, `standing-${theme}-${width}.png`), Buffer.from(data, 'base64'))
      }
    }
    await send('Emulation.clearDeviceMetricsOverride')
    await button('Light mode')
  }
  await evaluate(async runs => {
    for (const run of runs) {
      const response = await fetch('/api/paper/automation/' + run + '/stop', { method: 'POST' })
      if (!response.ok || (await response.json()).run.enabled) throw new Error('Fixture run failed to stop')
    }
  }, setup.runs)
  console.log('Browser PASS: two portfolios retain independent standing runs; SQLite day history and an in-place settings version render.')
  await checkPerformanceJournal(setup.runs[0], setup.runs[1])
}

// Prompt 96: the Performance page shows a run's report card, daily record with its AI review, breakdowns, trades with a
// chart replay, skipped entries and a two-run comparison, all as the read API computes them from SQLite.
async function checkPerformanceJournal(run, other) {
  const seeded = await fixture('performance?run=' + run, 'POST')
  await send('Page.navigate', { url: new URL('/?source=performance&run=' + run, base).href })
  await text('h1', 'Performance', true)
  const api = await evaluate(id => fetch('/api/performance/runs/' + id).then(response => response.json()), run)
  assert.deepEqual([api.card.trades, api.card.net_pnl, api.card.profit_factor, api.card.wins], [seeded.trades, seeded.net_pnl, 4.5, 2])
  const card = await wait('report card for the selected run', () => {
    const tiles = [...document.querySelectorAll('[data-testid="performance-card"] .perf-tiles > div')]
    if (!tiles.length) return false
    return Object.fromEntries(tiles.map(tile => [tile.querySelector('dt').textContent.trim(), tile.querySelector('dd').innerText.trim()]))
  })
  assert.equal(card['Net realized'], '+$35.00', JSON.stringify(card))
  assert.match(card['Finished trades'], /^3\s+2W · 1L/, JSON.stringify(card))
  assert.equal(card['Profit factor'], '4.50')
  assert.match(card['Expectancy'], /^\+0\.58R/)
  await wait('the seeded run is the selected row', id => document.querySelector('[data-testid="performance-runs"] tr.selected')
    ?.textContent.includes('Standing A'), run)
  await button('Orb carried the day')
  await text('[data-testid="performance-review"]', 'Both orb trades closed above entry.')
  await text('[data-testid="performance-review"]', 'Test a later stop.')
  const playbooks = await wait('breakdown by playbook', () => [...document.querySelectorAll('[data-testid="performance-breakdown"] tbody tr')]
    .map(row => [row.querySelector('th').innerText.trim(), row.querySelector('td').innerText.trim()]))
  assert.deepEqual(playbooks, [['orb', '2'], ['vwap-reclaim', '1']])
  await wait('replay the first trade', () => {
    const replay = document.querySelector('[data-testid="performance-trades"] tbody tr .perf-row-button')
    if (!replay) return false
    replay.click()
    return true
  })
  const drawn = await wait('trade replay draws saved candles', () =>
    Number(document.querySelector('[data-testid="trade-replay"] [data-testid="bull-chart"]')?.dataset.candles ?? 0) || false)
  assert.ok(drawn >= 10, 'replay candles ' + drawn)
  await text('[data-testid="performance-session"]', 'Spread … above cap')
  await labeledField('With', other)
  await text('[data-testid="performance-compare"]', 'Net P&L')
  const pictures = process.env.INVEST_PERFORMANCE_SCREENSHOTS
  if (pictures) {
    await mkdir(pictures, { recursive: true })
    for (const [width, height] of [[1440, 2400], [390, 2400]]) {
      await send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: false })
      await evaluate(() => scrollTo(0, 0))
      await new Promise(resolve => setTimeout(resolve, 400))
      const { data } = await send('Page.captureScreenshot', { format: 'png' })
      await writeFile(join(pictures, `performance-${width}.png`), Buffer.from(data, 'base64'))
    }
    await send('Emulation.clearDeviceMetricsOverride')
  }
  console.log(`Browser PASS: the Performance page shows the run's report card (+$35.00, 3 trades, PF 4.50) as the read API computes it, ` +
    `the session's AI review, the playbook breakdown, a ${drawn}-candle trade replay, grouped skipped entries and a run comparison.`)
}

async function checkWelcomeBack() {
  const { profile, last_seen_at: stale } = await fixture('stale-presence', 'POST')
  await evaluate(id => localStorage.setItem('invest-workspace-profile', id), profile)
  await send('Page.navigate', { url: base + '/' })
  const dialog = '[data-testid="welcome-back"]'
  await wait('welcome back dialog with focus inside', selector => {
    const box = document.querySelector(selector)
    return box?.getAttribute('role') === 'dialog' && box.getAttribute('aria-modal') === 'true' &&
      document.getElementById(box.getAttribute('aria-labelledby'))?.textContent === 'Welcome back' &&
      box.contains(document.activeElement)
  }, dialog)
  const shown = await evaluate(selector => {
    const box = document.querySelector(selector)
    return {
      orders: Number(box.querySelector('[data-testid="welcome-orders"] strong').textContent),
      cards: box.querySelectorAll('.welcome-card').length,
      notes: [...box.querySelectorAll('.welcome-note')].map(item => item.className),
    }
  }, dialog)
  assert.ok(shown.orders >= 1, JSON.stringify(shown))
  assert.equal(shown.cards, 5)
  assert.ok(shown.notes.length && shown.notes.every(name => /welcome-note (good|warn|bad|info)/.test(name)), JSON.stringify(shown))
  assert.equal((await fixture('presence/' + profile)).last_seen_at, stale, 'no heartbeat while the window is open')
  // The market notice follows the real calendar: on a usual day there is none, in the top bar and in the window alike.
  await wait('market notice of the server in both places', async () => {
    const wanted = (await (await fetch('/api/market/days')).json()).notices.map(item => item.text).join('|')
    const shown = id => [...document.querySelectorAll(`[data-testid="${id}"] span`)].map(item => item.textContent).join('|')
    return shown('market-notice') === wanted && shown('welcome-market') === wanted
  })
  await evaluate(() => document.activeElement.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })))
  await wait('welcome back dismissed', selector => !document.querySelector(selector), dialog)
  let state = {}
  for (let attempt = 0; attempt < 50 && !(state.dismissed_at && state.last_seen_at > state.dismissed_at); attempt++) {
    await delay(100)
    state = await fixture('presence/' + profile)
  }
  assert.ok(state.dismissed_at && state.last_seen_at > state.dismissed_at, JSON.stringify(state))
  const beforeReload = await evaluate(() => performance.timeOrigin)
  await send('Page.reload')
  await wait('reloaded page with workspace', origin => performance.timeOrigin !== origin && !!document.querySelector('.profile-button'), beforeReload)
  let after = state
  for (let attempt = 0; attempt < 50 && after.last_seen_at === state.last_seen_at; attempt++) {
    await delay(100)
    after = await fixture('presence/' + profile)
  }
  assert.ok(after.last_seen_at > state.last_seen_at, 'reload checked the summary and resumed heartbeats')
  assert.equal(await evaluate(selector => !!document.querySelector(selector), dialog), false)
  console.log('Browser PASS: Welcome back opens once after a stale heartbeat, focuses inside, dismisses with Esc and records the dismissal.')
}

async function checkVoiceHistory() {
  // Prompt 78: the Chat agent has no voice (Gemini voice is retained but unmounted). A transcript saved with
  // earlier voice turns still renders, with a neutral label and no Gemini wording.
  await button('Toggle chart chat')
  await button('New chat')
  const key = await evaluate(() => Object.keys(sessionStorage).find(name => name.startsWith('bullward-chats:')))
  assert.ok(key, 'chat archive key')
  await evaluate(name => {
    const id = crypto.randomUUID()
    const chat = { id, ticker: 'SPY', title: 'Fixture question', updated: Date.now(),
      messages: [{ question: 'Fixture question', answer: 'Fixture spoken reply', voice: true }] }
    const saved = JSON.parse(localStorage.getItem(name) || '[]')
    localStorage.setItem(name, JSON.stringify([chat, ...saved]))
    sessionStorage.setItem(name, JSON.stringify(id))
  }, key)
  const previousDocument = await evaluate(() => performance.timeOrigin)
  await send('Page.reload')
  await wait('chat launcher in the reloaded document', (beforeReload) => {
    if (performance.timeOrigin === beforeReload) return false
    const launcher = document.querySelector('.chat-launch')
    if (!launcher || launcher.disabled) return false
    if (launcher.getAttribute('aria-expanded') !== 'true') { launcher.click(); return false }
    return true
  }, previousDocument)
  await text('#chart-agent-chat', 'Fixture spoken reply')
  await text('#chart-agent-chat article .reply-provider', 'Voice (earlier)')
  await text('#chart-agent-chat .chat-disclosure', 'Typed chat goes to DeepSeek, with OpenAI as fallback')
  await text('#chart-agent-chat .chat-data-note', 'DeepSeek is hosted in China')
  const panel = await evaluate(() => {
    const chat = document.querySelector('#chart-agent-chat')
    return { gemini: /Gemini/.test(chat.textContent), voiceButtons: [...chat.querySelectorAll('button')]
      .filter(item => /voice/i.test(item.textContent)).length, voiceBar: !!chat.querySelector('.voice-bar') }
  })
  assert.deepEqual(panel, { gemini: false, voiceButtons: 0, voiceBar: false })
  console.log('Browser PASS: chat has no voice control, discloses DeepSeek with OpenAI fallback and keeps earlier voice transcripts.')
}

async function checkListsAndDesk() {
  async function upload() {
    await evaluate(() => {
      const file = new File(['Symbol,Quantity,Price,Value $,Gain/Loss $\nSPY,2,50,100,10'], 'positions.csv')
      const transfer = new DataTransfer()
      transfer.items.add(file)
      const field = document.querySelector('input[type=file]')
      field.files = transfer.files
      field.dispatchEvent(new Event('change',{bubbles:true}))
    })
    await text('main','Reported P&L $10.00')
  }
  await link('Watchlists')
  await button('New watchlist')
  await field('main input[maxlength="48"]','Desk list')
  await upload()
  await button('Save watchlist')
  await text('main table','SPY')
  await wait('overhauled watchlists renders KPI summary and ticker icon', () =>
    Boolean(document.querySelector('[data-testid="watchlist-summary"]')) &&
    Boolean(document.querySelector('[data-testid="watchlist-table"] .stock-icon')))
  await send('Page.reload')
  await text('[data-testid="watchlist-table"]','$1,000.00')
  // Wait for the row link itself: the table total can render before the rows do.
  const analyzeHref = await wait('watchlist row links to the Trade Analyzer', () =>
    document.querySelector('[data-testid="watchlist-table"] a[title="Open Trade Analyzer"]')?.getAttribute('href') || false)
  assert.equal(analyzeHref, '/?source=analyzer&symbol=SPY')
  await button('CSV snapshot')
  await text('[data-testid="watchlist-table"]','$10.00')
  await link('Paper portfolios')
  await button('New paper portfolio')
  await labeledField('Portfolio name','Imported desk')
  await upload()
  await button('Create paper portfolio')
  await text('[aria-label="Positions"]','SPY')
  await text('.portfolio-summary','$90.00')
  await link('Paper Trade automation')
  await text('main','Imported desk')
  await text('.positions','SPY')
  await text('.closed-positions','No closed positions today.')
  await fixture('closed-history','POST')
  const beforeClosedReload = await evaluate(() => performance.timeOrigin)
  await send('Page.reload')
  await wait('reloaded automation page', origin => performance.timeOrigin !== origin && document.querySelector('main')?.innerText.includes('Imported desk'), beforeClosedReload)
  await wait('latest 5 same-day orders and flat Show older orders prompt', () => {
    const orders = document.querySelectorAll('.order-line')
    const toggle = document.querySelector('.older-orders-toggle')
    return orders.length === 5 && toggle?.innerText.trim() === 'Show older orders (3)' &&
      getComputedStyle(toggle).borderRadius === '0px'
  })
  await button('Show older orders (3)')
  await wait('all 8 orders shown after expanding', () =>
    document.querySelectorAll('.order-line').length === 8 &&
    document.querySelector('.older-orders-toggle')?.innerText.trim() === 'Hide older orders')
  await button('Hide older orders')
  await wait('collapsed back to 5 orders', () => document.querySelectorAll('.order-line').length === 5)
  await wait('Closed Positions below Positions with daily gains and losses', () => {
    const pos = document.querySelector('aside.positions')?.getBoundingClientRect()
    const closed = document.querySelector('.closed-positions')?.getBoundingClientRect()
    const textContent = document.querySelector('.closed-positions')?.innerText ?? ''
    return pos && closed && closed.top >= pos.bottom - 2 &&
      textContent.includes('TQQQ') && textContent.includes('+$10.00') &&
      textContent.includes('NVDA') && textContent.includes('-$5.00') &&
      !textContent.includes('AMD')
  })
  await labeledField('Closed positions range','monthly')
  await text('.closed-positions','AMD')
  await text('.closed-positions','+$20.00')
  await labeledField('Closed positions range','weekly')
  await wait('weekly excludes 10-day-old AMD', () => !document.querySelector('.closed-positions').innerText.includes('AMD'))
  await labeledField('Closed positions range','daily')
  await text('.paper-balances','Since import')
  // Prompt 93: Paper Trade automation keeps Active (24h+) and Legacy only (Guided is its own top-level page).
  await wait('Active (24h+) Multi-Sleeve default with curated 37-ticker universe and no Guided tab inside automation', () => {
    const modeButtons = [...document.querySelectorAll('[data-testid="automation-mode-switcher"] button')]
    return modeButtons.length === 2 &&
      modeButtons.map(b => b.dataset.mode).join(',') === 'active,legacy' &&
      modeButtons[0].getAttribute('aria-pressed') === 'true' &&
      document.querySelector('[data-testid="engine-multi-sleeve"]')?.getAttribute('aria-pressed') === 'true' &&
      document.querySelector('[data-testid="allow-overnight-toggle"]')?.checked === true &&
      document.querySelector('[data-testid="multi-day-options-sleeve"]')?.checked === false &&
      document.querySelector('[data-testid="universe-count"]')?.textContent.includes('37 / 45') &&
      !/reviewed first/i.test(document.querySelector('[data-testid="universe-group-precious_metals"]')?.textContent || '') &&
      /normal/i.test(document.querySelector('[data-testid="focus-toggle-GLD"]')?.textContent || '') &&
      Boolean(document.querySelector('[data-testid="universe-ticker-SPY"] [data-testid="in-position-badge"]'))
  })
  await button('Start Active (24h+) Multi-Sleeve')
  await standingEnabledBadge()
  const multiStart = (await fixture('state')).automation_starts.at(-1)
  assert.equal(multiStart.automation_mode, 'active')
  assert.equal(multiStart.horizon, 'multi_sleeve')
  assert.equal(multiStart.interval, '1d')
  assert.equal(multiStart.allow_overnight, true)
  // Switching to the other mode while a run is active must switch visibly and show a clear notice (never silent no-op).
  await evaluate(() => document.querySelector('[data-testid="automation-mode-switcher"] button[data-mode="legacy"]').click())
  await text('[data-testid="mode-conflict-notice"]', 'currently running Active (24h+) automation')
  await evaluate(() => document.querySelector('[data-testid="automation-mode-switcher"] button[data-mode="active"]').click())
  await wait('mode conflict notice clears on active mode', () => !document.querySelector('[data-testid="mode-conflict-notice"]'))
  await button('Stop automation')
  await text('main [role=status]', 'Stopped')
  console.log('Browser PASS: Active (24h+) Multi-Sleeve starts cleanly and mode switching explains running-mode conflicts.')

  // Prompt 78 E + Legacy options quarantine: switch to Legacy to inspect legacy options & small-portfolio warning.
  await evaluate(() => document.querySelector('[data-testid="automation-mode-switcher"] button[data-mode="legacy"]').click())
  await openDisclosure('[data-testid="automation-selection-note"]')
  await text('[data-testid="automation-selection-note"]','Strategies and timeframes are chosen per ticker')
  assert.equal(await evaluate(()=>Boolean(document.querySelector('[data-testid="automation-strategy"]'))),false)
  assert.equal(await evaluate(()=>/OpenAI \+ SMA|Uses OpenAI|⭐/.test(document.querySelector('main').innerText)),false)
  await openDisclosure('[data-testid="automation-review-disclosure"]')
  await wait('AI trade review and overnight holds default on in Legacy setup', () =>
    document.querySelector('[data-testid="automation-ai-review"]')?.checked === true &&
    document.querySelector('[data-testid="allow-overnight-toggle"]')?.checked === true)
  await labeledField('Trade instrument','true')
  await openDisclosure('[data-testid="automation-option-notes"]')
  await text('main','Long options only')
  await wait('small portfolio (< $6,000) shows options warning and override checkbox', () =>
    Boolean(document.querySelector('[data-testid="small-portfolio-options-warning"]')) &&
    document.querySelector('[data-testid="small-portfolio-options-override"]')?.checked === false)
  await wait('automation action spacing', () => {
    const style=getComputedStyle(document.querySelector('.automation-actions'))
    return parseFloat(style.columnGap)>0 && style.flexWrap==='wrap'
  })
  await labeledField('Trade instrument','both')
  await text('main','The AI compares shares and long options')
  await labeledField('Trade instrument','false')
  // Return to Active (24h+) -> Auto-Horizon Swing for per-ticker scorecard preview and start checks.
  await evaluate(() => document.querySelector('[data-testid="automation-mode-switcher"] button[data-mode="active"]').click())
  await evaluate(() => document.querySelector('[data-testid="engine-swing-auto"]').click())
  await labeledField('Risk per entry','aggressive')
  await text('.risk-settings','Risks 1.5% of portfolio equity')
  await labeledField('Risk per entry','balanced')
  await text('.risk-settings','Risks 1% of portfolio equity')
  await text('.paper-balances .positive-change','%')
  // Switch to SPY & QQQ Only preset, exclude QQQ, include MSFT -> 2 / 45 (SPY held + MSFT custom).
  await evaluate(() => document.querySelector('[data-testid="universe-preset-spy_qqq"]').click())
  await text('[data-testid="universe-count"]', '2 / 45')
  await evaluate(() => document.querySelector('[data-testid="exclude-toggle-QQQ"]').click())
  await text('[data-testid="universe-count"]', '1 / 45')
  await field('[data-testid="universe-search-input"]', 'msft')
  await evaluate(() => document.querySelector('[data-testid="universe-add-btn"]').click())
  await text('[data-testid="universe-count"]', '2 / 45')
  assert.equal(await evaluate(() => document.querySelector('[data-testid="exclude-toggle-SPY"]').disabled), true)
  assert.match(await evaluate(()=>document.querySelector('.return-rate').innerText),/\.\d{2}%$/)
  assert.equal(await evaluate(()=>document.querySelectorAll('.return-rate').length),2)
  await wait('untested tickers preview watch-only with proposals; confirm box outside the alert', () => {
    const rows = [...document.querySelectorAll('[data-testid="selection-row"]')]
    const banner = document.querySelector('[data-testid="failing-strategy-banner"]')
    const warning = document.querySelector('#start-gate-warning')
    const box = document.querySelector('[data-testid="gate-acknowledge-checkbox"]')
    const startBtn = document.querySelector('[data-testid="automation-start"]')
    const untested = document.querySelector('[data-testid="selection-untested"]')?.innerText ?? ''
    if (rows.length !== 2 || !banner || !warning || !box || !startBtn) return false
    if (!rows.every(row => row.innerText.includes('Watch-only') && row.querySelector('[data-testid="selection-proposal"]'))) return false
    if (document.querySelector('[data-testid="selection-mode"]')?.innerText.trim() !== 'PREVIEW') return false
    if (warning.getAttribute('role') !== 'alert' || warning.contains(box)) return false
    if (startBtn.disabled || startBtn.getAttribute('aria-describedby') !== 'start-gate-warning') return false
    if (!warning.innerText.includes('SPY') || !warning.innerText.includes('MSFT')) return false
    if (!untested.includes('SPY') || !untested.includes('MSFT')) return false
    box.click()
    return true
  })
  await evaluate(() => document.querySelector('[data-testid="automation-ai-review"]').click())
  await wait('AI review off hides options and disables the supervisor', () =>
    !document.querySelector('[data-testid="automation-ai-review"]').checked &&
    document.querySelector('[data-testid="automation-supervisor"]').disabled &&
    ![...document.querySelectorAll('label')].some(label => label.innerText.startsWith('Trade instrument')))
  await button('Start automation')
  await standingEnabledBadge()
  const deskStart = (await fixture('state')).automation_starts.at(-1)
  assert.equal(deskStart.selection, 'auto')
  assert.equal(deskStart.horizon_mode, 'auto')
  assert.equal(deskStart.allow_overnight, true)
  assert.equal(deskStart.ai_review, false)
  assert.equal(deskStart.strategy, null)
  assert.deepEqual(Object.keys(deskStart.confirmed).sort(), ['MSFT', 'SPY'])
  await wait('live run shows owner-confirmed selections', () => {
    const sources = [...document.querySelectorAll('[data-testid="selection-source"]')].map(el => el.innerText.trim())
    return document.querySelector('[data-testid="selection-mode"]')?.innerText.trim() === 'LIVE RUN' &&
      sources.length === 2 && sources.every(text => text === 'Owner confirmed')
  })
  await button('Stop automation')
  await text('main [role=status]','Stopped')
  await evaluate(() => document.querySelector('[data-testid="automation-ai-review"]').click())

  // Isolated overlapping-attach race test: hold Run A's already-fetched settings response after Run A's active snapshot
  // resolves, stop Run A and start Run B (simulating another tab), let Run B attach, then release the delayed Run A settings.
  const raceBook = await evaluate(() => document.querySelector('.setup-portfolio select')?.value)
  assert.ok(raceBook)
  await evaluate(() => {
    window.__origFetch = window.fetch
    window.__runAId = null
    window.__runAActiveResolved = false
    window.__slowSettingsReady = false
    let heldSettings = false
    window.fetch = (input, init) => {
      const url = typeof input === 'string' ? input : input?.url || ''
      if (url.includes('/api/paper/automation/active/')) {
        return window.__origFetch(input, init).then(async res => {
          try {
            const copy = await res.clone().json()
            if (window.__runAId && copy?.run?.id === window.__runAId) window.__runAActiveResolved = true
          } catch {}
          return res
        })
      }
      if (!heldSettings && url.includes('/api/paper/automation/settings/')) {
        heldSettings = true
        return window.__origFetch(input).then(res => new Promise(resolve => {
          window.__slowSettingsReady = true
          window.__releaseSlowSettings = () => resolve(res)
        }))
      }
      return window.__origFetch(input, init)
    }
  })
  const runA = await evaluate(async book => {
    const res = await window.__origFetch('/api/paper/automation/start', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ book, symbol: 'SPY', symbols: ['SPY'], horizon: 'multi_sleeve', horizon_mode: 'pinned', interval: '1d', allow_overnight: true, automation_mode: 'active' }),
    })
    const id = (await res.json()).run.id
    window.__runAId = id
    return id
  }, raceBook)
  await wait('first attach resolved Run A active snapshot and holds delayed settings', () =>
    window.__runAActiveResolved === true && window.__slowSettingsReady === true)
  const runB = await evaluate(async (book, oldId) => {
    await window.__origFetch('/api/paper/automation/' + oldId + '/stop', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })
    const res = await window.__origFetch('/api/paper/automation/start', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ book, symbol: 'SPY', symbols: ['SPY'], horizon: 'multi_sleeve', horizon_mode: 'pinned', interval: '1d', allow_overnight: true, automation_mode: 'active' }),
    })
    return (await res.json()).run.id
  }, raceBook, runA)
  assert.notEqual(runA, runB)
  await wait('second attach observes Run B with Stop enabled', () => {
    const stopBtn = [...document.querySelectorAll('button')].find(b => b.textContent.trim() === 'Stop automation')
    return Boolean(stopBtn && !stopBtn.disabled)
  })
  await evaluate(() => {
    window.__releaseSlowSettings()
    window.fetch = window.__origFetch
    delete window.__origFetch
    delete window.__releaseSlowSettings
    delete window.__runAId
    delete window.__runAActiveResolved
    delete window.__slowSettingsReady
  })
  await delay(250)
  await wait('delayed old Run A settings response does not clobber Run B or disable Stop', () => {
    const stopBtn = [...document.querySelectorAll('button')].find(b => b.textContent.trim() === 'Stop automation')
    return Boolean(stopBtn && !stopBtn.disabled)
  })
  await button('Stop automation')
  await text('main [role=status]', 'Stopped')
  assert.equal(await evaluate(async book => (await (await fetch('/api/paper/automation/active/' + book)).json()), raceBook), null)
  console.log('Browser PASS: overlapping attach discards delayed old Run A settings after Run B attaches.')

  await link('Chart')
  await text('.auto-label','(AUTO TRADING) · Off')
  await text('.chart-positions .viewer-row', 'SPY')
  await text('.viewer-price', '+1.01%')
  for (const width of [1440, 1024, 390]) {
    await send('Emulation.setDeviceMetricsOverride', { width, height: 900, deviceScaleFactor: 1, mobile: false })
    await wait('holdings fit the chart layout at ' + width, size => {
      const panel = document.querySelector('.chart-positions')
      const chart = document.querySelector('.chart-panel')?.getBoundingClientRect()
      const box = panel?.getBoundingClientRect()
      if (!chart || !box || panel.scrollWidth > panel.clientWidth + 1 || box.right > size) return false
      return size > 950 ? box.right <= chart.left : box.bottom <= chart.top
    }, width)
  }
  await send('Emulation.clearDeviceMetricsOverride')
  await button('Total P&L')
  await text('.viewer-price', '+$10.00')
  await button('Watchlists')
  await text('.chart-positions select', 'Desk list')
  await text('.viewer-price', '$500.00')
  await wait('watchlist selects chart with stock icon', () => {
    const row = document.querySelector('.viewer-row')
    if (!row?.querySelector('.stock-icon') || row.disabled) return false
    row.click()
    return true
  })
  await text('.stock-summary', 'SPY')
  await button('Holdings')
  console.log('Browser PASS: Chart holdings, position P&L, watchlist quote and chart selection.')
  await checkListPopout()
  await field('#manual-order input[maxlength="16"]','SPY')
  await button('Show in chart')
  await text('#manual-order','You own 2 shares')
  for(const [kind,side] of [['limit','Buy'],['stop','Sell']]) {
    await labeledField('Order type',kind)
    await labeledField(kind==='limit'?'Limit price (USD)':'Stop price (USD)','45')
    if(kind==='limit') await labeledField('Trading hours','extended')
    await submitManualOrder(side)
    await text('.pending-order',kind)
    await text('.pending-order',kind==='limit'?'Extended hours':'Regular hours')
    await evaluate(()=>document.querySelector('.pending-order button').click())
    await text('#manual-order [role=status]','cancelled')
  }
  await link('Paper portfolios')
  assert.equal((await labeledField('Submitted (ET)')).value,'today')
  await labeledField('Submitted (ET)','all')
  await text('.order-line','cancelled')
  assert.match(await evaluate(()=>document.querySelector('.order-line time').innerText), /E[DS]T/)
  await text('.order-line','SPY')
  await button('Delete portfolio')
  await button('Cancel')
  await button('Delete portfolio')
  await button('Confirm deletion')
  await wait('deleted portfolio removed', () => document.querySelector('#portfolio-details') &&
    !document.querySelector('main').innerText.includes('Imported desk'))
  console.log('Browser PASS: fill alert, ownership, watchlist CSV persistence, imported basis and multi-symbol SMA controls.')
}

async function checkAskAboutChartCard() {
  // Prompt 79: progress steps, compact card, Ask again with comparison, local history, earlier view and Discuss in chat.
  await text('#chart-decision .ask-steps', 'Analyst → reviewer')
  await text('[data-testid="assessment-card"]', 'accept')
  await text('[data-testid="assessment-card"]', 'constructed data')
  await button('Ask again')
  await text('#chart-decision [role="alert"]', 'temporarily rate-limiting')
  await text('[data-testid="assessment-compare"]', 'Both assessments need a returned choice to compare them.')
  await text('#chart-decision .recent-assessments', 'Recent SMOKE assessments')
  await wait('open the earlier valid assessment', () => {
    const row = [...document.querySelectorAll('#chart-decision .recent-assessments tbody tr')]
      .find(item => item.innerText.includes('valid'))
    row?.querySelector('button').click()
    return Boolean(row)
  })
  await text('#chart-decision .earlier-note', 'Viewing an earlier assessment')
  await text('#chart-decision', 'Final check · valid')
  await checkAssistantLayouts('[data-testid="assessment-card"]', 'chart-analysis')
  await button('Discuss in chat')
  await text('#chart-agent-chat article:last-child .shared-note', 'Shared from Ask about chart')
  await text('#chart-agent-chat article:last-child .assessment-summary', 'Choice: wait')
  await text('#chart-agent-chat .chat-context', 'Replay · SMOKE')
  await checkAssistantLayouts('#chart-agent-chat', 'chart-chat')
  await button('New chat')
  await button('Close chat')
  console.log('Browser PASS: Ask about chart steps, card, Ask again comparison, recent history and Discuss in chat.')
}

async function checkAssistantLayouts(selector, name) {
  const dir = process.env.INVEST_D2_SCREENSHOTS
  try {
    for (const theme of ['light', 'dark']) {
      if (await evaluate(() => document.documentElement.dataset.theme) !== theme) {
        await button(theme === 'dark' ? 'Dark mode' : 'Light mode')
      }
      for (const [width, height] of [[1280, 900], [390, 844]]) {
        await send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: false })
        const layout = await evaluate(async (query) => {
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
          const item = document.querySelector(query)
          const panel = item?.closest('.side-open')
          const action = item?.querySelector(query === '#chart-agent-chat' ? 'textarea' : '.card-actions button')
          if (!item || !panel || !action) return null
          const box = item.getBoundingClientRect()
          const { left: panelLeft, right: panelRight } = panel.getBoundingClientRect()
          const overflowing = panel.scrollWidth > panel.clientWidth + 1 ? [...panel.querySelectorAll('*')]
            .filter(el => el.getBoundingClientRect().right > panelRight && !el.closest('.table-scroll'))
            .slice(0, 8).map(el => `${el.tagName}.${el.className}`) : []
          return { width: innerWidth, theme: document.documentElement.dataset.theme, left: box.left, right: box.right,
            size: box.width, panelLeft, scroll: panel.scrollWidth, client: panel.clientWidth,
            actionRight: action.getBoundingClientRect().right, overflowing }
        }, selector)
        assert.ok(layout && layout.width === width && layout.theme === theme && layout.size > 0 &&
          layout.panelLeft >= 0 && layout.left >= 0 && layout.right <= width + 1 &&
          layout.scroll <= layout.client + 1 && layout.actionRight <= width + 1,
        `${name} ${theme} ${width}px layout: ${JSON.stringify(layout)}`)
        if (dir && ((theme === 'light' && width === 1280) || (theme === 'dark' && width === 390))) {
          const { data } = await send('Page.captureScreenshot', { format: 'png' })
          await mkdir(dir, { recursive: true })
          await writeFile(join(dir, `${name}-${width}.png`), Buffer.from(data, 'base64'))
        }
      }
    }
  } finally {
    await send('Emulation.clearDeviceMetricsOverride')
    if (await evaluate(() => document.documentElement.dataset.theme) === 'dark') await button('Light mode')
  }
  console.log(`Browser PASS: ${name} fits 1280px desktop and 390px portrait in light and dark mode.`)
}

async function checkChartAgentChat() {
  await button('Toggle chart chat')
  await wait('chat suggestions', () => document.querySelectorAll('.starters button').length >= 2)
  await text('#chart-agent-chat .chat-context', 'Chart · attached')
  await text('[data-testid="chat-provider-chip"]', 'no DeepSeek key')
  await evaluate(() => document.querySelector('.starters button').click())
  assert.match(await evaluate(() => document.querySelector('#chart-agent-question').value), /moving averages/)
  const panel = '#chart-agent-chat'
  const last = panel + ' article:last-child'
  const callCount = async () => (await counts(3, 3)).calls.length
  const before = await callCount()
  async function ask(question) {
    await field('#chart-agent-question', question)
    await wait('chart chat send', selector => {
      const button = document.querySelector(selector + ' form button')
      if (!button || button.disabled) return false
      button.click()
      return true
    }, panel)
  }
  await ask('What does WAIT mean?')
  await text(last, 'WAIT means stay flat')
  await text(last + ' summary', 'read_decision_rules')
  assert.equal(await callCount(), before)
  await ask('Should I wait?')
  await text(last, 'Do you want the WAIT rule or an assessment')
  assert.equal(await evaluate(selector => document.querySelectorAll(selector + ' details').length, last), 0)
  assert.equal(await callCount(), before)
  await button('Assess current chart')
  try {
    for (const summary of [last + ' .assessment-summary', '#chart-decision .assessment-summary']) {
      await text(summary, 'Choice: wait')
      await text(summary, 'Returned probability: 82.0%')
    }
  } catch (error) {
    console.error('Chart chat at failure:', await evaluate(selector => document.querySelector(selector)?.innerText, last))
    throw error
  }
  await evaluate(selector => document.querySelector(selector + ' details').open = true, last)
  const comparison = await evaluate(async selector => {
    const message = document.querySelector(selector)
    const tool = JSON.parse(message.querySelector('pre').innerText)
    const displayed = document.querySelector('#chart-decision .assessment-summary')
    const inChat = message.querySelector('.assessment-summary')
    const preview = document.querySelector('#chart-decision figure img')
    const digest = await crypto.subtle.digest('SHA-256', await (await fetch(preview.src)).arrayBuffer())
    return {
      saved: tool.id === displayed.dataset.decisionId && tool.snapshot_id === displayed.dataset.snapshotId,
      summary: inChat.innerText.replace(/\s+/g, ' ') === displayed.innerText.replace(/\s+/g, ' ') &&
        inChat.querySelector('strong').innerText === tool.facts.symbol &&
        inChat.querySelector('time').dateTime === tool.facts.decision_time &&
        tool.proposal === 'wait' && tool.probability === 0.82,
      answer: [...message.querySelectorAll('p')].some(p => p.innerText.includes(tool.explanation)),
      image: [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, '0')).join('') === tool.capture.sha256,
    }
  }, last)
  assert.deepEqual(comparison, { saved: true, summary: true, answer: true, image: true })
  assert.equal(await callCount(), before + 2)

  await selectCandle('14:40')
  await ask('Assess this chart.')
  await text(last + ' .assessment-summary', 'Choice: Unavailable')
  await evaluate(selector => document.querySelector(selector + ' details').open = true, last)
  await text(last + ' pre', '"status": "provider_error"')
  await text('#chart-decision', 'Final check · provider_error')
  assert.equal(await callCount(), before + 3)

  await selectCandle('14:41')
  await ask('Assess this chart slowly.')
  await selectCandle('14:40')
  await text(last, 'This result is for the earlier chart.')
  assert.equal(await evaluate(() => !!document.querySelector('#chart-decision .assessment-summary')), false)
  assert.equal(await callCount(), before + 5)
  await selectCandle('14:41')
  console.log('Browser PASS: chart chat rules, clarification, shared decision and PNG, tool failure, and late reply isolation.')
  await checkChartHistory(ask, callCount)
}

async function chartChatScreenshot(name, includeAnalysis = false) {
  const dir = process.env.INVEST_CHAT_SCREENSHOTS
  if (!dir) return
  const clip = await evaluate(async includeAnalysis => {
    const chat = document.querySelector('#chart-agent-chat')
    chat.querySelector('[role="log"]').style.maxHeight = 'none'
    window.scrollTo({ top: 0, left: 0, behavior: 'instant' })
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
    const start = chat.getBoundingClientRect()
    const end = includeAnalysis ? document.querySelector('#chart-decision').getBoundingClientRect() : start
    return { x: Math.max(0, Math.floor(start.left + scrollX - 6)), y: Math.max(0, Math.floor(start.top + scrollY - 80)),
      width: Math.ceil(start.width + 12), height: Math.ceil(end.bottom - start.top + 96), scale: 1 }
  }, includeAnalysis)
  try {
    const { data } = await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: true, clip })
    await mkdir(dir, { recursive: true })
    await writeFile(join(dir, name + '.png'), Buffer.from(data, 'base64'))
  } finally {
    await evaluate(() => {
      const log = document.querySelector('#chart-agent-chat [role="log"]')
      log.style.removeProperty('max-height')
      log.scrollTop = log.scrollHeight
    })
  }
}

async function checkChartHistory(ask, callCount) {
  const last = '#chart-agent-chat article:last-child'
  const readTool = async () => evaluate(selector => JSON.parse(document.querySelector(selector + ' details pre').textContent), last)
  const chatId = async () => evaluate(() => document.querySelector('#chart-agent-chat').dataset.conversation)
  const verifyAssessment = async (choice, probability, offset) => {
    await text(last + ' .assessment-summary', 'Choice: ' + choice)
    const result = await readTool()
    assert.equal(result.proposal, choice)
    assert.equal(result.probability, probability)
    assert.equal(result.facts.decision_time.slice(11, 16), offset)
    assert.equal(result.facts.symbol, 'SMOKE')
    assert.equal(await evaluate(() => document.querySelector('#chart-decision .assessment-summary')?.dataset.decisionId), result.id)
    for (const selector of [last, '#chart-decision']) {
      await text(selector + ' .assessment-summary', `Returned probability: ${(probability * 100).toFixed(1)}%`)
      await text(selector + ' .assessment-summary', offset + ' UTC')
    }
    return result
  }

  await button('New chat')
  await wait('focused chat drawer', () => document.activeElement.id === 'chart-agent-question' &&
    !!document.querySelector('.side-open #chart-agent-chat'))
  await button('Close chat')
  await button('Toggle chart chat')
  const conversation = await chatId()
  const before = await callCount()
  await ask('What does WAIT mean in this app?')
  await text(last, 'WAIT means stay flat')
  await text(last + ' summary', 'read_decision_rules')
  assert.equal((await readTool()).actions.wait, 'Stay flat in the paper account.')
  assert.equal(await callCount(), before)
  await chartChatScreenshot('01-wait-rule')
  await selectCandle('14:39')
  await ask("Run the decision on the chart I'm looking at. What do you recommend?")
  const first = await verifyAssessment('hold', 0.64, '14:40')
  assert.equal(await callCount(), before + 2)
  await chartChatScreenshot('02-first-assessment', true)

  await field('#chart-agent-question', 'Draft kept across reload')
  const previousDocument = await evaluate(() => performance.timeOrigin)
  await send('Page.reload')
  await wait('chat launcher in the reloaded document', (beforeReload) => {
    if (performance.timeOrigin === beforeReload) return false
    const launcher = document.querySelector('.chat-launch')
    if (!launcher || launcher.disabled) return false
    if (launcher.getAttribute('aria-expanded') !== 'true') launcher.click()
    return true
  }, previousDocument)
  await text(last, "Run the decision on the chart I'm looking at.")
  assert.equal(await evaluate(() => document.querySelector('#chart-agent-question').value), 'Draft kept across reload')
  assert.equal(await chatId(), conversation)
  await selectCandle('14:41')
  const compare = 'Run a new decision for this chart and compare it with the earlier assessment.'
  await ask(compare)
  const current = await verifyAssessment('wait', 0.82, '14:42')
  assert.notEqual(current.snapshot_id, first.snapshot_id)
  await text(last, 'Earlier SMOKE at 2026-11-09 14:40 UTC: hold (64.0% returned probability).')
  await text(last, 'Current SMOKE at 2026-11-09 14:42 UTC: wait (82.0% returned probability).')
  await text(last, 'The choice changed from hold to wait. The returned probability rose by 18.0 percentage points.')
  const earlier = await evaluate(selector => JSON.parse(document.querySelector(selector + ' details:last-child pre').textContent), last)
  assert.equal(earlier.id, first.id)
  assert.equal(await chatId(), conversation)
  assert.equal(await callCount(), before + 4)
  await chartChatScreenshot('03-comparison', true)

  await button('New chat')
  assert.notEqual(await chatId(), conversation)
  assert.equal(await evaluate(selector => document.querySelectorAll(selector).length, last), 0)
  await ask(compare)
  await verifyAssessment('wait', 0.82, '14:42')
  await text(last, 'There is no earlier assessment for this ticker and data mode in this chat.')
  assert.equal(await callCount(), before + 6)
  await chartChatScreenshot('04-new-chat', true)
  await evaluate(() => document.querySelectorAll('.saved-chat')[1].click())
  await text(last, 'Earlier SMOKE')
  assert.equal(await chatId(), conversation)
  await checkChatTools(ask)
  await button('Close chat')
  console.log('Browser PASS: rule, first assessment, comparison after refresh, matching choices and probabilities, and New chat isolation.')
}

async function checkChatTools(ask) {
  // Prompt 79: safe Markdown, cancel and retry, history search, rename and delete.
  const last = '#chart-agent-chat article:last-child'
  await ask('Format check')
  await text(last + ' .md strong', 'Rules')
  await text(last + ' .md', '<script>window.__bullwardXss = 1</script>')
  assert.deepEqual(await evaluate(selector => {
    const article = document.querySelector(selector)
    return { items: article.querySelectorAll('.md li').length, ticker: article.querySelector('.md-ticker')?.dataset.ticker,
      script: !!article.querySelector('script'), xss: window.__bullwardXss ?? null }
  }, last), { items: 2, ticker: 'SPY', script: false, xss: null })
  await ask('Explain WAIT, pause first.')
  await wait('chat cancel button', () => {
    const cancel = document.querySelector('#chart-agent-chat .chat-pending button')
    cancel?.click()
    return Boolean(cancel)
  })
  await text(last + ' .chat-error', 'Cancelled.')
  await button('Retry')
  await text(last, 'WAIT means stay flat')
  await field('#chart-agent-chat .history-search', 'no-such-chat-xyz')
  await text('#chart-agent-chat .history', 'No chats match')
  await field('#chart-agent-chat .history-search', '')
  const chats = await evaluate(() => document.querySelectorAll('.saved-chat').length)
  await evaluate(() => document.querySelector('.saved-row.current .saved-tools button').click())
  await wait('rename field', () => {
    const input = document.querySelector('.saved-row.current .rename input')
    if (!input) return false
    input.value = 'Smoke renamed chat'
    input.dispatchEvent(new Event('input', { bubbles: true }))
    input.form.requestSubmit()
    return true
  })
  await text('.saved-row.current .saved-chat', 'Smoke renamed chat')
  await button('Delete chat: Smoke renamed chat')
  await button('Confirm delete chat: Smoke renamed chat')
  await wait('deleted chat', count => document.querySelectorAll('.saved-chat').length === count - 1 &&
    !document.querySelector('#chart-agent-chat').innerText.includes('Smoke renamed chat'), chats)
  console.log('Browser PASS: chat Markdown stays inert, Cancel and Retry, history search, rename and delete.')
}

async function checkTickerSelection() {
  const load = async ticker => {
    await evaluate(value => {
      const input = document.querySelector('#chart-ticker')
      input.focus()
      input.value = value
      input.dispatchEvent(new Event('input', { bubbles: true }))
    }, ticker)
    await send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, text: '\r' })
    await send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 })
  }
  await wait('session beside search and arrow beside symbol', () => {
    const center = element => {
      const box = element.getBoundingClientRect()
      return box.top + box.height / 2
    }
    const input = document.querySelector('.panel-heading #chart-ticker')
    const session = document.querySelector('.stock-search [aria-label="Trading session"]')
    const symbol = document.querySelector('.symbol-row strong')
    const arrow = document.querySelector('.symbol-row [aria-label="Pop out inspector"]')
    return input && session && symbol && arrow?.textContent === '↗' &&
      !document.querySelector('.stock-search button') &&
      Math.abs(center(input) - center(session)) < 2 && Math.abs(center(symbol) - center(arrow)) < 2
  })
  await field('#chart-ticker', 'google')
  await text('#stock-results', 'GOOGL')
  assert.deepEqual(await evaluate(() => [...document.querySelectorAll('#stock-results strong')].slice(0, 2).map(el => el.textContent)), ['GOOG', 'GOOGL'])
  await wait('suggestions visible above chart controls', () => {
    const option = document.querySelector('#stock-results [role=option]')
    option.scrollIntoView({ block: 'nearest' })
    const rect = option.getBoundingClientRect()
    return option.contains(document.elementFromPoint(rect.left + 12, rect.top + 12))
  })
  assert.equal(await evaluate(() => document.querySelector('#chart-ticker').value), 'google')
  assert.equal(await evaluate(() => Boolean(document.querySelector('.chart-panel .panel-heading #chart-ticker'))), true)
  await field('#chart-ticker', 'Microsoft')
  await text('#stock-results', 'Microsoft Corporation')
  await evaluate(() => document.querySelector('#stock-results [role=option]').click())
  await text('.stock-summary', 'Microsoft Corporation')
  await text('.stock-summary', '+$50.00 (+25.00%)')
  await text('.market-session', 'MSFT ·')
  await text('[data-testid="selected-close"]', '250.00')
  assert.equal(await evaluate(() => new URL(location.href).searchParams.get('symbol')), 'MSFT')
  assert.equal(await evaluate(() => Boolean(document.querySelector('.automation-controls'))), false)
  await send('Page.reload')
  await text('[data-testid="selected-close"]', '250.00')
  await text('#manual-order h2', 'MSFT')
  await field('#manual-order input[maxlength="16"]', 'AAPL')
  await evaluate(() => document.querySelector('#manual-order input[maxlength="16"]').focus())
  await send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, text: '\r' })
  await send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 })
  await text('#manual-order h2', 'AAPL')
  await text('.market-session', 'MSFT')
  await text('.order-quote', 'AAPL')
  await text('.order-quote', '+$25.00 (+20.00%)')
  const orderControls = await evaluate(() => {
    const labels = [...document.querySelectorAll('#manual-order button')].map(b => b.innerText.trim())
    const shares = document.querySelector('#manual-order button.mode-tab')
    const options = document.querySelector('#manual-order button.options-chain-btn')
    const buy = document.querySelector('#manual-order button.action-buy')
    const sell = document.querySelector('#manual-order button.action-sell')
    const close = document.querySelector('#manual-order button.action-close')
    return {
      hasHoldOrWait: labels.includes('Hold') || labels.includes('Wait'),
      sharesIsPrimary: shares?.classList.contains('primary-action') ?? true,
      // The one that is not open must not look selected.
      optionsLookIdle: options?.innerText.trim() === 'Options chain' && getComputedStyle(options).backgroundColor === 'rgba(0, 0, 0, 0)' &&
        getComputedStyle(options).boxShadow === 'none' && getComputedStyle(shares).boxShadow !== 'none',
      hasBuySellClose: Boolean(buy && sell && close),
    }
  })
  assert.deepEqual(orderControls, {
    hasHoldOrWait: false, sharesIsPrimary: false, optionsLookIdle: true, hasBuySellClose: true,
  })
  await text('.range-stats', 'Volume')
  await evaluate(() => document.querySelector('.candle-details summary').click())
  await wait('collapsed candle details', () => !document.querySelector('.candle-details').open)
  await evaluate(() => document.querySelector('.candle-details summary').click())
  await wait('moon icon', () => !!document.querySelector('.theme-toggle svg > path'))
  await button('Dark mode')
  await wait('dark theme', () => document.documentElement.dataset.theme === 'dark')
  await wait('sun icon', () => !!document.querySelector('.theme-toggle svg circle'))
  const darkColors = await evaluate(() => ({
    bg: getComputedStyle(document.documentElement).backgroundColor,
    quoteChange: getComputedStyle(document.querySelector('.order-quote .positive-change')).color,
    sharesBg: getComputedStyle(document.querySelector('#manual-order button.mode-tab')).backgroundColor,
    buyBg: getComputedStyle(document.querySelector('#manual-order button.action-buy')).backgroundColor,
    closeBorder: getComputedStyle(document.querySelector('#manual-order button.action-close')).borderTopColor,
    telemetryBg: getComputedStyle(document.querySelector('.engine-status-toggle')).backgroundColor,
  }))
  await button('Sell')
  darkColors.sellBg = await evaluate(() => getComputedStyle(document.querySelector('#manual-order button.action-sell')).backgroundColor)
  await button('Buy')
  assert.deepEqual(darkColors, {
    bg: 'rgb(0, 0, 0)',
    quoteChange: 'rgb(74, 222, 128)',
    sharesBg: 'rgb(23, 23, 23)',
    buyBg: 'rgb(21, 128, 61)',
    sellBg: 'rgb(185, 28, 28)',
    closeBorder: 'rgb(239, 68, 68)',
    telemetryBg: 'rgb(23, 23, 23)',
  })
  await button('Light mode')
  await wait('light theme', () => document.documentElement.dataset.theme === 'light')
  await button('Show in chart')
  await text('.market-session', 'AAPL')
  await field('#manual-order input[maxlength="16"]', 'MSFT')
  await button('Show in chart')
  await text('[data-testid="selected-close"]', '250.00')
  await load('AAPL MSFT')
  await text('#ticker-error', 'Enter one stock ticker')
  await text('[data-testid="selected-close"]', '250.00')
  await load('NODATA')
  await text('.notice', 'No candles available for NODATA')
  assert.equal(await evaluate(() => Boolean(document.querySelector('.chart-panel canvas'))), false)
  await load('SPY')
  await text('.market-session', 'SPY ·')
  await wait('SPY chart restored', () => !!document.querySelector('.chart-panel canvas'))
  await field('.stock-search select', 'PRE')
  await wait('PRE session selected', () => document.querySelector('.stock-search select')?.value === 'PRE')
  await link('Paper order')
  await wait('anchor jump preserves PRE session', () =>
    location.hash === '#manual-order' && document.querySelector('.stock-search select')?.value === 'PRE')
  await evaluate(() => history.back())
  await wait('back from anchor preserves PRE session', () =>
    location.hash === '' && document.querySelector('.stock-search select')?.value === 'PRE')
  await field('.stock-search select', 'ALL')
  await wait('ALL session restored', () => document.querySelector('.stock-search select')?.value === 'ALL')
  const response = await fetch(base + '/api/history?symbol=msft')
  const history = await response.json()
  assert.equal(history.symbol, 'MSFT')
  assert.deepEqual(history.candles.map(row => row.candle.close), [250])
  assert.equal((await fetch(base + '/api/history?symbol=AAPL%20MSFT')).status, 422)
  console.log('Browser PASS: switch tickers, persist on reload, validate input, clear empty charts and restore the default SPY chart.')
}

async function checkStrategyGateSettings() {
  await send('Page.navigate', { url: base + '/?source=automation' })
  await text('h1', 'Paper Trade automation', true)
  const openAdvanced = async () => {
    await wait('open Advanced settings with strategy gate controls', () => {
      const details = document.querySelector('[data-testid="automation-advanced"]')
      if (!details) return false
      if (!details.open) details.querySelector('summary')?.click()
      const pf = details.querySelector('input[data-gate-key="min_profit_factor"]')
      const tax = details.querySelector('input[data-gate-key="tax_rate"]')
      return Boolean(pf && !pf.disabled && tax && !tax.disabled)
    })
  }
  await openAdvanced()
  assert.equal(await evaluate(() => document.querySelector('input[data-gate-key="min_profit_factor"]').value), '1.3')
  assert.equal(await evaluate(() => document.querySelector('input[data-gate-key="tax_rate"]').value), '0.35')

  await field('input[data-gate-key="min_profit_factor"]', '1.6')
  await field('input[data-gate-key="tax_rate"]', '0.25')
  await wait('Save pass bar button enabled', () => {
    const btn = document.querySelector('[data-testid="strategy-gate-save"]')
    if (!btn || btn.disabled) return false
    btn.click()
    return true
  })
  await text('[data-testid="strategy-gate-settings"] .gate-status', 'Pass bar and tax rate saved.')
  const customDb = await fixture('strategy-gate-db')
  assert.equal(customDb.present, true)
  assert.equal(customDb.pass_bar.min_profit_factor, 1.6)
  assert.equal(customDb.tax_rate, 0.25)

  const beforeReload = await evaluate(() => performance.timeOrigin)
  await send('Page.reload')
  await wait('reloaded automation page', origin =>
    performance.timeOrigin !== origin && document.querySelector('h1')?.innerText.trim() === 'Paper Trade automation',
    beforeReload)
  await openAdvanced()
  assert.equal(await evaluate(() => document.querySelector('input[data-gate-key="min_profit_factor"]').value), '1.6')
  assert.equal(await evaluate(() => document.querySelector('input[data-gate-key="tax_rate"]').value), '0.25')

  await field('input[data-gate-key="min_profit_factor"]', '0.5')
  await text('[data-testid="strategy-gate-settings"] [role="alert"]', 'Must be at least 1.')
  assert.equal(await evaluate(() => document.querySelector('[data-testid="strategy-gate-save"]').disabled), true)
  const stillCustomDb = await fixture('strategy-gate-db')
  assert.equal(stillCustomDb.pass_bar.min_profit_factor, 1.6)
  const invalidPut = await fetch(base + '/api/strategy-gate', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ pass_bar: { min_profit_factor: 0.5 } }),
  })
  assert.equal(invalidPut.status, 422)

  await wait('Reset to defaults button enabled', () => {
    const btn = document.querySelector('[data-testid="strategy-gate-reset"]')
    if (!btn || btn.disabled) return false
    btn.click()
    return true
  })
  await text('[data-testid="strategy-gate-settings"] .gate-status', 'Pass bar reset to defaults.')
  await wait('gate inputs reset to defaults', () =>
    document.querySelector('input[data-gate-key="min_profit_factor"]')?.value === '1.3' &&
    document.querySelector('input[data-gate-key="tax_rate"]')?.value === '0.35')
  const resetDb = await fixture('strategy-gate-db')
  assert.equal(resetDb.pass_bar.min_profit_factor, 1.3)
  assert.equal(resetDb.tax_rate, 0.35)
  console.log('Browser PASS: strategy gate settings save, persist across reload, reject invalid values, and reset to defaults.')
}

async function checkHorizonPicker() {
  // Expand the collapsed Legacy single-horizon override and pin to verify scalp/intraday/swing synchronization.
  await evaluate(() => document.querySelector('[data-testid="automation-mode-switcher"] button[data-mode="legacy"]')?.click())
  await openDisclosure('[data-testid="advanced-horizon-override"]')
  await evaluate(() => {
    document.querySelector('[data-testid="horizon-mode-pinned"]')?.click()
  })
  for (const [horizon, expectedInterval] of [['scalp', '1m'], ['intraday', '15m'], ['swing', '1d'], ['intraday', '15m']]) {
    await wait('select horizon ' + horizon, id => {
      const btn = document.querySelector(`[data-testid="horizon-picker"] button[data-horizon="${id}"]`)
      if (!btn || btn.disabled) return false
      btn.click()
      return true
    }, horizon)
    await wait(`horizon ${horizon} sets interval ${expectedInterval}`, (id, interval) =>
      document.querySelector(`[data-testid="horizon-picker"] button[data-horizon="${id}"]`)?.getAttribute('aria-pressed') === 'true' &&
      document.querySelector('[data-testid="automation-interval"]')?.value === interval,
      horizon, expectedInterval)
  }
  console.log('Browser PASS: advanced horizon override pins scalp (1m), intraday (15m), and swing (1d) with synchronized interval selector.')
}

async function checkRecommendationsAndGate() {
  const seeded = await fixture('seed-scorecards', 'POST')
  assert.equal(seeded.passing_strategy, 'ema_cross')
  assert.equal(seeded.failing_strategy, 'rsi')

  await labeledField('Paper portfolio', 'live')
  await evaluate(() => document.querySelector('[data-testid="automation-mode-switcher"] button[data-mode="legacy"]')?.click())
  await evaluate(() => document.querySelector('[data-testid="universe-preset-spy_qqq"]').click())
  await text('[data-testid="universe-count"]', '2 / 45')
  await evaluate(() => document.querySelector('[data-testid="exclude-toggle-QQQ"]').click())
  await text('[data-testid="universe-count"]', '1 / 45')

  await openDisclosure('[data-testid="advanced-horizon-override"]')

  // Empty horizon (swing) shows the calm none-pass message.
  await evaluate(() => document.querySelector('[data-testid="horizon-picker"] button[data-horizon="swing"]').click())
  await text('[data-testid="recommendations-none-pass"]', 'No strategy passes the bar for this horizon')
  assert.equal(await evaluate(() => document.querySelectorAll('[data-testid="recommendation-item"]').length), 0)
  assert.equal(await evaluate(() => Boolean(document.querySelector('[data-testid="recommendations-failing"]'))), false)

  // Seeded intraday horizon shows passing PASSED card and collapsed Failing candidates section.
  // Drop any remembered choice before the panel mounts, so the check below sees the real default.
  await evaluate(() => localStorage.removeItem('bullward-disclosure:recommendations-failing'))
  await evaluate(() => document.querySelector('[data-testid="horizon-picker"] button[data-horizon="intraday"]').click())
  await openDisclosure('[data-testid="recommendations-scorecards-disclosure"]')
  const recState = await wait('passing scorecard and collapsed failing section', () => {
    const passItem = document.querySelector('[data-testid="recommendation-item"]')
    const badge = passItem?.querySelector('[data-testid="strategy-scorecard"].passed .scorecard-badge.passed')
    const failingDetails = document.querySelector('[data-testid="recommendations-failing"]')
    const summary = failingDetails?.querySelector('summary')
    if (!passItem || !badge || !failingDetails || !summary) return false
    return {
      text: passItem.innerText,
      badgeText: badge.innerText.trim(),
      badgeBg: getComputedStyle(badge).backgroundColor,
      accentSoft: (() => {
        const probe = badge.parentElement.appendChild(document.createElement('i'))
        probe.style.backgroundColor = 'var(--term-accent-soft)'
        const color = getComputedStyle(probe).backgroundColor
        probe.remove()
        return color
      })(),
      failingOpen: failingDetails.open,
      failingSummary: summary.innerText,
    }
  })
  assert.match(recState.badgeText, /PASSED/)
  assert.notEqual(recState.accentSoft, 'rgba(0, 0, 0, 0)')
  assert.equal(recState.badgeBg, recState.accentSoft)
  assert.ok(recState.text.includes('ema_cross') && recState.text.includes('SPY'), recState.text)
  assert.equal(recState.failingOpen, false)
  assert.ok(recState.failingSummary.includes('Failing candidates (not recommended)'), recState.failingSummary)
  console.log('Browser PASS: seeded recommendations show PASSED scorecard, collapsed Failing candidates section, and calm none-pass message on empty horizon.')
  await text('[data-testid="recommendation-badge-0"]', 'Active')

  // Prompt 78 E: SPY passes (ema_cross active), MSFT is untested. Python preview first, then the explicit paid AI preview.
  await field('[data-testid="universe-search-input"]', 'MSFT')
  await evaluate(() => document.querySelector('[data-testid="universe-add-btn"]').click())
  await text('[data-testid="universe-count"]', '2 / 45')
  const sel = () => {
    const rows = Object.fromEntries([...document.querySelectorAll('[data-testid="selection-row"]')].map(row => [row.dataset.symbol, {
      text: row.innerText,
      source: row.querySelector('[data-testid="selection-source"]')?.innerText.trim(),
      active: row.querySelector('[data-testid="selection-active"]')?.innerText.trim() ?? '',
      proposal: Boolean(row.querySelector('[data-testid="selection-proposal"]')),
      confirm: Boolean(row.querySelector('[data-testid^="selection-confirm-"]')),
    }]))
    return { rows, mode: document.querySelector('[data-testid="selection-mode"]')?.innerText.trim() }
  }
  const selSrc = sel.toString()
  const before = await fixture('state')
  const pythonPreview = await wait('Python preview: SPY active, MSFT watch-only', src => {
    const state = new Function('return (' + src + ')')()()
    return state.rows.SPY?.source === 'Deterministic fallback' && state.rows.SPY.active.includes('EMA') &&
      state.rows.MSFT?.source === 'Awaiting confirmation' && state.rows.MSFT.proposal && state.mode === 'PREVIEW' && state
  }, selSrc)
  assert.equal(pythonPreview.rows.MSFT.confirm, false, 'Confirm… is only offered on a live run')
  assert.equal((await fixture('state')).selection_calls.length, before.selection_calls.length, 'Preview must not call a model')
  // The rationale and candidate checks sit behind the row's own toggle.
  await wait('SPY selection detail open', () => {
    const toggle = document.querySelector('[data-testid="selection-row"][data-symbol="SPY"] .sel-expand')
    if (!toggle) return false
    if (toggle.getAttribute('aria-expanded') !== 'true') toggle.click()
    return true
  })
  await wait('Check with AI enabled', () => {
    const btn = document.querySelector('[data-testid="selection-preview-ai"]')
    if (!btn || btn.disabled) return false
    btn.click()
    return true
  })
  await wait('AI preview picks SPY strategy and keeps MSFT awaiting confirmation', src => {
    const state = new Function('return (' + src + ')')()()
    return state.rows.SPY?.source === 'AI pick' && state.rows.SPY.text.includes('fixture') &&
      state.rows.SPY.text.includes('Fixture pick') && state.rows.MSFT?.source === 'Awaiting confirmation'
  }, selSrc)
  const aiCalls = (await fixture('state')).selection_calls.slice(before.selection_calls.length)
  assert.deepEqual(aiCalls.filter(call => call.symbol === 'SPY').map(call => call.task), ['strategy_check', 'strategy_pick'])
  assert.ok(aiCalls.every(call => ['SPY', 'MSFT'].includes(call.symbol)), JSON.stringify(aiCalls))
  await text('[aria-label="Candidate checks for SPY"]', 'Fixture fit.')

  // Failing/untested gate: MSFT proposal needs the confirm checkbox (keyboard Space); Start is never blocked.
  const bannerState = await wait('red banner names MSFT and the confirm box is outside the alert', () => {
    const banner = document.querySelector('[data-testid="failing-strategy-banner"]')
    const warning = document.querySelector('#start-gate-warning')
    const checks = [...document.querySelectorAll('[data-testid="failing-strategy-banner"] .gate-failing-checks li')]
    const box = document.querySelector('[data-testid="gate-acknowledge-checkbox"]')
    const startBtn = document.querySelector('[data-testid="automation-start"]')
    if (!banner || !warning || !checks.length || !box || !startBtn || warning.contains(box)) return false
    const style = getComputedStyle(banner)
    return {
      borderLeftColor: style.borderLeftColor,
      backgroundColor: style.backgroundColor,
      checksText: checks.map(el => el.innerText).join(' | '),
      startDisabled: startBtn.disabled,
      describedBy: startBtn.getAttribute('aria-describedby'),
      role: warning.getAttribute('role'),
      checked: box.checked,
    }
  })
  assert.equal(bannerState.borderLeftColor, 'rgb(220, 38, 38)')
  assert.equal(bannerState.backgroundColor, 'rgb(254, 242, 242)')
  assert.equal(bannerState.startDisabled, false)
  assert.equal(bannerState.describedBy, 'start-gate-warning')
  assert.equal(bannerState.role, 'alert')
  assert.equal(bannerState.checked, false)
  assert.ok(bannerState.checksText.includes('MSFT') && !bannerState.checksText.includes('SPY'), bannerState.checksText)
  await evaluate(() => document.querySelector('[data-testid="gate-acknowledge-checkbox"]').focus())
  assert.equal(await evaluate(() => document.activeElement?.getAttribute('data-testid')), 'gate-acknowledge-checkbox')
  await send('Input.dispatchKeyEvent', { type: 'keyDown', key: ' ', code: 'Space', windowsVirtualKeyCode: 32, text: ' ' })
  await send('Input.dispatchKeyEvent', { type: 'keyUp', key: ' ', code: 'Space', windowsVirtualKeyCode: 32 })
  await wait('confirm checkbox checked via keyboard', () =>
    document.querySelector('[data-testid="gate-acknowledge-checkbox"]')?.checked === true)
  await button('Start automation')
  await standingEnabledBadge()
  const confirmedStart = (await fixture('state')).automation_starts.at(-1)
  assert.deepEqual(confirmedStart.symbols, ['SPY', 'MSFT'])
  assert.equal(confirmedStart.selection, 'auto')
  assert.equal(confirmedStart.ai_review, true)
  assert.equal(confirmedStart.horizon, 'intraday')
  assert.equal(confirmedStart.interval, '15m')
  assert.deepEqual(Object.keys(confirmedStart.confirmed), ['MSFT'])
  await wait('live run reuses the AI preview for SPY and records the MSFT confirmation', src => {
    const state = new Function('return (' + src + ')')()()
    return state.mode === 'LIVE RUN' && state.rows.SPY?.source === 'AI pick' && state.rows.MSFT?.source === 'Owner confirmed' &&
      Boolean(document.querySelector('[data-testid="selection-recheck"]'))
  }, selSrc)
  await button('Pause automation')
  await text('main [role=status]', 'Paused')
  await send('Page.reload')
  const card = '[data-testid="automation-resume-card"]'
  await text(card, 'Automation paused')
  await text(card, 'elapsed')
  await text(card, 'SPY')
  await text(card, 'MSFT')
  await text('[data-testid="automation-feasibility"]', 'Feasible')
  await openDisclosure('[data-testid="automation-decisions-disclosure"]')
  await text('[aria-label="Automation run history"]', 'Paused by you')
  const theme = await evaluate(() => document.documentElement.dataset.theme)
  for (const [width, height, landscape] of [[1440, 900, true], [390, 844, false]]) {
    await send('Emulation.setDeviceMetricsOverride', {
      width, height, deviceScaleFactor: 1, mobile: false,
      screenOrientation: { type: landscape ? 'landscapePrimary' : 'portraitPrimary', angle: landscape ? 90 : 0 },
    })
    for (const mode of ['light', 'dark']) {
      if (await evaluate(() => document.documentElement.dataset.theme) !== mode) {
        await evaluate(() => document.querySelector('.theme-toggle').click())
        await wait(mode + ' mode', expected => document.documentElement.dataset.theme === expected, mode)
      }
      const layout = await evaluate(selector => {
        const element = document.querySelector(selector)
        const bounds = element.getBoundingClientRect()
        const controls = [...element.querySelectorAll('button')].map(btn => btn.getBoundingClientRect().right)
        return { width: bounds.width, within: bounds.right <= innerWidth, controlsFit: controls.every(right => right <= bounds.right) }
      }, card)
      assert.ok(layout.width > 0 && layout.within && layout.controlsFit, JSON.stringify({ mode, width, layout }))
    }
  }
  await send('Emulation.clearDeviceMetricsOverride')
  if (theme !== 'dark') await evaluate(() => document.querySelector('.theme-toggle').click())
  await wait('owner can confirm resume', () => {
    const resume = document.querySelector('[data-testid="automation-resume"]')
    if (!resume || resume.disabled) return false
    resume.click()
    return true
  })
  await standingEnabledBadge()
  await openDisclosure('[data-testid="automation-decisions-disclosure"]')
  await text('[aria-label="Automation run history"]', 'Resumed by you')
  assert.equal((await fixture('state')).automation_starts.length, before.automation_starts.length + 1)
  console.log('Browser PASS: pause, reload, review feasibility at desktop and portrait widths in both themes, and resume the same run.')
  await button('Stop automation')
  await text('main [role=status]', 'Stopped')

  // Without the confirmation MSFT starts watch-only; Confirm… on the live run activates its proposal.
  await wait('confirm box unchecked for the next start', () => {
    const box = document.querySelector('[data-testid="gate-acknowledge-checkbox"]')
    if (!box || box.disabled) return false
    if (box.checked) box.click()
    return !box.checked
  })
  await button('Start automation')
  await standingEnabledBadge()
  assert.deepEqual((await fixture('state')).automation_starts.at(-1).confirmed, {})
  await wait('MSFT watch-only with Confirm… on the live run', src => {
    const state = new Function('return (' + src + ')')()()
    return state.mode === 'LIVE RUN' && state.rows.MSFT?.source === 'Awaiting confirmation' && state.rows.MSFT.confirm &&
      state.rows.MSFT.text.includes('Watch-only')
  }, selSrc)
  // Prompt 97: the summary counts the awaiting ticker, the portfolio switcher groups the automated portfolio first
  // and names its state, and "Confirm all" confirms every awaiting proposal through the same per-ticker check.
  const summaryBefore = await wait('selection summary with one awaiting ticker', () => {
    const box = document.querySelector('[data-testid="selection-summary"]')
    return box && /Tickers\s*2: 1 trading, 1 awaiting confirmation/.test(box.textContent) &&
      document.querySelector('[data-testid="selection-confirm-all"]') && box.textContent
  })
  assert.ok(/Strategies\s*EMA/.test(summaryBefore), summaryBefore)
  const switcher = await wait('switcher groups the automated portfolio and names its state', () => {
    const select = [...document.querySelectorAll('[data-testid="portfolio-switcher"]')]
      .find(item => item.querySelector('optgroup[label="Automation on"]'))
    const badge = select?.closest('.pf-switch')?.querySelector('[data-testid="automation-badge"].strong')
    return select && badge && { auto: [...select.querySelectorAll('optgroup[label="Automation on"] option')].map(o => o.textContent),
      badge: badge.textContent.trim() }
  })
  assert.ok(switcher.auto.length >= 1 && switcher.auto.every(text => /^(▶ AUTO RUNNING|◷ AUTO · WAITING FOR OPEN|❚❚ AUTO PAUSED) · /.test(text)), JSON.stringify(switcher))
  assert.match(switcher.badge, /^AUTO · (Running|Waits for open|Paused)$/)
  await evaluate(() => {
    window.confirm = () => true
    document.querySelector('[data-testid="selection-confirm-all"]').click()
  })
  await wait('MSFT owner-confirmed after Confirm all', src => new Function('return (' + src + ')')()().rows.MSFT?.source === 'Owner confirmed', selSrc)
  await wait('summary shows both tickers trading and no confirm-all', () => {
    const box = document.querySelector('[data-testid="selection-summary"]')
    return box && /Tickers\s*2: 2 trading/.test(box.textContent) && !document.querySelector('[data-testid="selection-confirm-all"]')
  })
  await wait('Confirm all result reported', () => [...document.querySelectorAll('main [role=status]')]
    .some(item => item.innerText.includes('Confirmed 1 of 1 proposed strategy.')))
  // The Dashboard lists the active run with its state and a link to its Performance page.
  await link('Dashboard')
  const dashRun = await wait('Dashboard paper automation panel lists the active run', () => {
    const panel = document.querySelector('[data-testid="dashboard-automation"]')
    const row = panel?.querySelector('[data-testid="dashboard-automation-run"]')
    const badge = row?.querySelector('[data-testid="automation-badge"].strong')
    return row && badge && { text: row.innerText, badge: badge.textContent.trim(),
      href: row.querySelector('a')?.getAttribute('href') ?? '', heading: panel.querySelector('h2').innerText }
  })
  assert.match(dashRun.badge, /^AUTO · (Running|Waits for open)$/)
  assert.match(dashRun.href, /source=performance&run=/)
  assert.match(dashRun.heading, /Paper automation\s+1 active/)
  await link('Paper Trade automation')
  await button('Stop automation')
  await text('main [role=status]', 'Stopped')
  console.log('Browser PASS: auto selection previews per ticker without model calls, Check with AI picks SPY, untested MSFT needs keyboard confirm or live Confirm all, the selection summary and grouped portfolio switcher show the run, and Start sends selection=auto.')
}

async function checkBacktestComparison() {
  await link('Backtest')
  await text('h1', 'Strategy backtest', true)
  await wait('comparison table populated with passing and failing scorecards', () => {
    const rows = [...document.querySelectorAll('[aria-label="Strategy scorecard comparison"] tbody tr')]
    if (rows.length < 2) return false
    const joined = rows.map(row => row.innerText).join('\n')
    return joined.includes('ema_cross') && joined.includes('PASS') &&
      joined.includes('rsi') && joined.includes('FAIL')
  })
  await evaluate(() => {
    const buttons = [...document.querySelectorAll('[aria-label="Strategy scorecard comparison"] tbody button')]
    for (const btn of buttons.slice(0, 2)) btn.click()
  })
  const layout = await wait('two scorecards rendered side by side', () => {
    const grid = document.querySelector('[aria-label="Selected scorecards side by side"]')
    const cards = [...(grid?.querySelectorAll('[data-testid="strategy-scorecard"]') ?? [])]
    if (cards.length < 2) return false
    const rects = cards.map(el => el.getBoundingClientRect())
    return {
      count: cards.length,
      display: getComputedStyle(grid).display,
      hasPassed: Boolean(grid.querySelector('[data-testid="strategy-scorecard"].passed')),
      hasFailed: Boolean(grid.querySelector('[data-testid="strategy-scorecard"].failed')),
      sideBySide: rects[0].width > 0 && rects[1].width > 0 &&
        (rects[0].right <= rects[1].left + 2 || rects[1].right <= rects[0].left + 2),
    }
  })
  assert.equal(layout.count, 2)
  assert.equal(layout.display, 'grid')
  assert.equal(layout.hasPassed, true)
  assert.equal(layout.hasFailed, true)
  assert.equal(layout.sideBySide, true, JSON.stringify(layout))
  console.log('Browser PASS: Backtest comparison view renders passing and failing scorecards side by side.')
}

// The portfolio that arrives after the page cancels an analysis that is already running.
async function openAnalyzer() {
  await link('Analyzer')
  await text('h1', 'Trade Analyzer', true)
  await wait('the sizing portfolio of the Analyzer', () => !!document.querySelector('.portfolio-picker'))
}

async function checkAnalyzerFlow() {
  const cfg = await fixture('analyzer-config')
  await fixture('analyzer-mode/normal', 'POST')
  await openAnalyzer()

  // 1) Stock analysis with reasons + free text -> DO verdict -> Make a paper plan pre-fills Automation without starting.
  await field('[data-testid="analyzer-target-row-0"] input[type="text"]', 'AAPL')
  await evaluate(() => document.querySelector('[data-testid="horizon-picker"] button[data-horizon="swing"]').click())
  await wait('swing horizon selected on Analyzer', () =>
    document.querySelector('[data-testid="horizon-picker"] button[data-horizon="swing"]')?.getAttribute('aria-pressed') === 'true')
  for (const label of ['Breakout', 'Momentum']) {
    await wait('toggle reason ' + label, name => {
      const btn = [...document.querySelectorAll('button.reason-chip')]
        .find(item => item.innerText.includes(name))
      if (!btn || btn.disabled) return false
      btn.click()
      return true
    }, label)
    await wait('reason active ' + label, name => {
      const btn = [...document.querySelectorAll('button.reason-chip')]
        .find(item => item.innerText.includes(name))
      return btn?.getAttribute('aria-pressed') === 'true'
    }, label)
  }
  await field('#analyzer-reasoning', 'Breakout above prior day high with momentum confirmation and defined ATR stop.')
  await wait('click Analyze', () => {
    const btn = document.querySelector('[data-testid="analyzer-submit"]')
    if (!btn || btn.disabled) return false
    btn.click()
    return true
  })
  await wait('DO verdict card rendered with passing safety gates and mocked AI', () => {
    const card = document.querySelector('[data-testid="analyzer-result-card"]')
    const badge = card?.querySelector('[data-testid="analyzer-verdict-badge"]')
    const passed = card?.querySelector('[data-testid="analyzer-gate-passed"]')
    const aiStatus = card?.querySelector('[data-testid="analyzer-ai-status"]')
    const planBtn = card?.querySelector('[data-testid="make-paper-plan-btn"]')
    return Boolean(
      card && badge?.innerText.includes('DO') && passed &&
      aiStatus?.innerText.includes('AI review used') &&
      aiStatus?.innerText.includes('fixture-reasoning-model') &&
      planBtn && !planBtn.disabled,
    )
  })
  const startsBeforePlan = (await fixture('state')).automation_starts.length
  await evaluate(() => document.querySelector('[data-testid="make-paper-plan-btn"]').click())
  await openDisclosure('[data-testid="advanced-horizon-override"]')
  await wait('Make a paper plan navigates to Automation with AAPL and swing pre-filled and stopped', () =>
    document.querySelector('h1')?.innerText.trim() === 'Paper Trade automation' &&
    Boolean(document.querySelector('[data-testid="universe-ticker-AAPL"]')) &&
    document.querySelector('[data-testid="universe-count"]')?.innerText.includes('1 / 45') &&
    document.querySelector('[data-testid="horizon-picker"] button[data-horizon="swing"]')?.getAttribute('aria-pressed') === 'true' &&
    document.querySelector('[data-testid="automation-interval"]')?.value === '1d' &&
    document.querySelector('main [role=status]')?.innerText.includes('Stopped'))
  assert.equal((await fixture('state')).automation_starts.length, startsBeforePlan)

  // 2) Forced gate failure: red GATE FAILED list, verdict never "do", AI overruled badge, no Make a paper plan button.
  await openAnalyzer()
  await fixture('analyzer-mode/gate_fail', 'POST')
  await field('[data-testid="analyzer-target-row-0"] input[type="text"]', 'AAPL')
  await wait('toggle reason Earnings', () => {
    const btn = [...document.querySelectorAll('button.reason-chip')].find(item => item.innerText.includes('Earnings'))
    if (!btn || btn.disabled) return false
    btn.click()
    return true
  })
  await field('#analyzer-reasoning', 'Testing forced liquidity gate failure override.')
  await evaluate(() => document.querySelector('[data-testid="analyzer-submit"]').click())
  const gateFail = await wait('red GATE FAILED list with non-DO verdict and AI overruled badge', () => {
    const card = document.querySelector('[data-testid="analyzer-result-card"]')
    const gateBox = card?.querySelector('[data-testid="analyzer-gate-failed"]')
    const badge = card?.querySelector('[data-testid="analyzer-verdict-badge"]')
    const overruled = card?.querySelector('[data-testid="ai-overruled"]')
    if (!card || !gateBox || !badge || !overruled) return false
    const style = getComputedStyle(gateBox)
    return {
      gateText: gateBox.innerText,
      borderLeftColor: style.borderLeftColor,
      backgroundColor: style.backgroundColor,
      badgeText: badge.innerText.trim(),
      hasPlanBtn: Boolean(card.querySelector('[data-testid="make-paper-plan-btn"]')),
    }
  })
  assert.ok(gateFail.gateText.includes('GATE FAILED') && gateFail.gateText.includes('Spread too wide'), gateFail.gateText)
  assert.equal(gateFail.borderLeftColor, 'rgb(185, 28, 28)')
  assert.equal(gateFail.backgroundColor, 'rgb(254, 242, 242)')
  assert.ok(!/\bDO\b/.test(gateFail.badgeText), gateFail.badgeText)
  assert.ok(gateFail.badgeText.includes('AVOID'), gateFail.badgeText)
  assert.equal(gateFail.hasPlanBtn, false)

  // 3) Option contract analysis showing the contract snapshot table and Greeks.
  await fixture('analyzer-mode/normal', 'POST')
  await wait('switch target 0 to Option', () => {
    const btn = [...document.querySelectorAll('[data-testid="analyzer-target-row-0"] .target-kind-toggle button')]
      .find(item => item.innerText.trim() === 'Option')
    if (!btn) return false
    btn.click()
    return true
  })
  await wait('option target fields rendered', () =>
    Boolean(document.querySelector('[data-testid="analyzer-target-row-0"] .option-fields input[type="date"]')))
  await field('[data-testid="analyzer-target-row-0"] .option-fields input[type="text"]', cfg.option_underlying)
  await field('[data-testid="analyzer-target-row-0"] .option-fields input[type="date"]', cfg.option_expiry)
  await field('[data-testid="analyzer-target-row-0"] .option-fields input[type="number"]', String(cfg.option_strike))
  await field('[data-testid="analyzer-target-row-0"] .option-fields select', cfg.option_right)
  await evaluate(() => document.querySelector('[data-testid="horizon-picker"] button[data-horizon="intraday"]').click())
  await evaluate(() => document.querySelector('[data-testid="analyzer-submit"]').click())
  const optionSnap = await wait('option contract snapshot table rendered', () => {
    const card = document.querySelector('[data-testid="analyzer-result-card"]')
    const table = card?.querySelector('[data-testid="analyzer-option-table"]')
    const greeks = card?.querySelector('.analyzer-greeks-grid')
    const kindChip = card?.querySelector('.analyzer-kind-chip')
    if (!card || !table || !greeks || !kindChip) return false
    return {
      kind: kindChip.innerText.trim(),
      tableText: table.innerText,
      greeksText: greeks.innerText,
    }
  })
  assert.equal(optionSnap.kind, 'Option')
  assert.ok(optionSnap.tableText.includes('$51.00') && optionSnap.tableText.includes('$0.20 / $0.21'), optionSnap.tableText)
  assert.ok(optionSnap.tableText.includes('1,500') && optionSnap.tableText.includes('3,000'), optionSnap.tableText)
  assert.ok(optionSnap.tableText.includes('Schwab'), optionSnap.tableText)
  assert.ok(optionSnap.greeksText.includes('Delta') && optionSnap.greeksText.includes('0.520'), optionSnap.greeksText)

  // 4) Stock only mode: switching mode clears prior results without changing global portfolio, skips account reads,
  //    renders DO + reference levels with no portfolio sizing section.
  const globalBookBefore = await evaluate(() => localStorage.getItem('invest-workspace-book'))
  await evaluate(() => document.querySelector('[data-testid="analyzer-mode-toggle"] button[data-mode="stock_only"]').click())
  await wait('switching to Stock only clears prior results immediately', () =>
    document.querySelector('[data-testid="analyzer-mode-toggle"] button[data-mode="stock_only"]')?.getAttribute('aria-pressed') === 'true' &&
    document.querySelectorAll('[data-testid="analyzer-result-card"]').length === 0 &&
    Boolean(document.querySelector('[data-testid="analyzer-header-stock-only"]')))
  assert.equal(await evaluate(() => localStorage.getItem('invest-workspace-book')), globalBookBefore)

  // Switch target 0 back to Stock and run Stock only analysis.
  await wait('switch target 0 back to Stock', () => {
    const btn = [...document.querySelectorAll('[data-testid="analyzer-target-row-0"] .target-kind-toggle button')]
      .find(item => item.innerText.trim() === 'Stock / ETF')
    if (!btn) return false
    btn.click()
    return true
  })
  await field('[data-testid="analyzer-target-row-0"] input[type="text"]', 'AAPL')
  await fixture('analyzer-bars', 'POST')
  const acctBeforeStockOnly = (await fixture('analyzer-config')).account_calls
  await evaluate(() => document.querySelector('[data-testid="analyzer-submit"]').click())
  const stockOnlyCard = await wait('Stock only DO card without portfolio sizing', () => {
    const card = document.querySelector('[data-testid="analyzer-result-card"]')
    const badge = card?.querySelector('[data-testid="analyzer-verdict-badge"]')
    const modeBadge = card?.querySelector('[data-testid="analyzer-mode-badge"]')
    const refLevels = card?.querySelector('[data-testid="analyzer-reference-levels"]')
    if (!card || !badge || !modeBadge || !refLevels) return false
    return {
      verdict: badge.innerText.trim(),
      modeBadge: modeBadge.innerText.trim(),
      hasPortfolioSection: Boolean(card.querySelector('[data-testid="analyzer-portfolio-section"]')),
      hasPlanBtn: Boolean(card.querySelector('[data-testid="make-paper-plan-btn"]')),
    }
  })
  assert.ok(stockOnlyCard.verdict.includes('DO'), stockOnlyCard.verdict)
  assert.equal(stockOnlyCard.modeBadge, 'Stock only')
  assert.equal(stockOnlyCard.hasPortfolioSection, false)
  assert.equal(stockOnlyCard.hasPlanBtn, false)
  // Prompt 95 review: the embedded plan chart must draw the saved candles /api/history returns (it once received
  // them still wrapped as {candle, ...status} and drew nothing).
  const embedded = await wait('Analyzer plan chart draws its saved candles', async () => {
    const section = document.querySelector('[data-testid="analyzer-result-card"] [data-testid="symbol-chart"]')
    if (!section || section.querySelector('.symbol-note[role="status"]')) return false
    const drawn = Number(section.querySelector('[data-testid="bull-chart"]')?.dataset.candles ?? 0)
    const alert = section.querySelector('[role="alert"]')?.innerText ?? ''
    const empty = /No saved/.test(section.innerText)
    if (!drawn && !empty && !alert) return false
    const pressed = section.querySelector('.symbol-intervals button[aria-pressed="true"]')?.innerText.trim()
    const interval = pressed === 'D' ? '1d' : pressed
    const history = await fetch('/api/history?' + new URLSearchParams({ symbol: 'AAPL', interval, session: 'RTH' })).then(response => response.json())
    return { drawn, alert, empty, interval, saved: history.candles?.length ?? 0 }
  })
  assert.equal(embedded.alert, '', JSON.stringify(embedded))
  assert.ok(embedded.saved > 0, 'the fixture saved AAPL candles: ' + JSON.stringify(embedded))
  assert.equal(embedded.drawn, Math.min(embedded.saved, 3000), JSON.stringify(embedded))
  console.log(`Browser PASS: the Analyzer plan chart drew ${embedded.drawn} of ${embedded.saved} saved ${embedded.interval} candles.`)
  assert.equal((await fixture('analyzer-config')).account_calls, acctBeforeStockOnly)
  assert.equal(await evaluate(() => localStorage.getItem('invest-workspace-book')), globalBookBefore)

  // 5) Missing history -> explicit primary reason + Retry & refresh history -> recovers to DO!
  await fixture('analyzer-mode/missing_history', 'POST')
  await evaluate(() => document.querySelector('[data-testid="analyzer-submit"]').click())
  const missingCard = await wait('missing history WAIT card with Retry button', () => {
    const card = document.querySelector('[data-testid="analyzer-result-card"]')
    const badge = card?.querySelector('[data-testid="analyzer-verdict-badge"]')
    const retryBtn = card?.querySelector('[data-testid="analyzer-retry-btn"]')
    const primary = card?.querySelector('[data-testid="analyzer-primary-reason"]')
    if (!card || !badge || !retryBtn || !primary) return false
    return { verdict: badge.innerText.trim(), primaryText: primary.innerText }
  })
  assert.ok(missingCard.verdict.includes('WAIT'), missingCard.verdict)
  assert.ok(/rate limit|history/i.test(missingCard.primaryText), missingCard.primaryText)

  await evaluate(() => document.querySelector('[data-testid="analyzer-retry-btn"]').click())
  const recoveredCard = await wait('retry recovers history and updates card to DO', () => {
    const card = document.querySelector('[data-testid="analyzer-result-card"]')
    const badge = card?.querySelector('[data-testid="analyzer-verdict-badge"]')
    const dataBox = card?.querySelector('[data-testid="analyzer-data-availability"]')
    if (!card || !badge || !dataBox) return false
    if (!badge.innerText.includes('DO')) return false
    return { verdict: badge.innerText.trim(), dataText: dataBox.innerText }
  })
  assert.ok(recoveredCard.dataText.includes('Recovered from Schwab'), recoveredCard.dataText)
  await fixture('analyzer-mode/normal', 'POST')
  console.log('Browser PASS: Analyzer portfolio + Stock only modes, zero account reads, history recovery retry, red GATE FAILED override, and option contract table.')
}

async function checkAllPortfoliosPositions() {
  const defaultProfile = (await workspace()).default_profile_id
  // A second imported book guarantees positions in at least two portfolios of the passwordless default profile.
  const created = await fetch(base + '/api/profiles/' + defaultProfile + '/portfolios', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: AbortSignal.timeout(5000),
    body: JSON.stringify({ name: 'All-view book', symbol: '★', starting_cash: '100',
      holdings_csv: 'Symbol,Quantity,Price,Value $,Gain/Loss $\nNVDA,3,100,300,0' }),
  })
  assert.equal(created.status, 201)
  const state = await workspace()
  const holding = state.portfolios.filter(book => book.profile_id === defaultProfile &&
    book.position_details.some(item => item.shares))
  assert.ok(holding.length >= 2, 'expected positions in at least two default-profile portfolios')
  await evaluate(id => localStorage.setItem('invest-workspace-profile', id), defaultProfile)
  await send('Page.navigate', { url: base + '/?source=automation' })
  await labeledField('Positions portfolio', '__all__')
  const all = await wait('All portfolios positions with one portfolio badge per row', () => {
    const box = document.querySelector('[data-testid="all-positions"]')
    const rows = [...(box?.querySelectorAll('li') ?? [])]
    if (!rows.length || rows.some(row => !row.querySelector('.row-book'))) return false
    return { books: [...new Set(rows.map(row => row.querySelector('.row-book').innerText.trim()))],
             totals: box.querySelector('.all-totals')?.innerText ?? '', first: document.querySelector('[aria-label="Positions portfolio"]').options[0].textContent }
  })
  assert.ok(all.books.length >= 2, JSON.stringify(all))
  assert.match(all.first, /^All portfolios · \d+ · \$/)
  assert.match(all.totals, /MKT VALUE/i)
  const active = (await labeledField('Paper portfolio')).value
  const target = holding.find(book => book.id !== active) ?? holding[0]
  // Sorting by portfolio, then a per-row action acts on that row's own portfolio.
  await button('Portfolio')
  await wait('row action for ' + target.name, name => {
    const row = [...document.querySelectorAll('[data-testid="all-positions"] li')].find(item => item.querySelector('.row-book').innerText.includes(name))
    const view = row && [...row.querySelectorAll('button')].find(item => item.innerText.trim() === 'View')
    if (!view) return false
    view.click()
    return true
  }, target.name)
  await wait('setup switched to the row portfolio and positions back to one portfolio', id =>
    document.querySelector('[aria-label="Paper portfolio"]')?.value === id && !document.querySelector('[data-testid="all-positions"]') &&
    document.querySelector('[aria-label="Positions portfolio"]')?.value === id, target.id)
  console.log('Browser PASS: Positions "All portfolios" lists every book with a portfolio badge, totals and sorting; row View switches to that portfolio.')
}

async function submitAuth() {
  // The tab strip also has "Sign in" / "Create account" buttons; press the form's submit button.
  await wait('auth submit', () => {
    const submit = document.querySelector('.auth-form .auth-submit')
    if (!submit || submit.disabled) return false
    submit.click()
    return true
  })
}

async function checkAccountAutomations(profile) {
  const setup = await fixture('standing?profile=' + encodeURIComponent(profile), 'POST')
  const [first, second] = setup.books
  await fixture('automation-clock/open', 'POST')
  const pause = await evaluate(run => fetch('/api/paper/automation/' + run + '/pause', { method: 'POST' })
    .then(response => response.status), setup.runs[1])
  assert.equal(pause, 200)
  await evaluate((profileId, book) => localStorage.setItem('invest-workspace-portfolio-' + profileId, book), profile, first)
  await send('Page.navigate', { url: new URL('/', base).href })
  const state = await workspace()
  assert.equal(state.portfolio_profile_id, profile)
  assert.ok(state.portfolios.every(portfolio => portfolio.profile_id === profile))
  assert.deepEqual(state.automations_by_state, { running: 1, waiting_open: 0, paused: 1 })
  assert.equal(state.automations_total, 2)
  await wait('Dashboard automation marks', (running, paused) =>
    [...document.querySelectorAll('.books .book')].some(card => card.textContent.includes('Standing A') &&
      card.querySelector('.portfolio-auto-badge')?.dataset.state === running) &&
    [...document.querySelectorAll('.books .book')].some(card => card.textContent.includes('Standing B') &&
      card.querySelector('.portfolio-auto-badge')?.dataset.state === paused), 'running', 'paused')
  await text('.book .portfolio-auto-badge', 'AUTO')
  await link('Paper portfolios')
  await text('#portfolio-details', 'Standing A')
  await wait('running badge on the paper portfolio switcher', () =>
    document.querySelector('.portfolio-picker .portfolio-auto-badge')?.dataset.state === 'running')
  const paper = await labeledField('Paper portfolio')
  assert.ok(paper.options.some(option => option.value === second && /^❚❚ AUTO PAUSED /.test(option.label)))
  await link('Paper Trade automation')
  const list = '[data-testid="account-automations"]'
  await text(list, '2 auto')
  await text(list, 'Automation paused')
  const positionSelect = await labeledField('Positions portfolio')
  assert.ok(positionSelect.options.some(item => item.value === '__all__' && /2 auto/.test(item.label)))
  await labeledField('Positions portfolio', '__all__')
  await text('.all-totals', '2 auto')
  await wait('select the paused portfolio while the first remains enabled', (selector, id) => {
    const button = document.querySelector(selector + ' [data-book="' + id + '"] button')
    if (!button || button.disabled) return false
    button.click()
    return true
  }, list, second)
  await text('[data-testid="automation-resume-card"]', 'Standing B')
  assert.equal((await workspace()).automations_total, 2)
  await wait('select the running portfolio', (selector, id) => {
    const button = document.querySelector(selector + ' [data-book="' + id + '"] button')
    if (!button || button.disabled) return false
    button.click()
    return true
  }, list, first)
  await wait('running portfolio is selected', (selector, id) =>
    document.querySelector(selector + ' [data-book="' + id + '"] button')?.getAttribute('aria-current') === 'true', list, first)
  await fixture('automation-clock/weekend', 'POST')
  await text(list, 'Waiting for the open')
  await text(list, 'Mon 9:30 AM ET')
  const weekend = await workspace()
  assert.deepEqual(weekend.automations_by_state, { running: 0, waiting_open: 1, paused: 1 })
  const directory = process.env.INVEST_H_SCREENSHOTS
  if (directory) await mkdir(directory, { recursive: true })
  try {
    for (const theme of ['light', 'dark']) {
      if (await evaluate(() => document.documentElement.dataset.theme) !== theme) {
        await button(theme === 'dark' ? 'Dark mode' : 'Light mode')
      }
      for (const [width, height] of [[1440, 900], [390, 844]]) {
        await send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: false })
        await wait('account automation list fits the viewport', async selector => {
          const box = document.querySelector(selector)
          box.scrollIntoView({ block: 'center' })
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
          return box.getBoundingClientRect().right <= innerWidth + 1 && box.scrollWidth <= box.clientWidth + 1
        }, list)
        assert.deepEqual(await evaluate(selector => {
          const dots = document.querySelector(selector)
          return ['waiting_open', 'paused'].map(state =>
            getComputedStyle(dots.querySelector(`[data-state="${state}"] i`)).backgroundColor)
        }, list), ['rgba(0, 0, 0, 0)', theme === 'dark' ? 'rgb(237, 186, 100)' : 'rgb(137, 83, 9)'])
        if (directory) {
          const { data } = await send('Page.captureScreenshot', { format: 'png' })
          await writeFile(join(directory, `account-automations-${theme}-${width}.png`), Buffer.from(data, 'base64'))
        }
      }
    }
  } finally {
    await send('Emulation.clearDeviceMetricsOverride')
    if (await evaluate(() => document.documentElement.dataset.theme) !== 'light') await button('Light mode')
    await fixture('automation-clock/reset', 'POST')
  }
  const stopped = await evaluate(async (ids) => {
    return Promise.all(ids.map(id => fetch('/api/paper/automation/' + id + '/stop', { method: 'POST' })
      .then(response => response.status)))
  }, setup.runs)
  assert.deepEqual(stopped, [200, 200])
  await link('User accounts')
  console.log('Browser PASS: two authorized portfolios switch while enabled, Dashboard and switchers match SQLite, and the account list updates from running to waiting while the other stays paused in both themes and viewport sizes.')
}

/** Live Automation of the signed-in profile: check a setup, observe, find arming locked, and stop. Starts and ends on a LIVE page. */
async function checkLiveAutomation() {
  const state = () => evaluate(async () => (await fetch('/api/live/automation', { headers: { 'X-Bullward-Environment': 'live' } })).json())
  await link('Live Automation')
  await text('[data-testid="live-automation-no-account"]', 'needs a connected Schwab account')
  const { account } = await fixture('live-account?profile=' + await evaluate(() => localStorage.getItem('invest-workspace-profile')), 'POST')
  await send('Page.reload')
  await text('[data-testid="live-automation-idle"]', 'sends no orders')
  await labeledField('Ticker 1', 'spy')
  await button('Check setup')
  await text('[data-testid="live-automation-checked"]', 'Does not qualify')
  assert.deepEqual((await state()).runs, [], 'a check sets nothing up')
  await button('Start observing')
  await text('[data-testid="live-run-sentence"]', 'Observing. Sends no orders.')
  const [run] = (await state()).runs
  assert.deepEqual([run.account, run.state, run.armed, run.settings.tickers], [account, 'running', false, [{ symbol: 'SPY', interval: '15m' }]])
  await text('[data-testid="live-run-tickers"] [data-symbol="SPY"]', 'Does not qualify')
  await button('Arm…')
  await text('[data-testid="live-run-locks"] li[data-open="false"]', 'A code change that you approve.')
  await button('Arm with real money')
  await text('[data-testid="live-run-arm-why"]', 'Not armed. Nothing was sent.')
  await button('Stop…')
  await text('[data-testid="live-run-stop"]', 'nothing is sold')
  await button('Stop the run')
  await text('[data-testid="live-automation"]', 'The run is stopped. Stopping sold nothing.')
  await text('[data-testid="live-automation-idle"]', 'Not set up.')
  assert.deepEqual((await state()).runs, [])
  console.log('Browser PASS: Live Automation checks a setup, starts a run that observes, explains the closed locks instead of arming, and stops it.')
}

/** LIVE with the signed-in, password-protected profile: a manual account from creation to archive. Starts and ends on User accounts. */
async function checkLiveEnvironment() {
  const paperPage = async () => {
    await link('Paper portfolios')
    await wait('paper portfolio page', () => document.querySelector('#portfolio-details')?.getClientRects().length > 0)
    return {
      choices: (await labeledField('Paper portfolio')).options,
      books: (await workspace()).portfolios.map(({ id, name, cash, positions }) => ({ id, name, cash, positions })),
    }
  }
  const before = await paperPage()
  assert.ok(before.books.length)
  assert.equal(await evaluate(() => !!document.querySelector('[data-testid="live-bar"]')), false, 'PAPER must not show the LIVE bar')

  await button('LIVE')
  await text('[data-testid="live-bar"]', 'LIVE · real accounts')
  await text('[data-testid="live-bar"]', 'Bullward reads balances and positions only')
  assert.equal(await evaluate(() => new URLSearchParams(location.search).get('env')), 'live')
  await wait('LIVE navigation without paper pages', () => {
    const labels = [...document.querySelectorAll('nav[aria-label="Workspace"] a')].map(item => item.innerText.trim())
    return labels.includes('Accounts') && !labels.includes('Dashboard') && !labels.includes('Paper Trade automation')
  })
  // The order locks are shown as the backend reports them, and the first of them is closed in the code.
  await text('[data-testid="live-execution"]', 'Orders locked')
  // Nothing is connected here, so no claim can succeed. The old body is refused, and the page's own body passes validation.
  const claim = body => evaluate(async data => (await fetch('/api/live/brokers/schwab/accounts', { method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Bullward-Environment': 'live' }, body: JSON.stringify(data) })).status, body)
  const fingerprint = '0'.repeat(64)
  assert.equal(await claim({ fingerprints: [fingerprint] }), 422)
  assert.equal(await claim({ accounts: [{ fingerprint, account_class: 'retirement' }] }), 409)
  await button('Add manual account')
  await labeledField('Account name', 'Smoke manual')
  await labeledField('Cash (USD, optional)', '250.50')
  await button('Create account')
  await text('#live-manual-title', 'Smoke manual', true)
  await button('Add a holding')
  await labeledField('Ticker symbol', 'ZZZZ')
  await labeledField('Shares', '3')
  await labeledField('Total cost (USD, optional)', '30')
  await button('Add holding')
  // No stored price exists for this ticker, so the holding is valued, and labeled, at cost.
  await text('[data-testid="live-holdings"] [data-instrument="ZZZZ"]', 'At cost')
  await text('[data-testid="live-total"]', '$280.50')
  const accounts = () => evaluate(async () => (await (await fetch('/api/live/accounts', { headers: { 'X-Bullward-Environment': 'live' } })).json()).accounts)
  const created = (await accounts()).find(item => item.name === 'Smoke manual')
  assert.match(created.id, /^lv_[0-9a-f]{32}$/)
  await text('[data-testid="compare-panel"]', 'Account against the market')
  await text('[data-testid="compare-panel"] .notes', 'No closing prices for ZZZZ')
  await text('[data-testid="compare-panel"] .notes', 'as if you had held it the whole time')
  assert.equal(await evaluate(() => !!document.querySelector('[data-testid="compare-gain"]')), false, 'without a price there is no gain')
  assert.deepEqual([created.kind, created.status], ['manual', 'active'])
  // A manual account has no broker behind it: no ticket, no orders and no emergency controls, and the backend refuses it too.
  for (const part of ['live-trade', 'live-ticket', 'live-orders', 'live-emergency', 'live-activation']) {
    assert.equal(await evaluate(id => !!document.querySelector(`[data-testid="${id}"]`), part), false, 'a manual account must not show ' + part)
  }
  const call = (method, path, data) => evaluate(async (method, path, data) => {
    const response = await fetch('/api/live' + path, { method, headers: { 'Content-Type': 'application/json', 'X-Bullward-Environment': 'live' },
      ...(data && { body: JSON.stringify(data) }) })
    return { status: response.status, body: await response.json() }
  }, method, path, data)
  const execution = (await call('GET', '/execution')).body
  assert.equal(execution.locked, true, 'live execution must be locked')
  assert.equal(execution.locks.find(item => item.id === 'code').open, false, 'the lock in the code must be closed')
  assert.deepEqual(execution.accounts, [], 'no account here can place orders')
  const order = { side: 'buy', instrument: 'ZZZZ', quantity: 1, order_type: 'limit', limit_price: '1.00' }
  const refused = await call('POST', '/accounts/' + created.id + '/orders/prepare', order)
  assert.ok([404, 409].includes(refused.status), 'a manual account must refuse an order, got ' + refused.status)
  assert.equal((await call('POST', '/orders/' + 'f'.repeat(32) + '/confirm', { consent: 'f'.repeat(64) })).status, 404)
  await link('Chart')
  await text('[data-testid="live-chart-no-account"]', 'No LIVE ticket')
  assert.equal(await evaluate(() => !!document.querySelector('[data-testid="live-ticket"], [data-testid="live-confirm"]')), false, 'the LIVE Chart must offer no ticket without a connected account')
  // The kill switch works on every LIVE page. Releasing it requires owning a LIVE broker account (Prompt 94 M1).
  const killOn = async () => (await call('GET', '/execution')).body.kill.on
  assert.equal(await killOn(), false, 'the kill switch must start released')
  await button('Pull the kill switch')
  await text('[data-testid="live-kill-on"]', 'Kill switch on')
  await text('[data-testid="live-kill-answer"]', 'The kill switch is on. No new buy order can be sent, and automation has stopped.')
  await text('[data-testid="live-kill-answer"] [data-testid="live-made"]', 'Positions made by automation')
  assert.equal(await killOn(), true)
  await link('Accounts')
  await text('[data-testid="live-kill-on"]', 'Kill switch on')
  await text('[data-testid="live-execution"]', 'Kill switch on')
  await labeledField('Type “RE-ARM”', 'RE-ARM')
  await button('Release the kill switch')
  await text('[data-testid="live-release"] [role="alert"]', 'Only the owner of a LIVE broker account can release the kill switch.')
  assert.equal(await killOn(), true)
  await text('#live-manual-title', 'Smoke manual', true)
  await button('Archive account')
  // It holds cash and a stock, so archiving asks for its name.
  await wait('archiving locked until the name is typed', () =>
    [...document.querySelectorAll('button')].find(item => item.innerText.trim() === 'Archive now')?.disabled === true)
  await labeledField('Type “Smoke manual” to archive it', 'Smoke manual')
  await button('Archive now')
  await text('[data-testid="live-manual-account"] .term-header', 'Archived')
  assert.equal((await accounts()).find(item => item.id === created.id).status, 'archived')
  await checkLiveAutomation()
  // Now that this profile owns a LIVE broker account, releasing the kill switch succeeds.
  await link('Accounts')
  await text('[data-testid="live-kill-on"]', 'Kill switch on')
  await labeledField('Type “RE-ARM”', 'RE-ARM')
  await button('Release the kill switch')
  await text('[data-testid="live-released"]', 'The kill switch is released.')
  await wait('no kill switch chip after the release', () => !document.querySelector('[data-testid="live-kill-on"], [data-testid="live-release"]'))
  assert.equal(await killOn(), false)

  await button('PAPER')
  await wait('PAPER without the LIVE bar', () => !document.querySelector('[data-testid="live-bar"]') &&
    !new URLSearchParams(location.search).has('env') && document.querySelector('h1')?.innerText.trim() === 'Dashboard')
  assert.deepEqual(await paperPage(), before, 'the LIVE visit must leave the paper portfolios unchanged')
  await link('User accounts')
  console.log('Browser PASS: the switch opens LIVE with its bar, the order locks are closed, neither a manual account nor the LIVE Chart offers a ticket and the order routes refuse, the kill switch is pulled from the Chart and released on Accounts, a manual account and holding show their price source and archive only with the name typed, and PAPER portfolios are unchanged.')
}

async function checkAccountsAndOnboarding() {
  const password = 'Smoke!Trader-2026'
  await send('Page.navigate', { url: base + '/?source=signup' })
  await text('.auth-card h1', 'Create your account', true)
  await submitAuth()
  await wait('specific inline sign-up errors', () => document.querySelectorAll('.auth-card .auth-error').length === 4)
  await labeledField('Display name', 'Smoke trader')
  await labeledField('Username or email', 'Smoke.Trader')
  await labeledField('Password', 'weak')
  await labeledField('Confirm password', 'weak')
  await text('.auth-strength', 'Too weak')
  await labeledField('Password', password)
  await labeledField('Confirm password', password)
  await text('.auth-strength', 'Very strong')
  await submitAuth()
  await text('[data-testid="onboarding"] h1', 'What are you trading for?', true)
  await evaluate(() => {
    const tile = label => [...document.querySelectorAll('.onb-tile')].find(item => item.innerText.includes(label)).querySelector('input')
    for (const label of ['Active trading', 'Intraday', 'Swing']) tile(label).click()
  })
  await wait('default horizon Swing', () => {
    const radio = [...document.querySelectorAll('.onb-segment label')].find(item => item.innerText.trim() === 'Swing')?.querySelector('input')
    if (!radio) return false
    radio.click()
    return radio.checked
  })
  for (const title of ['How much experience do you have?', 'Do you already use a brokerage?', 'Risk and instruments', 'Tickers and AI assistance']) {
    await button('Next')
    await text('[data-testid="onboarding"] h1', title, true)
  }
  await field('.onb-card textarea', 'NVDA, MSFT')
  await button('Next')
  await text('.onb-review', 'NVDA, MSFT')
  await text('.onb-review', 'Swing')
  const startsBefore = (await fixture('state')).automation_starts.length
  await button('Save preferences')
  await wait('dashboard after onboarding', () => location.search === '' && document.querySelector('h1')?.innerText.trim() === 'Dashboard' &&
    document.querySelector('.profile-button.signed-in')?.title === 'Smoke trader')
  const account = (await workspace()).profiles.find(profile => profile.name === 'Smoke trader')
  assert.equal(account.has_credentials, true)
  // Watchlists are a protected read (Prompt 87 X4): read them with the signed-in page's session cookie.
  const lists = await evaluate(async id => (await fetch('/api/profiles/' + id + '/watchlists')).json(), account.id)
  assert.deepEqual(lists.find(list => list.name === 'Getting started').rows.map(row => row.symbol), ['NVDA', 'MSFT'])
  await link('Analyzer')
  await wait('Analyzer preselects the account horizon', () =>
    document.querySelector('[data-testid="horizon-picker"] button[data-horizon="swing"]')?.getAttribute('aria-pressed') === 'true')
  await link('Paper Trade automation')
  await wait('Automation opens on Active (24h+) with overnight enabled and stopped', () =>
    document.querySelector('#auto-horizon-heading')?.innerText.includes('Active (24h+)') &&
    document.querySelector('[data-testid="allow-overnight-toggle"]')?.checked === true &&
    document.querySelector('main [role=status]')?.innerText.includes('Stopped'))
  assert.equal((await fixture('state')).automation_starts.length, startsBefore, 'onboarding must never start automation')

  // Guided Investing: passive onboarding preferences highlight Guided Investing as default, pre-select matching tier,
  // live on dedicated top-level Guided Investing page, require manual opt-in per portfolio, and disable automation while active.
  await link('User accounts')
  await wait('Edit preferences link on User accounts', () => {
    const el = document.querySelector('[data-testid="edit-preferences"]')
    if (!el) return false
    el.click()
    return true
  })
  await text('[data-testid="onboarding"] h1', 'What are you trading for?', true)
  await wait('saved preferences loaded into onboarding form', () => {
    const tile = label => [...document.querySelectorAll('.onb-tile')]
      .find(item => item.querySelector('strong')?.innerText.trim() === label)?.querySelector('input')
    return document.querySelector('.auth-back')?.innerText.trim() === 'Trading preferences' &&
      tile('Active trading')?.checked === true &&
      tile('Intraday')?.checked === true &&
      tile('Swing')?.checked === true
  })
  await evaluate(() => {
    const tile = label => [...document.querySelectorAll('.onb-tile')]
      .find(item => item.querySelector('strong')?.innerText.trim() === label).querySelector('input')
    for (const label of ['Active trading', 'Intraday', 'Swing']) {
      const box = tile(label)
      if (box.checked) box.click()
    }
    for (const label of ['Long-term growth', 'Long-term']) {
      const box = tile(label)
      if (!box.checked) box.click()
    }
  })
  await wait('default horizon Long-term', () => {
    const radio = [...document.querySelectorAll('.onb-segment label')].find(item => item.innerText.trim() === 'Long-term')?.querySelector('input')
    if (!radio) return false
    radio.click()
    return radio.checked
  })
  for (const title of ['How much experience do you have?', 'Do you already use a brokerage?', 'Risk and instruments', 'Tickers and AI assistance', 'Review your setup']) {
    await button('Next')
    await text('[data-testid="onboarding"] h1', title, true)
  }
  await wait('Onboarding review highlights Guided Investing (Growth)', () => {
    const rec = document.querySelector('[data-testid="onboarding-recommendation"]')
    return rec?.dataset.mode === 'guided' && rec.innerText.includes('Guided Investing (Growth)')
  })
  await button('Save preferences')
  await wait('Dashboard defaults primary CTA to Guided Investing (Growth) without auto-starting a plan', () => {
    const cta = document.querySelector('[data-testid="dashboard-investing-cta"]')
    const primary = document.querySelector('[data-testid="dashboard-primary-cta"]')
    return location.search === '' && cta?.dataset.recommended === 'guided' &&
      primary?.getAttribute('href') === '/?source=guided' &&
      primary.innerText.includes('Open Guided Investing (Growth)') &&
      !document.querySelector('[data-testid="guided-plan-badge"]')
  })
  await wait('open Guided Investing from Dashboard primary CTA', () => {
    const el = document.querySelector('[data-testid="dashboard-primary-cta"]')
    if (!el) return false
    el.click()
    return true
  })
  await text('h1', 'Guided Investing', true)
  await wait('Guided Investing pre-selects Growth tier and waits for manual opt-in', () =>
    document.querySelector('[data-testid="guided-status"]')?.innerText.includes('Not started') &&
    document.querySelector('[data-testid="guided-preferred-tier-note"]')?.innerText.includes('Growth') &&
    document.querySelector('[data-testid="guided-tier-selector"] input[value="growth"]')?.checked === true)
  await wait('click Start plan', () => {
    const btn = document.querySelector('[data-testid="guided-save-btn"]')
    if (!btn || btn.disabled) return false
    btn.click()
    return true
  })
  await text('[data-testid="guided-status"]', 'Growth · Active')
  await wait('an active plan leads with its status, folds the settings away and flags no fund before the first purchase', () => {
    const page = document.querySelector('[data-testid="guided-investing"]')
    const settings = page.querySelector('[data-testid="guided-settings"]')
    return page.querySelector('[data-testid="guided-state"]')?.innerText.trim().length > 0 &&
      settings?.tagName === 'DETAILS' && settings.open === false &&
      settings.querySelector('[data-testid="guided-advanced"]')?.open === false &&
      page.querySelectorAll('[data-testid="guided-allocation-table"] .outside').length === 0 &&
      page.scrollWidth <= page.clientWidth + 1
  })
  await link('Dashboard')
  await text('[data-testid="guided-plan-badge"]', 'GUIDED · GROWTH')
  await link('Paper Trade automation')
  await wait('Automation is disabled while portfolio is opted into Guided Investing', () =>
    Boolean(document.querySelector('[data-testid="automation-guided-lock"]')) &&
    document.querySelector('[data-testid="automation-start"]')?.disabled === true)
  await link('Guided Investing')
  await wait('click Pause on Guided Investing', () => {
    const btn = document.querySelector('[data-testid="guided-pause-btn"]')
    if (!btn || btn.disabled) return false
    btn.click()
    return true
  })
  await text('[data-testid="guided-status"]', 'Growth · Paused')
  await evaluate(() => {
    const limit = document.querySelector('#guided-drift')
    limit.value = '99'
    limit.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await wait('a refused setting inside two closed folds is shown instead of sent', () => {
    const save = document.querySelector('[data-testid="guided-unsaved-save"]')
    if (save?.innerText.trim() !== 'Save and resume') return false
    const folds = ['guided-settings', 'guided-advanced'].map(id => document.querySelector(`[data-testid="${id}"]`))
    for (const fold of folds) fold.open = false
    save.click()
    return folds.every(fold => fold.open) && document.activeElement?.id === 'guided-drift'
  })
  await button('Discard changes')
  await wait('discarding brings the saved settings and Resume back', () =>
    document.querySelector('#guided-drift')?.value === '5' && !document.querySelector('[data-testid="guided-unsaved"]') &&
    document.querySelector('[data-testid="guided-resume-btn"]')?.innerText.trim() === 'Resume plan')
  await link('Paper Trade automation')
  await wait('Automation unlocks after pausing Guided Investing', () =>
    !document.querySelector('[data-testid="automation-guided-lock"]') &&
    document.querySelector('#auto-horizon-heading')?.innerText.includes('Active (24h+)'))
  console.log('Browser PASS: dedicated Guided Investing page, passive onboarding default + tier preselection, manual opt-in disabling automation, refused hidden setting shown, and unlock on pause.')

  await link('User accounts')
  await text('[data-testid="account-security"]', 'smoke.trader')
  await text('[data-testid="ai-providers"] [data-task="scanner_screen"]', 'Scanner pre-screen')
  await text('[data-testid="ai-health"]', 'No DeepSeek key')
  await text('[data-testid="ai-data-note"]', 'never account IDs, emails or keys')
  await text('[data-testid="ai-providers"] .ai-spend', 'of $5.00 today (estimate)')
  const pickFallback = value => evaluate(choice => {
    const select = document.querySelector('[data-task="news_relevance"] select[aria-label$="fallback"]')
    select.value = choice
    select.dispatchEvent(new Event('change'))
  }, value)
  // The select is disabled while a save runs, and the page ignores a change made then.
  const fallbackReady = () => wait('news fallback select enabled', () => {
    const select = document.querySelector('[data-task="news_relevance"] select[aria-label$="fallback"]')
    return Boolean(select) && !select.disabled
  })
  await fallbackReady()
  await pickFallback('none')
  await wait('news fallback saved', async () => (await (await fetch('/api/ai/providers')).json())
    .tasks.find(task => task.task === 'news_relevance').fallback === 'none')
  await fallbackReady()
  await pickFallback('openai')
  await wait('news fallback restored', async () => (await (await fetch('/api/ai/providers')).json())
    .tasks.find(task => task.task === 'news_relevance').fallback === 'openai')
  await checkAccountAutomations(account.id)
  await checkLiveEnvironment()
  await button('Sign out')
  await text('.auth-card h1', 'Sign in to Smoke trader', true)
  await labeledField('Username or email', 'smoke.trader')
  await labeledField('Password', 'Wrong!Password-1')
  await submitAuth()
  await text('.auth-alert', 'Username/email or password is incorrect.')
  await labeledField('Password', password)
  await submitAuth()
  await wait('signed in again without leaving the page', () => !document.querySelector('.auth-shell') &&
    document.querySelector('.profile-button.signed-in')?.title === 'Smoke trader')
  await evaluate(() => fetch('/api/auth/sign-out', { method: 'POST' }).then(() => localStorage.setItem('bullward-auth-changed', String(Date.now()))))
  await send('Page.reload')
  await text('.auth-card h1', 'Sign in to Smoke trader', true)
  await wait('continue with the passwordless default profile', () => {
    const choice = [...document.querySelectorAll('.auth-alt button')].find(item => item.innerText.includes('Local profile'))
    if (!choice) return false
    choice.click()
    return true
  })
  await wait('workstation on a passwordless profile', () => !document.querySelector('.auth-shell') && document.querySelector('.profile-button') &&
    !document.querySelector('.profile-button.protected'))
  console.log('Browser PASS: sign-up with inline errors and strength meter, onboarding saved per account (watchlist seed, Analyzer and automation horizon, no auto-start), sign-out gate, wrong password, sign-in and passwordless fallback.')
}

async function checkSchwabAndNews() {
  await link('Dashboard')
  await text('h1', 'Dashboard', true)
  await text('[data-testid="schwab-banner"] [data-testid="schwab-status-chip"]', 'Schwab')
  await text('[data-testid="news-panel"] [data-testid="news-market"]', 'Fixture Macro: Fed minutes keep rate outlook unchanged')
  await link('Technical')
  await text('h1', 'Technical', true)
  await text('[data-testid="schwab-panel"] [data-testid="schwab-status-chip"]', 'Schwab')
  console.log('Browser PASS: Schwab status chip (Dashboard & Technical) and offline News panel render cleanly.')
}

// As the page writes them: the sign belongs to the rounded number, and a zero has none.
function signed(value, unit) {
  if (!Number.isFinite(value)) return '—'
  // The table rounds decimal ties half away from zero. Binary toFixed can
  // display 0.295 as 0.29, and omits grouping for larger changes.
  return new Intl.NumberFormat('en-US', {
    minimumFractionDigits: 2, maximumFractionDigits: 2, signDisplay: 'exceptZero',
  }).format(value) + unit
}

// Prompt 89. The prices and the "Compared desk" portfolio are constructed (scripts/workstation_compare.py). Every number
// on the page must be the one of the route, and the portfolio's lead is recomputed here.
async function checkComparison() {
  const read = async path => {
    const response = await fetch(base + path, { signal: AbortSignal.timeout(10000) })
    assert.equal(response.status, 200, path)
    return response.json()
  }
  const press = (group, name) => wait('comparison choice ' + name, (group, name) => {
    const target = [...document.querySelectorAll(`[data-testid="compare-panel"] ${group} button`)].find(b => b.innerText.trim() === name)
    target?.click()
    return Boolean(target)
  }, group, name)
  const shows = async (path, column) => {
    const { lines } = await read(path)
    assert.ok(lines.every(line => line.points.length > 1 && line.points[0][1] === 0), 'all lines start at 0')
    for (const line of lines) {
      await wait('comparison row ' + line.key, (key, cells) => {
        const row = document.querySelector(`[data-testid="compare-table"] tr[data-line="${key}"]`)
        return row && JSON.stringify([...row.querySelectorAll('td')].map(cell => cell.innerText)) === cells
      }, line.key, JSON.stringify([signed(line.change, '%'), signed(line.versus, ' pts'), signed(line.drawdown, '%')]))
    }
    await text('[data-testid="compare-table"] thead', column)
    return lines
  }
  const fits = async name => {
    for (const theme of ['light', 'dark']) {
      if (await evaluate(() => document.documentElement.dataset.theme) !== theme) await button(theme === 'dark' ? 'Dark mode' : 'Light mode')
      for (const width of [1280, 390]) {
        await send('Emulation.setDeviceMetricsOverride', { width, height: 900, deviceScaleFactor: 1, mobile: false })
        await wait(`${name} comparison fits ${width}px in ${theme}`, width => {
          const panel = document.querySelector('[data-testid="compare-panel"]'), canvas = panel?.querySelector('.compare-canvas')
          return innerWidth === width && canvas?.querySelector('canvas') && canvas.getBoundingClientRect().width > 200 &&
            panel.scrollWidth <= panel.clientWidth + 1 && panel.getBoundingClientRect().right <= width + 1
        }, width)
      }
    }
    await send('Emulation.clearDeviceMetricsOverride')
    await button('Light mode')
  }

  const { book, profile } = await fixture('compare/add', 'POST')
  await evaluate(id => { localStorage.setItem('invest-workspace-profile', id); localStorage.removeItem('bullward-compare:portfolio:' + id) }, profile)
  await send('Page.navigate', { url: base })
  await text('h1', 'Dashboard', true)
  await wait('comparison portfolio', book => {
    const select = document.querySelector('[data-testid="compare-book"]')
    if (![...select?.options ?? []].some(option => option.value === book)) return false
    select.value = book
    return select.dispatchEvent(new Event('change', { bubbles: true }))
  }, book)
  await press('.ranges', '1M')
  await press('.chips', 'Nasdaq-100')
  const path = `/api/compare/portfolio?book=${book}&profile=${profile}&range=1M&benchmarks=SPY,QQQ`
  const [mine, spy] = await shows(path, 'Portfolio vs index')
  assert.ok(Math.abs(mine.change - spy.change - spy.versus) < 0.001 && mine.points.some(([, change]) => change), JSON.stringify([mine.change, spy.change, spy.versus]))
  await text('[data-testid="compare-lead"]', signed(mine.change, '%'))
  await text('[data-testid="compare-lead"]', `${Math.abs(spy.versus).toFixed(2)} points ${spy.versus > 0 ? 'ahead of' : 'behind'} the S&P 500`)
  await fits('dashboard')
  await send('Page.reload')
  await shows(path, 'Portfolio vs index')
  await fixture('compare/remove', 'POST')

  await send('Page.navigate', { url: base + '/?source=live&symbol=SPY' })
  await wait('Compare on the chart', () => { const b = document.querySelector('[data-testid="compare-toggle"]'); b?.click(); return Boolean(b) })
  await press('.chips', 'Dow 30')
  await field('[data-testid="compare-panel"] .extra input', 'AAPL')
  await press('.extra', 'Add')
  await shows('/api/compare?symbols=SPY,DIA,AAPL&range=3M', 'vs S&P 500')
  await press('.ranges', '5D')
  await shows('/api/compare?symbols=SPY,DIA,AAPL&range=5D', 'vs S&P 500')
  await fits('chart')
  await evaluate(() => document.querySelector('[data-testid="compare-panel"] button.close').click())
  await wait('closed comparison', () => !document.querySelector('[data-testid="compare-panel"]'))
  console.log('Browser PASS: a paper portfolio and the chart ticker against index funds match the API, keep the choices after reload and fit 1280px and 390px in both themes.')
}

// Prompt 92. "Kept desk" is a holdings file imported ten sessions ago (scripts/workstation_compare.py): its line reaches back
// before the import, its gain comes from the average prices, and the Analyzer checks everything it holds. OpenAI is a stand-in.
async function checkHoldings() {
  const { book, profile } = await fixture('compare/import', 'POST')
  const response = await fetch(`${base}/api/compare/portfolio?book=${book}&profile=${profile}&range=1M&benchmarks=SPY`, { signal: AbortSignal.timeout(10000) })
  const found = await response.json(), own = found.lines[0].points
  assert.ok(found.assumed > own[0][0] && found.assumed < own.at(-1)[0], 'the import lies inside the range')
  // 100 x 80, 10 x 500 and 50 x 400 were paid for the three stocks with a price.
  const worth = found.holdings.filter(row => row.value !== null).reduce((sum, row) => sum + row.value, 0)
  assert.ok(Math.abs(found.gain.amount - (worth - 33_000)) < 0.02 && found.gain.cost === 33_000, JSON.stringify(found.gain))
  await evaluate((id, book) => { localStorage.setItem('invest-workspace-profile', id)
    localStorage.setItem('bullward-compare:portfolio:' + id, JSON.stringify({ range: '1M', indexes: ['SPY'], book })) }, profile, book)
  await send('Page.navigate', { url: base })
  await text('[data-testid="compare-gain"]', signed(found.gain.percent, '%'))
  await text('[data-testid="compare-gain"]', 'of 3 of 4 holdings')
  await text('[data-testid="compare-assumed"]', 'as if you had held these shares all along')
  await evaluate(() => { document.querySelector('[data-testid="compare-panel"] details').open = true })
  for (const row of found.holdings.filter(item => item.value !== null)) {
    await wait('holding ' + row.symbol, (symbol, cells) => {
      const shown = document.querySelector(`[data-testid="compare-holdings"] tr[data-holding="${symbol}"]`)?.innerText
      return shown && cells.every(cell => shown.includes(cell))
    }, row.symbol, ['$' + row.average.toFixed(2), '$' + row.price.toFixed(2), signed(row.gain, '%'), signed(row.change, '%')])
  }

  await openAnalyzer()
  await button('My holdings')
  await wait('the imported portfolio to check', book => {
    const select = document.querySelector('.holdings-check select')
    if (![...select?.options ?? []].some(option => option.value === book)) return false
    select.value = book
    return select.dispatchEvent(new Event('change', { bubbles: true }))
  }, book)
  await button('Check holdings')
  await wait('every holding with its result', () => JSON.stringify([...document.querySelectorAll('[data-testid="holdings-table"] tbody')]
    .map(row => [row.dataset.holding, row.dataset.status])) === JSON.stringify([['IWM', 'review'], ['AAPL', 'watch'], ['QQQ', 'ok'], ['GONE', 'unknown']]))
  await text('[data-testid="holdings-table"] tbody[data-holding="AAPL"]', 'Check whether the reason you bought it still holds.')
  await text('[data-testid="holdings-summary"]', 'Look at the weakest holding first.')
  assert.equal(await evaluate(() => document.querySelector('[data-testid="holdings-summary"]').innerText.includes('987')), false, 'an invented figure must not show')
  for (const theme of ['light', 'dark']) {
    if (await evaluate(() => document.documentElement.dataset.theme) !== theme) await button(theme === 'dark' ? 'Dark mode' : 'Light mode')
    for (const width of [1280, 390]) {
      await send('Emulation.setDeviceMetricsOverride', { width, height: 900, deviceScaleFactor: 1, mobile: false })
      await wait(`holdings check fits ${width}px in ${theme}`, width => {
        const panel = document.querySelector('[data-testid="holdings-check"]'), scroll = panel.querySelector('.table-scroll')
        return innerWidth === width && panel.getBoundingClientRect().right <= width + 1 && scroll.scrollWidth <= scroll.clientWidth + 1
      }, width)
    }
  }
  await send('Emulation.clearDeviceMetricsOverride')
  await button('Light mode')
  const calls = (await fixture('state')).analyzer_calls
  await evaluate(() => document.querySelector('[data-testid="holdings-table"] tbody[data-holding="QQQ"] button').click())
  await wait('the form filled in with the holding', () =>
    document.querySelector('[data-testid="analyzer-target-row-0"] input[type="text"]')?.value === 'QQQ' &&
    document.querySelector('[data-testid="horizon-picker"] button[data-horizon="long_term"]')?.getAttribute('aria-pressed') === 'true')
  assert.deepEqual((await fixture('state')).analyzer_calls, calls, 'the full analysis waits for the owner')
  await fixture('compare/remove', 'POST')
  console.log('Browser PASS: an imported portfolio reaches back before its import with the gain from its average prices, and the Analyzer checks all its holdings, drops an invented figure and hands one over to the full analysis without starting it.')
}

// Prompt 90: the countdown, the range bars, the Watch button, the movers and the key for the ticker search.
async function checkSmallFeatures() {
  const read = (path, options = {}) => evaluate(async (path, options) => {
    const response = await fetch(path, { ...options, headers: { 'Content-Type': 'application/json' } })
    return response.status === 204 ? null : response.json()
  }, path, options)
  const setTheme = async theme => {
    if (await evaluate(() => document.documentElement.dataset.theme) !== theme) await button(theme === 'dark' ? 'Dark mode' : 'Light mode')
  }
  const countsDown = async () => {
    const { sessions, now } = await read('/api/market/days')
    const open = now >= sessions[0][0]
    const change = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit' }).format(sessions[0][open ? 1 : 0])
    await wait('countdown', (word, change) => {
      const shown = document.querySelector('[data-testid="market-countdown"]')
      return shown?.getClientRects().length && new RegExp(`${word} (\\w{3} )?${change} ET · in \\d+[dhm] \\d+[hms]`).test(shown.innerText)
    }, open ? 'Closes' : 'Opens', change)
  }

  await send('Page.navigate', { url: base + '/?source=live&symbol=SPY' })
  await wait('Watch on the chart', () => document.querySelector('[data-testid="watch-toggle"]'))
  await countsDown()
  await wait('day range of the quote', () => {
    const bar = document.querySelector('[data-testid="range-bars"] [data-range="day"]')
    return bar?.innerText.replace(/\s+/g, ' ').trim() === 'Day range 490.00 502.50' && Math.abs(parseFloat(bar.querySelector('b').style.left) - 80) < 0.01
  })

  await evaluate(() => { document.activeElement?.blur(); scrollTo(0, 0) })
  await send('Input.dispatchKeyEvent', { type: 'keyDown', key: '/', code: 'Slash', text: '/' })
  await wait('ticker search after /', () => document.activeElement?.id === 'chart-ticker' && document.activeElement.value === 'SPY')
  await send('Input.dispatchKeyEvent', { type: 'keyDown', key: '/', code: 'Slash', text: '/' })
  await wait('a typed / in the search', () => document.activeElement.value === '/')
  await evaluate(() => document.activeElement.blur())

  const lists = '/api/profiles/' + await evaluate(() => localStorage.getItem('invest-workspace-profile')) + '/watchlists'
  const { id } = await read(lists, { method: 'POST', body: JSON.stringify({ name: 'Smoke funds', symbols: ['QQQ', 'DIA'] }) })
  await send('Page.reload')
  await wait('the list beside the chart', id => {
    const tab = [...document.querySelectorAll('.viewer-tabs button')].find(item => item.innerText.trim() === 'Watchlists')
    if (tab?.getAttribute('aria-pressed') === 'false') tab.click()
    const select = document.querySelector('[aria-label="Choose watchlist"]')
    if (![...select?.options ?? []].some(option => option.value === id)) return false
    select.value = id
    select.dispatchEvent(new Event('change', { bubbles: true }))
    return document.querySelectorAll('.viewer-row').length === 2
  }, id)
  const openMenu = () => wait('open watch menu', () => {
    if (!document.querySelector('.watch-menu')) document.querySelector('[data-testid="watch-toggle"]')?.click()
    return document.querySelector('.watch-row')
  })
  const pressRow = () => wait('press the list', () => {
    const row = [...document.querySelectorAll('.watch-row')].find(item => item.innerText.includes('Smoke funds'))
    row?.click()
    return Boolean(row)
  })
  await openMenu()
  await pressRow()
  await text('[data-testid="watch-done"]', 'SPY added to Smoke funds.')
  await text('[data-testid="watch-toggle"]', 'Watching')
  await wait('the new ticker beside the chart', () => document.querySelector('.chart-positions').innerText.includes('SPY') && document.querySelectorAll('.viewer-row').length === 3)
  assert.deepEqual((await read(lists)).find(item => item.id === id).rows.map(row => row.symbol), ['QQQ', 'DIA', 'SPY'])
  await send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape' })
  for (const theme of ['light', 'dark']) {
    await setTheme(theme)
    for (const width of [1280, 800, 390]) {
      await send('Emulation.setDeviceMetricsOverride', { width, height: 900, deviceScaleFactor: 1, mobile: false })
      await wait('width ' + width, width => innerWidth === width && !document.querySelector('.watch-menu'), width)
      await openMenu()
      const place = await evaluate(() => {
        const menu = document.querySelector('.watch-menu'), { left, right } = menu.getBoundingClientRect()
        const seen = document.elementFromPoint(left + 20, menu.querySelector('.watch-row').getBoundingClientRect().top + 8)
        return { left, right, page: document.documentElement.clientWidth, scroll: document.documentElement.scrollWidth, onTop: menu.contains(seen) || seen === null }
      })
      assert.ok(place.left >= 0 && place.right <= place.page && place.scroll <= place.page + 1 && place.onTop, `watch menu at ${width}px in ${theme}: ${JSON.stringify(place)}`)
      await evaluate(() => document.querySelector('[data-testid="watch-toggle"]').click())
    }
  }
  await send('Emulation.clearDeviceMetricsOverride')

  await link('Dashboard')
  await text('h1', 'Dashboard', true)
  await countsDown()
  await wait('movers of the watchlists', () => {
    const rows = [...document.querySelectorAll('[data-testid="watchlist-movers"] li')].map(row => row.innerText.replace(/\s+/g, ' ').trim())
    const at = rows.findIndex(row => row.endsWith('QQQ $420.00 +1.20%'))
    return at >= 0 && rows.findIndex(row => row.endsWith('SPY $500.00 +1.01%')) === at + 1 && rows.at(-1).endsWith('DIA $390.00 -0.51%')
  })
  for (const theme of ['dark', 'light']) {
    await setTheme(theme)
    for (const width of [1280, 390]) {
      await send('Emulation.setDeviceMetricsOverride', { width, height: 900, deviceScaleFactor: 1, mobile: false })
      await wait(`movers fit ${width}px in ${theme}`, width => {
        const panel = document.querySelector('[data-testid="watchlist-movers"]')
        return innerWidth === width && panel.scrollWidth <= panel.clientWidth + 1 && panel.getBoundingClientRect().right <= width + 1
      }, width)
    }
  }
  await send('Emulation.clearDeviceMetricsOverride')

  await link('Watchlists')
  await wait('the list on its page', () => {
    const tab = [...document.querySelectorAll('.wl-tab')].find(item => item.innerText.includes('Smoke funds'))
    tab?.click()
    return tab?.getAttribute('aria-selected') === 'true'
  })
  await field('[data-testid="watchlist-quick-add"]', 'micros')
  await wait('a suggestion by company name', () => {
    const found = [...document.querySelectorAll('.wl-suggest-menu button')].find(item => item.innerText.includes('Microsoft'))
    return found?.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true })) === false
  })
  await text('[data-testid="watchlist-table"]', 'MSFT')
  assert.deepEqual((await read(lists)).find(item => item.id === id).rows.map(row => row.symbol), ['QQQ', 'DIA', 'SPY', 'MSFT'])
  await read(lists + '/' + id, { method: 'DELETE' })
  await link('Dashboard')
  console.log('Browser PASS: market countdown, day range, / for the ticker search, Watch button with the list beside the chart, watchlist movers and ticker suggestions match the API and fit narrow windows in both themes.')
}

async function checkWatchlistScanner() {
  const profile = await evaluate(() => localStorage.getItem('invest-workspace-profile'))
  const saved = await fixture(profile ? 'scanner?profile=' + encodeURIComponent(profile) : 'scanner', 'POST')
  await link('Dashboard')
  const panel = '[data-testid="watchlist-scanner"]'
  await text(panel + ' [data-symbol="SPY"]', saved.label.reason)
  await text(panel + ' [data-symbol="SPY"]', 'Score ' + saved.score)
  await text(panel + ' [data-symbol="SPY"]', saved.change_pct.toFixed(2) + '%')
  for (const theme of ['light', 'dark']) {
    if (await evaluate(() => document.documentElement.dataset.theme) !== theme) {
      await button(theme === 'dark' ? 'Dark mode' : 'Light mode')
    }
    for (const width of [1280, 390]) {
      await send('Emulation.setDeviceMetricsOverride', { width, height: 900, deviceScaleFactor: 1, mobile: false })
      const fits = await evaluate(async selector => {
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
        const el = document.querySelector(selector)
        return el.scrollWidth <= el.clientWidth + 1 && el.getBoundingClientRect().right <= innerWidth + 1
      }, panel)
      assert.ok(fits, `scanner fits ${width}px in ${theme} mode`)
    }
  }
  await send('Emulation.clearDeviceMetricsOverride')
  await button('Light mode')
  const actions = await evaluate(selector => [...document.querySelectorAll(selector + ' [data-symbol="SPY"] a')]
    .map(anchor => [anchor.textContent, anchor.getAttribute('href')]), panel)
  assert.deepEqual(actions, [['Open chart', '/?source=live&symbol=SPY'],
    ['Add to automation', '/?source=automation&symbol=SPY']])
  console.log('Browser PASS: Watchlist scanner matches SQLite at 1280px and 390px in both themes, with chart and prefill links.')
}

async function apiQuiet(label, quietMs = 300, timeoutMs = 8000) {
  const deadline = Date.now() + timeoutMs
  let quietSince = Date.now()
  while (Date.now() < deadline) {
    if (apiInFlight.size) quietSince = Date.now()
    else if (Date.now() - quietSince >= quietMs) return
    await delay(25)
  }
  throw new Error('Timed out waiting for ' + label + ': ' + [...apiInFlight.values()].join(', '))
}

async function checkDemo() {
  const origin = new URL(base).origin
  const currentAccount = () => evaluate(async () => (await (await fetch('/api/auth/current')).json()).account)
  const sessionCookie = async () => {
    const { cookies } = await send('Network.getCookies', { urls: [origin] })
    return cookies.find(cookie => cookie.name === 'bullward_session')
  }
  function assertDemoTraffic() {
    assert.ok(demoRequests.some(({ url }) => new URL(url).pathname === '/api/demo/session'))
    for (const { url, headers } of demoRequests.splice(0)) {
      const parsed = new URL(url)
      // Vite's development transport reconnects when Page.reload replaces the document.
      if (parsed.protocol === 'ws:' && parsed.host === new URL(origin).host &&
        parsed.pathname === '/' && parsed.searchParams.has('token')) continue
      assert.equal(parsed.origin, origin)
      assert.ok(!parsed.pathname.startsWith('/api/') || parsed.pathname.startsWith('/api/demo/'), url)
      assert.ok(!Object.keys(headers).some(key => key.toLowerCase() === 'cookie'), url)
    }
  }
  await send('Network.enable')
  await send('Emulation.setDeviceMetricsOverride', { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false })
  await send('Page.navigate', { url: origin + '/?source=signin' })
  await text('.auth-card h1', 'Sign in', true)
  assert.equal(await currentAccount(), null)
  // The sign-in page's own startup reads (workspace, preferences) are not Demo traffic.
  await apiQuiet('sign-in startup reads')
  trackDemo = true
  await button('Enter Demo mode')
  await text('.demo-clock strong', '2017-02-14', true)
  await wait('historical chart canvas', () => document.querySelector('.demo-chart canvas')?.width > 100)
  const chart = await evaluate(() => {
    const canvas = document.querySelector('.demo-chart canvas')
    const box = canvas.getBoundingClientRect()
    return { x: box.left + box.width / 2, y: box.top + box.height / 2, before: canvas.toDataURL() }
  })
  await send('Input.dispatchMouseEvent', { type: 'mouseWheel', x: chart.x, y: chart.y, deltaX: 0, deltaY: -200 })
  await wait('wheel zoom redraws historical candles', before =>
    document.querySelector('.demo-chart canvas').toDataURL() !== before, chart.before)
  await text('.chart-footer', 'Huge Stock Market Dataset')
  assert.equal(await evaluate(() => document.querySelector('.demo-sidebar').getBoundingClientRect().left >
    document.querySelector('.demo-chart').getBoundingClientRect().left), true)
  assert.deepEqual(await evaluate(() => [...document.querySelector('.demo-toolbar select').options].map(item => item.value)),
    ['SPY', 'AAPL', 'MSFT', 'AMZN', 'GOOGL', 'META', 'NVDA', 'TSLA'])
  await field('.demo-toolbar select', 'TSLA')
  await text('#demo-chart-title', 'TSLA')
  await button('Simulate buy')
  await text('.demo-ledger section:last-child', 'Manual')
  await button('Start demo automation')
  await button('Play replay')
  await wait('backend advances replay', () => document.querySelector('.demo-clock strong')?.textContent > '2017-02-14')
  await button('Pause')
  await text('.demo-ledger section:last-child', 'SMA entry')
  await button('Stop automation')
  await text('.demo-sidebar', 'Protective exits active')
  await send('Page.reload')
  await text('.demo-clock', 'Paused')
  await text('.demo-ledger section:last-child', 'Manual')
  assert.ok(demoRequests.length >= 7)
  assertDemoTraffic()
  trackDemo = false
  await button('Exit demo')
  await text('.auth-card h1', 'Sign in', true)
  assert.equal(await evaluate(() => location.search), '?source=signin')
  assert.equal(await currentAccount(), null)
  assert.equal(await sessionCookie(), undefined)

  await send('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 1, mobile: true })
  await send('Page.navigate', { url: origin + '/?source=signup' })
  await text('.auth-card h1', 'Create your account', true)
  await apiQuiet('sign-up startup reads')
  trackDemo = true
  await button('Enter Demo mode')
  await text('.demo-clock strong', '2017-02-14', true)
  await text('.demo-ledger section:last-child', 'No simulated fills yet.')
  await button('Next day')
  await text('.demo-clock strong', '2017-02-15', true)
  await wait('mobile chart and sidebar stack within viewport', () =>
    document.documentElement.scrollWidth === innerWidth &&
    document.querySelector('.demo-sidebar').getBoundingClientRect().top >
      document.querySelector('.demo-chart').getBoundingClientRect().bottom)
  await button('Reset demo')
  await text('.demo-clock strong', '2017-02-14', true)
  assertDemoTraffic()
  trackDemo = false
  await button('Exit demo')
  await text('.auth-card h1', 'Create your account', true)
  assert.equal(await evaluate(() => location.search), '?source=signup')
  assert.equal(await currentAccount(), null)
  assert.equal(await sessionCookie(), undefined)

  const password = 'A!7' + crypto.randomUUID()
  await labeledField('Display name', 'Demo smoke trader')
  await labeledField('Username or email', 'demo.smoke')
  await labeledField('Password', password)
  await labeledField('Confirm password', password)
  await submitAuth()
  await text('[data-testid="onboarding"] h1', 'What are you trading for?', true)
  assert.equal(await evaluate(() => !!document.querySelector('.auth-demo')), false)
  await button('Skip for now')
  await wait('signed-in account after onboarding', () =>
    document.querySelector('.profile-button.signed-in')?.title === 'Demo smoke trader')
  const account = await currentAccount()
  const cookie = await sessionCookie()
  assert.equal(account.login, 'demo.smoke')
  assert.ok(cookie?.httpOnly)
  await link('User accounts')
  await text('[data-testid="account-security"]', 'demo.smoke')
  assert.equal(await evaluate(() => !!document.querySelector('main button.auth-demo')), false)
  const storedSelection = () => evaluate(() => {
    const profile = localStorage.getItem('invest-workspace-profile')
    return { profile, portfolio: localStorage.getItem('invest-workspace-portfolio-' + profile) }
  })
  const selection = await storedSelection()
  assert.equal(selection.profile, account.id)
  assert.ok(selection.portfolio)
  await button('Open menu')
  await wait('sole workstation Demo entry belongs to Settings and tools', () => {
    const entries = [...document.querySelectorAll('button')].filter(item => item.textContent.trim() === 'Enter Demo mode')
    return entries.length === 1 && !!entries[0].closest('[aria-label="Settings and tools"]')
  })
  trackDemo = true
  await button('Enter Demo mode')
  await text('.demo-clock strong', '2017-02-14', true)
  await button('Simulate buy')
  await text('.demo-ledger section:last-child', 'Manual')
  await send('Page.reload')
  await text('.demo-ledger section:last-child', 'Manual')
  assertDemoTraffic()
  trackDemo = false
  await button('Exit demo')
  await text('h1', 'User accounts', true)
  await wait('authenticated profile restored', () => document.querySelector('.profile-button.signed-in')?.title === 'Demo smoke trader')
  assert.equal(await evaluate(() => location.search), '?source=profile')
  assert.deepEqual(await storedSelection(), selection)
  assert.deepEqual(await currentAccount(), account)
  assert.ok((await sessionCookie())?.value === cookie.value, 'Demo exit must preserve the original HttpOnly session')
  await button('Sign out')
  await text('.auth-card h1', 'Sign in to Demo smoke trader', true)
  await button('Create account')
  await text('.auth-card h1', 'Create your account', true)
  await button('Enter Demo mode')
  await text('.demo-clock strong', '2017-02-14', true)
  await send('Page.reload')
  await text('.demo-clock strong', '2017-02-14', true)
  await button('Exit demo')
  await text('.auth-card h1', 'Create your account', true)
  assert.equal(await evaluate(() => location.search), '?source=profile')
  assert.equal(await currentAccount(), null)
  console.log('Browser PASS: signed-out sign-in and sign-up round trips, authenticated Settings round trip with original cookie and portfolio, desktop and mobile replay, simulated fills and Demo-only network.')
}
