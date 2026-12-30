import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  DEFAULT_SESSION,
  DEFAULT_SYMBOL,
  LIVE_NAV_ITEMS,
  MARKET_NAV_ITEMS,
  MULTI_ASSET_VIEWS,
  PRIMARY_NAV_ITEMS,
  SETTINGS_NAV_ITEMS,
  chartHref,
  isHashOnlyNavigation,
  isValidSymbol,
  liveSocketUrl,
  normalizeSession,
  normalizeSymbol,
  parseRoute,
  popoutHref,
  routeHref,
  withSymbolHref,
  readPopoutSnapshot,
  switchHref,
  viewEnvironment,
} from './routes.js'

test('parseRoute resolves root and every supported workstation view', () => {
  const home = parseRoute('http://127.0.0.1:5175/')
  assert.deepEqual(home, {
    view: 'dashboard',
    env: 'paper',
    rawSource: null,
    sandbox: false,
    symbol: DEFAULT_SYMBOL,
    session: DEFAULT_SESSION,
    popout: null,
    list: '',
    decision: '',
    invalid: false,
    invalidReason: null,
    symbolNotice: '',
  })

  for (const view of ['dashboard', 'live', 'automation', 'guided', 'performance', 'watchlists', 'replay', 'backtest', 'lab', 'crypto', 'events', 'futures', 'forex', 'fixed-income', 'analyzer', 'voice', 'technical', 'paper', 'profile']) {
    const parsed = parseRoute(`http://127.0.0.1:5175/?source=${view}`)
    assert.equal(parsed.view, view)
    assert.equal(parsed.invalid, false)
    assert.equal(parsed.invalidReason, null)
  }

  assert.equal(parseRoute('http://127.0.0.1:5175/?source=').view, 'dashboard')
  assert.equal(parseRoute('http://127.0.0.1:5175/?source=').invalid, false)
  assert.equal(parseRoute('http://127.0.0.1:5175/?source=LIVE').view, 'live')
  assert.equal(parseRoute('http://127.0.0.1:5175/index.html?source=paper').view, 'paper')
})

test('parseRoute preserves live feed, session, symbol, voice decision, and valid popouts', () => {
  const livePaper = parseRoute('http://127.0.0.1:5175/?source=live&feed=paper&session=rth&symbol=msft&panel=chart')
  assert.deepEqual(livePaper, {
    view: 'live',
    env: 'paper',
    rawSource: 'live',
    sandbox: true,
    symbol: 'MSFT',
    session: 'RTH',
    popout: 'chart',
    list: '',
    decision: '',
    invalid: false,
    invalidReason: null,
    symbolNotice: '',
  })

  const replayPopout = parseRoute('http://127.0.0.1:5175/?source=replay&panel=inspector&feed=paper')
  assert.equal(replayPopout.view, 'replay')
  assert.equal(replayPopout.sandbox, false)
  assert.equal(replayPopout.popout, 'inspector')

  const voice = parseRoute('http://127.0.0.1:5175/?source=voice&decision=abc-123&vetoed=def-456')
  assert.equal(voice.view, 'voice')
  assert.equal(voice.decision, 'abc-123')
  assert.equal(voice.invalid, false)
})

test('parseRoute handles unknown sources, unknown paths, and invalid query values gracefully', () => {
  const unknownSource = parseRoute('http://127.0.0.1:5175/?source=bogus&panel=chart')
  assert.equal(unknownSource.view, 'dashboard')
  assert.equal(unknownSource.invalid, true)
  assert.match(unknownSource.invalidReason, /bogus/)
  assert.equal(unknownSource.popout, null)

  const unknownPath = parseRoute('http://127.0.0.1:5175/not-a-route?source=live')
  assert.equal(unknownPath.view, 'dashboard')
  assert.equal(unknownPath.invalid, true)
  assert.match(unknownPath.invalidReason, /\/not-a-route/)
  assert.equal(unknownPath.popout, null)

  const badParams = parseRoute('http://127.0.0.1:5175/?source=live&symbol=AAPL%20MSFT&session=NOPE&feed=other&panel=invalid')
  assert.equal(badParams.view, 'live')
  assert.equal(badParams.invalid, false)
  assert.equal(badParams.symbol, DEFAULT_SYMBOL)
  assert.match(badParams.symbolNotice, /AAPL MSFT.*not a supported.*Showing SPY/)
  assert.equal(badParams.session, 'ALL')
  assert.equal(badParams.sandbox, false)
  assert.equal(badParams.popout, null)

  const dashboardPanel = parseRoute('http://127.0.0.1:5175/?source=dashboard&panel=chart')
  assert.equal(dashboardPanel.view, 'dashboard')
  assert.equal(dashboardPanel.popout, null)
  assert.equal(dashboardPanel.invalid, false)

  const malformed = parseRoute('http://[::1')
  assert.equal(malformed.view, 'dashboard')
  assert.equal(malformed.invalid, true)
})

test('routeHref and chartHref build canonical query URLs', () => {
  assert.equal(routeHref('dashboard'), '/')
  assert.equal(routeHref('live'), '/?source=live')
  assert.equal(routeHref('paper'), '/?source=paper')
  assert.equal(routeHref('profile'), '/?source=profile')
  assert.equal(routeHref('signup'), '/?source=signup')
  assert.equal(parseRoute('/?source=onboarding').view, 'onboarding')
  assert.equal(parseRoute('/?source=SignIn').view, 'signin')
  assert.equal(routeHref('automation', { symbol: 'nvda' }), '/?source=automation&symbol=NVDA')
  assert.equal(
    routeHref('automation', { symbol: 'aapl', horizon: 'swing', interval: '1d', riskPct: 0.01 }),
    '/?source=automation&symbol=AAPL&horizon=swing&interval=1d&risk_pct=0.01',
  )
  assert.equal(routeHref('automation', { symbol: 'BAD TICKER', horizon: 'bogus', interval: '99m', riskPct: 2 }), '/?source=automation')
  assert.equal(routeHref('analyzer'), '/?source=analyzer')
  assert.equal(routeHref('analyzer', { symbol: 'nvda' }), '/?source=analyzer&symbol=NVDA')
  // An unsupported watchlist symbol is passed on so the Analyzer can say so instead of opening SPY (Z33).
  assert.equal(routeHref('analyzer', { symbol: 'BRK/B' }), '/?source=analyzer&symbol=BRK%2FB')
  for (const raw of ['BRK/B', '$SPX']) {
    const { symbolNotice } = parseRoute(routeHref('analyzer', { symbol: raw }))
    assert.ok(symbolNotice.includes(raw))
    assert.doesNotMatch(symbolNotice, /Showing SPY/)
  }
  assert.equal(parseRoute(routeHref('analyzer', { symbol: 'BRK.B' })).symbolNotice, '')
  assert.equal(parseRoute('http://127.0.0.1:5175/?source=analyzer&symbol=nvda').symbol, 'NVDA')
  assert.equal(routeHref('voice', { decision: '1111-2222' }), '/?source=voice&decision=1111-2222')
  assert.equal(routeHref('unknown'), '/')

  assert.equal(chartHref({ symbol: 'AAPL' }), '/?source=live&symbol=AAPL')
  assert.equal(chartHref({ symbol: 'AAPL', paperFeed: true }), '/?source=live&symbol=AAPL&feed=paper')
  assert.equal(chartHref({ symbol: 'AAPL', regular: true }), '/?source=live&symbol=AAPL&session=RTH')
  assert.equal(chartHref({ symbol: 'BRK.B', session: 'PRE' }), '/?source=live&symbol=BRK.B&session=PRE')

  assert.equal(routeHref('guided'), '/?source=guided')
  assert.equal(viewEnvironment('guided'), 'paper')
  assert.equal(viewEnvironment('performance'), 'paper')
  assert.equal(routeHref('performance', { run: '0E1F2A3B-4C5D-4E6F-8A9B-0C1D2E3F4A5B' }), '/?source=performance&run=0E1F2A3B-4C5D-4E6F-8A9B-0C1D2E3F4A5B')
  assert.equal(routeHref('performance', { run: '../etc' }), '/?source=performance', 'only a run id becomes a link parameter')
  assert.deepEqual(
    PRIMARY_NAV_ITEMS.map((item) => [item.label, item.href]),
    [
      ['Dashboard', '/'],
      ['Chart', '/?source=live'],
      ['Paper Trade automation', '/?source=automation'],
      ['Guided Investing', '/?source=guided'],
      ['Performance', '/?source=performance'],
      ['Watchlists', '/?source=watchlists'],
      ['Analyzer', '/?source=analyzer'],
      ['Technical', '/?source=technical'],
    ],
  )
  assert.deepEqual(
    SETTINGS_NAV_ITEMS.map((item) => [item.label, item.href]),
    [
      ['Automation Lab', '/?source=lab'],
      ['Replay', '/?source=replay'],
      ['Backtest', '/?source=backtest'],
      ['Chat & voice', '/?source=voice'],
    ],
  )
  assert.deepEqual(
    MARKET_NAV_ITEMS.map((item) => item.view),
    ['live', 'crypto', 'events', 'futures', 'forex', 'fixed-income'],
  )
  for (const view of ['lab', ...MULTI_ASSET_VIEWS]) {
    assert.equal(viewEnvironment(view), 'paper')
    assert.equal(switchHref(`http://h/?source=${view}`, 'live'), '/?source=accounts&env=live')
  }
})

test('popoutHref, withSymbolHref, and liveSocketUrl preserve expected query parameters', () => {
  const livePop = popoutHref('http://127.0.0.1:5175/?source=live&feed=paper', {
    replay: false,
    panel: 'chart',
    session: 'PRE',
    symbol: 'msft',
    sandbox: true,
  })
  assert.equal(livePop, 'http://127.0.0.1:5175/?source=live&feed=paper&session=PRE&symbol=MSFT&panel=chart')

  const replayPop = popoutHref('http://127.0.0.1:5175/?source=replay&symbol=AAPL', {
    replay: true,
    panel: 'inspector',
  })
  assert.equal(replayPop, 'http://127.0.0.1:5175/?source=replay&panel=inspector')

  assert.equal(popoutHref('http://127.0.0.1:5175/?source=live', { panel: 'bogus' }), null)

  assert.equal(
    withSymbolHref('http://127.0.0.1:5175/?source=live&feed=paper&session=RTH', 'nvda'),
    'http://127.0.0.1:5175/?source=live&feed=paper&session=RTH&symbol=NVDA',
  )
  assert.equal(withSymbolHref('http://127.0.0.1:5175/?source=live', 'INVALID TICKER'), null)

  assert.equal(
    liveSocketUrl('https://workstation.local/?source=live', {
      symbol: 'msft',
      interval: '5m',
      session: 'RTH',
      refresh: 3,
      sandbox: true,
    }),
    'wss://workstation.local/api/candles/live?symbol=MSFT&interval=5m&session=RTH&refresh=3&paper=true',
  )
})

test('symbol and session validation helpers reject malformed values', () => {
  assert.equal(isValidSymbol('AAPL'), true)
  assert.equal(isValidSymbol('brk.b'), true)
  assert.equal(isValidSymbol('AAPL MSFT'), false)
  assert.equal(isValidSymbol('123'), false)
  assert.equal(normalizeSymbol(' msft '), 'MSFT')
  assert.equal(normalizeSymbol('bad!'), DEFAULT_SYMBOL)
  assert.equal(DEFAULT_SYMBOL, 'SPY')
  assert.equal(normalizeSession('ath'), 'ATH')
  assert.equal(normalizeSession('invalid'), 'ALL')
})

test('isHashOnlyNavigation distinguishes anchor jumps from query or path changes', () => {
  assert.equal(
    isHashOnlyNavigation('http://127.0.0.1:5175/?source=live&symbol=AAPL', 'http://127.0.0.1:5175/?source=live&symbol=AAPL#manual-order'),
    true,
  )
  assert.equal(
    isHashOnlyNavigation('http://127.0.0.1:5175/?source=live&symbol=MSFT#manual-order', 'http://127.0.0.1:5175/?source=live&symbol=MSFT'),
    true,
  )
  assert.equal(
    isHashOnlyNavigation('http://127.0.0.1:5175/?source=live&symbol=AAPL', 'http://127.0.0.1:5175/?source=live&symbol=MSFT'),
    false,
  )
  assert.equal(
    isHashOnlyNavigation('http://127.0.0.1:5175/?source=live&session=RTH', 'http://127.0.0.1:5175/?source=live&session=PRE'),
    false,
  )
  assert.equal(
    isHashOnlyNavigation('http://127.0.0.1:5175/', 'http://127.0.0.1:5175/other'),
    false,
  )
})

test('panel pop-outs are valid only on the view that owns them', () => {
  assert.equal(parseRoute('http://127.0.0.1:5175/?source=live&symbol=AAPL&panel=order').popout, 'order')
  for (const panel of ['setup', 'decisions', 'positions']) {
    assert.equal(parseRoute(`http://127.0.0.1:5175/?source=automation&panel=${panel}`).popout, panel)
    assert.equal(parseRoute(`http://127.0.0.1:5175/?source=live&panel=${panel}`).popout, null)
  }
  assert.equal(parseRoute('http://127.0.0.1:5175/?source=replay&panel=order').popout, null)
  assert.equal(parseRoute('http://127.0.0.1:5175/?source=automation&panel=chart').popout, null)
  assert.equal(routeHref('automation', { panel: 'decisions' }), '/?source=automation&panel=decisions')
  assert.equal(routeHref('automation', { panel: 'order' }), '/?source=automation')
  assert.equal(routeHref('live', { symbol: 'msft', panel: 'order' }), '/?source=live&symbol=MSFT&panel=order')
  assert.equal(popoutHref('http://127.0.0.1:5175/?source=replay', { replay: true, panel: 'order' }), null)
})

test('valid or missing tickers raise no symbol notice', () => {
  assert.equal(parseRoute('http://127.0.0.1:5175/?source=live&symbol=brk.b').symbolNotice, '')
  assert.equal(parseRoute('http://127.0.0.1:5175/?source=live').symbolNotice, '')
  assert.equal(parseRoute('http://127.0.0.1:5175/?source=live&symbol=').symbolNotice, '')
  assert.match(parseRoute('http://127.0.0.1:5175/?source=live&symbol=%2FES').symbolNotice, /“\/ES”/)
})

test('readPopoutSnapshot prefers the opener, then local storage, and survives bad data', () => {
  const storage = (value) => ({ getItem: () => value })
  const fresh = { range: '1d', rows: [1] }
  assert.deepEqual(readPopoutSnapshot({ opener: { sessionStorage: storage(JSON.stringify(fresh)) }, sessionStorage: storage('{"range":"old"}') }), fresh)
  assert.deepEqual(readPopoutSnapshot({ opener: null, sessionStorage: storage('{"range":"own"}') }), { range: 'own' })
  const crossOrigin = { get sessionStorage() { throw new Error('SecurityError') } }
  assert.deepEqual(readPopoutSnapshot({ opener: crossOrigin, sessionStorage: storage('{"range":"own"}') }), { range: 'own' })
  assert.deepEqual(readPopoutSnapshot({ opener: null, sessionStorage: storage('{not json') }), {})
  assert.deepEqual(readPopoutSnapshot({ opener: null, sessionStorage: storage('[1,2]') }), {})
  assert.deepEqual(readPopoutSnapshot(null), {})
})

test('each environment keeps its own pop-out snapshot', () => {
  const saved = { 'invest-popout': '{"range":"paper"}', 'invest-popout-live': '{"range":"live"}' }
  const win = { opener: { sessionStorage: { getItem: key => saved[key] ?? null } }, sessionStorage: null }
  assert.deepEqual(readPopoutSnapshot(win), { range: 'paper' })
  assert.deepEqual(readPopoutSnapshot(win, 'live'), { range: 'live' })
  delete saved['invest-popout-live']
  assert.deepEqual(readPopoutSnapshot(win, 'live'), {})
})

test('LIVE links carry the environment and paper links do not', () => {
  assert.equal(routeHref('accounts', { env: 'live' }), '/?source=accounts&env=live')
  assert.equal(routeHref('dashboard', { env: 'live' }), '/?env=live')
  assert.equal(chartHref({ symbol: 'aapl', env: 'live' }), '/?source=live&symbol=AAPL&env=live')
  assert.equal(chartHref({ symbol: 'aapl', env: 'live', paperFeed: true }), '/?source=live&symbol=AAPL&env=live')
  assert.equal(chartHref({ symbol: 'aapl' }), '/?source=live&symbol=AAPL')
  assert.deepEqual(LIVE_NAV_ITEMS.map(item => [item.label, item.href]), [
    ['Accounts', '/?source=accounts&env=live'],
    ['Live Automation', '/?source=live-automation&env=live'],
    ['Chart', '/?source=live&env=live'],
    ['Watchlists', '/?source=watchlists&env=live'],
    ['Analyzer', '/?source=analyzer&env=live'],
  ])
})

test('LIVE opens on Accounts and never on a paper feed or the paper order ticket', () => {
  assert.equal(parseRoute('/?env=live').view, 'accounts')
  assert.equal(parseRoute('/?source=dashboard&env=live').view, 'accounts')
  assert.equal(parseRoute('/?source=accounts&env=live').env, 'live')
  const unknown = parseRoute('/?source=bogus&env=live')
  assert.equal(unknown.view, 'accounts')
  assert.match(unknown.invalidReason, /Showing Accounts/)
  assert.equal(parseRoute('/?source=live&feed=paper&env=live').sandbox, false)
  assert.equal(parseRoute('/?source=live&panel=order&env=live').popout, null)
  assert.equal(parseRoute('/?source=live&panel=chart&env=live').popout, 'chart')
  assert.equal(parseRoute('/?source=automation&panel=blotter&env=live').popout, null)
})

test('each page knows the environment it belongs to', () => {
  for (const view of ['dashboard', 'automation', 'replay', 'backtest', 'paper', 'technical', 'voice']) assert.equal(viewEnvironment(view), 'paper')
  for (const view of ['accounts', 'live-automation']) assert.equal(viewEnvironment(view), 'live')
  for (const view of ['live', 'watchlists', 'analyzer', 'profile', 'signin', 'signup', 'onboarding']) assert.equal(viewEnvironment(view), null)
})

test('switching keeps shared pages and otherwise opens the home of the environment', () => {
  assert.equal(switchHref('http://h/?source=live&symbol=NVDA&session=RTH&feed=paper', 'live'), '/?source=live&symbol=NVDA&session=RTH&env=live')
  assert.equal(switchHref('http://h/?source=live&symbol=NVDA&env=live', 'paper'), '/?source=live&symbol=NVDA')
  assert.equal(switchHref('http://h/?source=analyzer&symbol=NVDA', 'live'), '/?source=analyzer&symbol=NVDA&env=live')
  assert.equal(switchHref('http://h/?source=watchlists', 'live'), '/?source=watchlists&env=live')
  assert.equal(switchHref('http://h/', 'live'), '/?source=accounts&env=live')
  assert.equal(switchHref('http://h/?source=automation&symbol=SPY', 'live'), '/?source=accounts&env=live')
  assert.equal(switchHref('http://h/?source=accounts&env=live', 'paper'), '/')
  assert.equal(switchHref('http://h/?source=live-automation&env=live', 'paper'), '/')
  assert.equal(switchHref('http://h/?source=live-automation', 'live'), '/?source=live-automation&env=live')
  // The "Paper only" note opens the same page in PAPER.
  assert.equal(switchHref('http://h/?source=automation&env=live', 'paper'), '/?source=automation')
})

test('the paper order pop-out has no LIVE address', () => {
  assert.equal(popoutHref('http://h/?source=live&env=live', { panel: 'order', symbol: 'SPY' }), null)
  assert.equal(parseRoute('http://h/?source=live&panel=order&env=live').popout, null)
  assert.doesNotMatch(routeHref('live', { panel: 'order', env: 'live' }), /panel/)
  assert.equal(parseRoute(popoutHref('http://h/?source=live', { panel: 'order', symbol: 'SPY' })).popout, 'order')
})

test('pop-outs carry the environment in their URL', () => {
  const live = popoutHref('http://h/?source=live&env=live', { panel: 'chart', symbol: 'SPY', session: 'ALL' })
  assert.equal(parseRoute(live).env, 'live')
  assert.equal(parseRoute(live).popout, 'chart')
  assert.equal(parseRoute(popoutHref('http://h/?source=live', { panel: 'chart' })).env, 'paper')
  assert.equal(parseRoute(withSymbolHref('http://h/?source=live&env=live', 'NVDA')).env, 'live')
})
