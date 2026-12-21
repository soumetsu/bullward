import assert from 'node:assert/strict'
import { mkdir, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'

const [endpoint, base] = process.argv.slice(2)
const socket = new WebSocket(endpoint)
const pending = new Map()
let id = 0
let sessionId

socket.addEventListener('message', ({ data }) => {
  const reply = JSON.parse(data)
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
  const response = await fetch(base + '/api/workstation-smoke/' + path, {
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
  const response = await fetch(base + '/api/workspace', { signal: AbortSignal.timeout(5000) })
  assert.equal(response.status, 200)
  return response.json()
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
    const actions = document.querySelector('.header-actions')
    const avatar = actions?.querySelector('.profile-button')
    const nav = actions?.closest('nav')
    return avatar?.children.length === 1 && actions.firstElementChild.classList.contains('paper-nav') &&
      Math.abs(actions.getBoundingClientRect().right - nav.getBoundingClientRect().right) < 2
  })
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
  await link('Live chart')
  await field('[aria-labelledby="paper-heading"] input[type="number"]', '2')
  await submitManualOrder('Buy')
  await text('[aria-labelledby="paper-heading"] [role="status"]', 'pending')
  assert.ok(Number.isSafeInteger((await fixture('portfolio-price/fill', 'POST')).row_id))
  await text('[data-testid="paper-shares"]', '2', true)
  await text('[data-testid="paper-cash"]', '$950.00', true)
  await text('#manual-order', 'You own 2 shares')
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
  await link('Live chart')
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
  await link('Live chart')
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
  await button('Close analysis')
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
  assert.equal(await evaluate(()=>document.querySelectorAll('.chain svg').length),2)
  await button('Next expiration · 2039-12-23')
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
  await checkAllPortfoliosPositions()
  await checkAccountsAndOnboarding()
  await checkFillAlerts()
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
  await button('Toggle chart chat')
  await button('New chat')
  await evaluate(() => {
    const Native = window.WebSocket
    window.WebSocket = class extends Native {
      constructor(url,...args) {
        if (!url.endsWith('/api/chat/voice')) return new Native(url,...args)
        const peer = { readyState:1, bufferedAmount:0, close(){this.readyState=3},
          send(data) {
            if(typeof data==='string') {
              const packet=JSON.parse(data)
              if(packet.profile_id && packet.book) {
                this.onmessage({data:'{"ready":true}'})
                this.onmessage({data:'{"requestChart":true}'})
              } else window.fixtureFrame=packet
            }
            else if(!this.done) {
              this.done=true
              this.onmessage({data:new Int16Array(2400).buffer})
              this.onmessage({data:JSON.stringify({inputTranscription:{text:'Fixture question'},
                outputTranscription:{text:'Fixture spoken reply'},turnComplete:true})})
            }
          }}
        setTimeout(()=>peer.onopen(),10)
        return peer
      }
    }
    navigator.mediaDevices.getUserMedia=async()=>{
      const context=new AudioContext()
      const stream=context.createMediaStreamDestination()
      const oscillator=context.createOscillator()
      oscillator.connect(stream)
      oscillator.start()
      await context.resume()
      window.fixtureTrack=stream.stream.getAudioTracks()[0]
      return stream.stream
    }
  })
  await button('Start Gemini voice')
  await text('#chart-agent-chat','Fixture spoken reply')
  assert.ok(await evaluate(()=>window.fixtureFrame?.chart?.symbol==='SPY' && window.fixtureFrame.jpeg?.startsWith('/9j/')))
  await button('End voice')
  assert.equal(await evaluate(()=>window.fixtureTrack.readyState),'ended')
  await evaluate(()=>{navigator.mediaDevices.getUserMedia=async()=>{throw new DOMException('Denied','NotAllowedError')}})
  await button('Start Gemini voice')
  await text('.voice-bar','Allow microphone access')
  const previousDocument = await evaluate(() => performance.timeOrigin)
  await send('Page.reload')
  await wait('chat launcher in the reloaded document', (beforeReload) => {
    if (performance.timeOrigin === beforeReload) return false
    const launcher = document.querySelector('.chat-launch')
    if (!launcher || launcher.disabled) return false
    if (launcher.getAttribute('aria-expanded') !== 'true') { launcher.click(); return false }
    return true
  }, previousDocument)
  await text('#chart-agent-chat','Fixture spoken reply')
  console.log('Browser PASS: controlled Gemini PCM transport, track release and restored transcript.')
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
  await send('Page.reload')
  await text('main table','$10.00')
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
  await labeledField('Strategy','ema')
  await text('main','Exponential averages')
  await labeledField('Strategy','rsi')
  await text('main','14-period RSI')
  await labeledField('Strategy','macd')
  await text('main','MACD crosses')
  await labeledField('Strategy','openai')
  await text('main','paid model calls')
  await labeledField('Trade instrument','true')
  await text('main','Long options only')
  await wait('automation action spacing', () => {
    const style=getComputedStyle(document.querySelector('.automation-actions'))
    return parseFloat(style.columnGap)>0 && style.flexWrap==='wrap'
  })
  await labeledField('Trade instrument','both')
  await text('main','The AI compares shares and long options')
  await labeledField('Trade instrument','false')
  await labeledField('Risk per entry','aggressive')
  await text('.risk-settings','Risks 1.5% of portfolio equity')
  await labeledField('Risk per entry','balanced')
  await text('.risk-settings','Risks 1% of portfolio equity')
  await labeledField('Strategy','sma')
  await text('.paper-balances .positive-change','%')
  await field('textarea[aria-describedby="ticker-help"]','SPY, msft\nSPY')
  await text('.ticker-editor','2 / 30')
  assert.equal(await evaluate(()=>document.querySelectorAll('.ticker-actions .stock-icon').length),2)
  assert.match(await evaluate(()=>document.querySelector('.return-rate').innerText),/\.\d{2}%$/)
  assert.equal(await evaluate(()=>document.querySelectorAll('.return-rate').length),2)
  await wait('unvalidated gate banner blocks Start automation until acknowledged', () => {
    const banner = document.querySelector('[data-testid="failing-strategy-banner"]')
    const warning = document.querySelector('#start-gate-warning')
    const box = document.querySelector('[data-testid="gate-acknowledge-checkbox"]')
    const startBtn = [...document.querySelectorAll('button')].find(item => item.innerText.trim() === 'Start automation')
    if (!banner || !warning || !box || !startBtn) return false
    if (warning.getAttribute('role') !== 'alert' || warning.contains(box)) return false
    if (!startBtn.disabled || startBtn.getAttribute('aria-describedby') !== 'start-gate-warning') return false
    if (!warning.innerText.includes('SPY') || !warning.innerText.includes('MSFT')) return false
    box.click()
    return true
  })
  await button('Start automation')
  await text('main [role=status]','(AUTO TRADING) · Running')
  await button('Stop automation')
  await text('main [role=status]','Stopped')
  await link('Live chart')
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
  console.log('Browser PASS: Live chart holdings, position P&L, watchlist quote and chart selection.')
  await field('#manual-order input[maxlength="16"]','SPY')
  await button('Show in chart')
  await text('#manual-order','You own 2 shares')
  for(const [kind,side] of [['limit','Buy'],['stop','Sell']]) {
    await labeledField('Order type',kind)
    await labeledField(kind==='limit'?'Limit price (USD)':'Stop price (USD)','45')
    await submitManualOrder(side)
    await text('.pending-order',kind)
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

async function checkChartAgentChat() {
  await button('Toggle chart chat')
  await wait('chat suggestions', () => document.querySelectorAll('.starters button').length >= 2)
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
  await button('Close chat')
  console.log('Browser PASS: rule, first assessment, comparison after refresh, matching choices and probabilities, and New chat isolation.')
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
      hasDistinctOptions: Boolean(options && options.innerText.trim() === 'Options chain'),
      hasBuySellClose: Boolean(buy && sell && close),
    }
  })
  assert.deepEqual(orderControls, {
    hasHoldOrWait: false, sharesIsPrimary: false, hasDistinctOptions: true, hasBuySellClose: true,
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
  console.log('Browser PASS: horizon picker switches scalp (1m), intraday (15m), and swing (1d) with synchronized interval selector.')
}

async function checkRecommendationsAndGate() {
  const seeded = await fixture('seed-scorecards', 'POST')
  assert.equal(seeded.passing_strategy, 'ema_cross')
  assert.equal(seeded.failing_strategy, 'rsi')

  await labeledField('Paper portfolio', 'live')
  await field('textarea[aria-describedby="ticker-help"]', 'SPY')

  // Empty horizon (swing) shows the calm none-pass message.
  await evaluate(() => document.querySelector('[data-testid="horizon-picker"] button[data-horizon="swing"]').click())
  await text('[data-testid="recommendations-none-pass"]', 'No strategy passes the bar for this horizon')
  assert.equal(await evaluate(() => document.querySelectorAll('[data-testid="recommendation-item"]').length), 0)
  assert.equal(await evaluate(() => Boolean(document.querySelector('[data-testid="recommendations-failing"]'))), false)

  // Seeded intraday horizon shows passing green PASSED card and collapsed Failing candidates section.
  await evaluate(() => document.querySelector('[data-testid="horizon-picker"] button[data-horizon="intraday"]').click())
  const recState = await wait('passing green scorecard and collapsed failing section', () => {
    const passItem = document.querySelector('[data-testid="recommendation-item"]')
    const badge = passItem?.querySelector('[data-testid="strategy-scorecard"].passed .scorecard-badge.passed')
    const failingDetails = document.querySelector('[data-testid="recommendations-failing"]')
    const summary = failingDetails?.querySelector('summary')
    if (!passItem || !badge || !failingDetails || !summary) return false
    return {
      text: passItem.innerText,
      badgeText: badge.innerText.trim(),
      badgeBg: getComputedStyle(badge).backgroundColor,
      failingOpen: failingDetails.open,
      failingSummary: summary.innerText,
    }
  })
  assert.match(recState.badgeText, /PASSED/)
  assert.equal(recState.badgeBg, 'rgb(21, 128, 61)')
  assert.ok(recState.text.includes('ema_cross') && recState.text.includes('SPY'), recState.text)
  assert.equal(recState.failingOpen, false)
  assert.ok(recState.failingSummary.includes('Failing candidates (not recommended)'), recState.failingSummary)
  console.log('Browser PASS: seeded recommendations show green PASSED scorecard, collapsed Failing candidates section, and calm none-pass message on empty horizon.')

  // Failing-strategy gate: load failing candidate, assert red banner & blocked Start, toggle confirm with keyboard Space.
  await evaluate(() => document.querySelector('[data-testid="recommendations-failing"] summary').click())
  await wait('load failing candidate', () => {
    const btn = document.querySelector('[data-testid="load-failing-0"]')
    if (!btn || btn.disabled) return false
    btn.click()
    return true
  })
  const bannerState = await wait('red failing-strategy banner blocking Start automation', () => {
    const banner = document.querySelector('[data-testid="failing-strategy-banner"]')
    const checks = [...document.querySelectorAll('[data-testid="failing-strategy-banner"] .gate-failing-checks li')]
    const box = document.querySelector('[data-testid="gate-acknowledge-checkbox"]')
    const startBtn = [...document.querySelectorAll('button')].find(item => item.innerText.trim() === 'Start automation')
    if (!banner || !checks.length || !box || !startBtn) return false
    const style = getComputedStyle(banner)
    return {
      borderLeftColor: style.borderLeftColor,
      backgroundColor: style.backgroundColor,
      checksText: checks.map(el => el.innerText).join(' | '),
      startDisabled: startBtn.disabled,
      describedBy: startBtn.getAttribute('aria-describedby'),
      checked: box.checked,
    }
  })
  assert.equal(bannerState.borderLeftColor, 'rgb(220, 38, 38)')
  assert.equal(bannerState.backgroundColor, 'rgb(254, 242, 242)')
  assert.equal(bannerState.startDisabled, true)
  assert.equal(bannerState.describedBy, 'start-gate-warning')
  assert.equal(bannerState.checked, false)
  assert.ok(bannerState.checksText.includes('Profit factor') || bannerState.checksText.includes('trades'), bannerState.checksText)

  // Keyboard toggle on the confirm checkbox (focus + Space).
  await evaluate(() => {
    const box = document.querySelector('[data-testid="gate-acknowledge-checkbox"]')
    box.focus()
  })
  assert.equal(await evaluate(() => document.activeElement?.getAttribute('data-testid')), 'gate-acknowledge-checkbox')
  await send('Input.dispatchKeyEvent', { type: 'keyDown', key: ' ', code: 'Space', windowsVirtualKeyCode: 32, text: ' ' })
  await send('Input.dispatchKeyEvent', { type: 'keyUp', key: ' ', code: 'Space', windowsVirtualKeyCode: 32 })
  await wait('confirm checkbox checked via keyboard and Start automation enabled', () => {
    const box = document.querySelector('[data-testid="gate-acknowledge-checkbox"]')
    const startBtn = [...document.querySelectorAll('button')].find(item => item.innerText.trim() === 'Start automation')
    return Boolean(box?.checked && startBtn && !startBtn.disabled)
  })
  await button('Start automation')
  await text('main [role=status]', '(AUTO TRADING) · Running')
  const afterFailStart = await fixture('state')
  const failStart = afterFailStart.automation_starts.at(-1)
  assert.equal(failStart.symbol, 'SPY')
  assert.equal(failStart.mode, 'rsi')
  assert.equal(failStart.horizon, 'intraday')
  assert.equal(failStart.interval, '15m')
  assert.equal(failStart.gate_acknowledged, true)
  await button('Stop automation')
  await text('main [role=status]', 'Stopped')

  // Passing strategy starts cleanly without the failing banner.
  await wait('select passing recommendation', () => {
    const btn = document.querySelector('[data-testid="use-recommendation-0"]')
    if (!btn || btn.disabled) return false
    btn.click()
    return true
  })
  await wait('passing strategy selected without failing banner', () => {
    const strategy = document.querySelector('[data-testid="automation-strategy"]')?.value
    const banner = document.querySelector('[data-testid="failing-strategy-banner"]')
    const startBtn = [...document.querySelectorAll('button')].find(item => item.innerText.trim() === 'Start automation')
    return strategy === 'ema' && !banner && Boolean(startBtn && !startBtn.disabled)
  })
  await button('Start automation')
  await text('main [role=status]', '(AUTO TRADING) · Running')
  const afterPassStart = await fixture('state')
  const passStart = afterPassStart.automation_starts.at(-1)
  assert.equal(passStart.symbol, 'SPY')
  assert.equal(passStart.mode, 'ema')
  assert.equal(passStart.horizon, 'intraday')
  assert.equal(passStart.interval, '15m')
  assert.ok(!passStart.gate_acknowledged)
  await button('Stop automation')
  await text('main [role=status]', 'Stopped')
  console.log('Browser PASS: failing strategy shows red gate banner, blocks Start until keyboard-toggled confirm sends gate_acknowledged=true; passing strategy starts without banner.')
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

async function checkAnalyzerFlow() {
  const cfg = await fixture('analyzer-config')
  await fixture('analyzer-mode/normal', 'POST')
  await link('Analyzer')
  await text('h1', 'Trade Analyzer', true)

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
  await wait('Make a paper plan navigates to Automation with AAPL and swing pre-filled and stopped', () =>
    document.querySelector('h1')?.innerText.trim() === 'Paper Trade automation' &&
    document.querySelector('textarea[aria-describedby="ticker-help"]')?.value.trim() === 'AAPL' &&
    document.querySelector('[data-testid="horizon-picker"] button[data-horizon="swing"]')?.getAttribute('aria-pressed') === 'true' &&
    document.querySelector('[data-testid="automation-interval"]')?.value === '1d' &&
    document.querySelector('main [role=status]')?.innerText.includes('Stopped'))
  assert.equal((await fixture('state')).automation_starts.length, startsBeforePlan)

  // 2) Forced gate failure: red GATE FAILED list, verdict never "do", AI overruled badge, no Make a paper plan button.
  await link('Analyzer')
  await text('h1', 'Trade Analyzer', true)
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
  console.log('Browser PASS: Analyzer stock review, Make a paper plan pre-fill without auto-start, red GATE FAILED override (never DO), and option contract table.')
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
  const lists = await (await fetch(base + '/api/profiles/' + account.id + '/watchlists')).json()
  assert.deepEqual(lists.find(list => list.name === 'Getting started').rows.map(row => row.symbol), ['NVDA', 'MSFT'])
  await link('Analyzer')
  await wait('Analyzer preselects the account horizon', () =>
    document.querySelector('[data-testid="horizon-picker"] button[data-horizon="swing"]')?.getAttribute('aria-pressed') === 'true')
  await link('Paper Trade automation')
  await wait('Automation preselects swing (1d) without starting', () =>
    document.querySelector('[data-testid="horizon-picker"] button[data-horizon="swing"]')?.getAttribute('aria-pressed') === 'true' &&
    document.querySelector('[data-testid="automation-interval"]')?.value === '1d' &&
    document.querySelector('main [role=status]')?.innerText.includes('Stopped'))
  assert.equal((await fixture('state')).automation_starts.length, startsBefore, 'onboarding must never start automation')

  await link('User accounts')
  await text('[data-testid="account-security"]', 'smoke.trader')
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
