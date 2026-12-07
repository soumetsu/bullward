import assert from 'node:assert/strict'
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
  await field('#candle-time', '2026-11-09T14:32:00Z')
  const form = '[aria-labelledby="indicator-heading"] form:nth-of-type(2)'
  for (const [kind, value, length] of [
    ['ema', '65.00', 2], ['rsi', '0.00', 2], ['vwap', '65.00 · partial session', null], ['macd', 'Unavailable', null],
  ]) {
    await field(form + ' select', kind)
    if (length) await field(form + ' input[type=number]', String(length))
    else assert.equal(await evaluate(selector => !!document.querySelector(selector), form + ' input[type=number]'), false)
    const name = 'Smoke ' + kind.toUpperCase()
    await field(form + ' input[maxlength]', name)
    await button('Add indicator')
    await indicator(value, kind === 'macd' ? name + ' · MACD' : name)
    await text('.indicator-legend', name)
  }
  await indicator('Unavailable', 'Smoke MACD · Signal')
  await indicator('Unavailable', 'Smoke MACD · Histogram')
  await text('.indicator-guidance', '3 of 34 closed')
  assert.equal(await evaluate(() => document.querySelector('.chart-canvas').style.getPropertyValue('--oscillator-height')), '200px')
  await evaluate(() => document.querySelector('.chart-indicators summary').click())
  await button('RSI')
  await wait('RSI pane hidden', () =>
    document.querySelector('.chart-canvas').style.getPropertyValue('--oscillator-height') === '100px')
  await button('RSI')
  await wait('RSI pane restored', () =>
    document.querySelector('.chart-canvas').style.getPropertyValue('--oscillator-height') === '200px')
  await send('Page.navigate', { url: base + '/?source=replay' })
  await text('.saved-indicators', 'Smoke VWAP')
  await field(form + ' select', 'vwap')
  await field('#timeframe', '1d')
  await text('.indicator-guidance', 'Session VWAP is unavailable on daily candles.')
  await text('.saved-indicators', 'Session VWAP is unavailable on daily candles.')
  await field('#timeframe', '5m')
  await text('.indicator-guidance', 'Your 5m chart fits')
  assert.equal(await evaluate(() => document.querySelector('#timeframe').value), '5m')
  console.log('Browser PASS: EMA, RSI and VWAP match replay fixture values; MACD warm-up and panes, saved configurations and interval guidance verified.')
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
  await field('input[maxlength="64"]', 'Smoke SMA')
  await button('Add indicator')
  await indicator('87.50')
  await button('Edit window for Smoke SMA')
  await field('[aria-labelledby="indicator-heading"] form:nth-of-type(2) input[type="number"]', '3')
  await button('Save window')
  await text('.saved-indicators', '3 candles')
  await indicator('78.33')
  console.log('Browser PASS: saved SMA changed from 87.50 (2 closes) to 78.33 (3 closes).')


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
    if (!target) return false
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
  await field('[aria-labelledby="paper-heading"] input[type="number"]', '2')
  await button('Buy')
  await text('[aria-labelledby="paper-heading"] [role="status"]', 'pending')
  assert.ok(Number.isSafeInteger((await fixture('portfolio-price/fill', 'POST')).row_id))
  await text('[data-testid="paper-shares"]', '2', true)
  await text('[data-testid="paper-cash"]', '$950.00', true)
  await text('[aria-label="Positions"]', 'AAPL')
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
  await text('[data-testid="paper-shares"]', '0', true)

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
  await text('[data-testid="paper-shares"]', '2', true)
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
  await button('Hide settings')
  await wait('hidden editor with chart intact', () =>
    !document.querySelector('#indicator-editor').getClientRects().length && !!document.querySelector('.chart-panel canvas'))
  await button('Show settings')
  await labeledField('Start date (UTC)', '2026-11-09')
  await labeledField('Through date (UTC)', '2026-11-09')
  await button('Play')
  await text('.replay-progress dd', 'T14:')
  await link('Dashboard')
  await text('.overview', 'Paper portfolios')
  await wait('dashboard without chart', () => !document.querySelector('.chart-panel, .replay-controls'))
  await link('Technical')
  await text('.overview', 'Yahoo Finance (archive)')
  await text('.overview', 'Webull OpenAPI')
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
  await button('Buy')
  await text('[data-testid="paper-shares"]', '1', true)
  await text('[data-testid="paper-cash"]', '$890.00', true)
  await text('.replay-progress dd', 'T14:43:05')
  await button('Close position')
  await text('[data-testid="paper-shares"]', '0', true)
  await button('Restart replay')
  await text('.replay-progress dd', 'T14:30:05')
  await button('Buy')
  await text('[data-testid="paper-cash"]', '$920.00', true)
  await text('.replay-progress dd', 'T14:30:05')
  await labeledField('Execution', 'next')
  await button('Close position')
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
  await wait('all sessions by default', () => document.querySelector('.market-session select')?.value === 'ALL')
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
    await field('.market-session select', session)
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
  await button('Show more candles')
  await wait('100 recent candles in picker and table', () =>
    document.querySelector('#candle-time')?.options.length === 100 &&
    document.querySelectorAll('#candle-data tbody tr').length === 100)
  await button('Older candles')
  await text('.candle-pages', 'Page 2 of 20')
  const older = await evaluate(() => document.querySelector('#candle-data tbody .time-button').innerText)
  await button('Newer candles')
  await text('.candle-pages', 'Page 1 of 20')
  assert.notEqual(await evaluate(() => document.querySelector('#candle-data tbody .time-button').innerText), older)
  await button('Show fewer candles')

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
  console.log('Browser PASS: paged inspector and table, wheel zoom and drag on 1,972 candles.')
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
  if (new URL(base).searchParams.has('vetoed')) await checkDiscussion()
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
  await button('Ask about chart')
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
  assert.equal((await fetch(base + '/api/chart-exercise', { method: 'POST' })).status, 404)
  assert.ok(Array.isArray((await (await fetch(base + '/api/history')).json()).candles))
  await checkTimeControls()
  await checkIndicatorGuidance()
  await checkPlaybackAndBacktest()
  await checkProfilesAndPortfolios()
  assert.equal(await fixture('chart-bars', 'POST'), 20)
  await checkWebullChart()
  await checkLongChart()
}
