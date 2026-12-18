import assert from 'node:assert/strict'
import test from 'node:test'
import {
  ALL_PORTFOLIOS, accountKind, aggregatePositions, analyzerHorizon, authErrorField, automationHorizon,
  dashboardSymbols, defaultPreferences, normalizePreferences, parseTickers, passwordStrength, portfolioTotals,
  preferenceSummary, preferencesPayload, readPositionsScope, resolveActiveProfile, sortPositionRows,
  switcherOptions, toggleChoice, validateSignIn, validateSignUp, writePositionsScope,
} from './accounts.js'

function memoryStorage() {
  const map = new Map()
  return { getItem: key => map.get(key) ?? null, setItem: (key, value) => map.set(key, String(value)) }
}

test('password strength mirrors the backend rule: 10+ characters and three character groups', () => {
  assert.equal(passwordStrength('').score, 0)
  assert.equal(passwordStrength('short').valid, false)
  assert.equal(passwordStrength('alllowercase').valid, false)
  assert.match(passwordStrength('alllowercase').hints.join(), /three of/)
  const ok = passwordStrength('Rudder!lake')
  assert.equal(ok.valid, true)
  assert.equal(ok.label, 'Acceptable')
  assert.equal(passwordStrength('Rudder!lake7').label, 'Strong')
  assert.equal(passwordStrength('Rudder!Lake7-Harbor').label, 'Very strong')
})

test('sign-up validation returns specific inline errors per field', () => {
  const errors = validateSignUp({ displayName: ' ', login: 'a b', password: 'short', confirm: 'nope' })
  assert.deepEqual(Object.keys(errors).sort(), ['confirm', 'displayName', 'login', 'password'])
  assert.match(errors.password, /more characters/)
  assert.equal(errors.confirm, 'Passwords do not match.')
  assert.deepEqual(validateSignUp({ displayName: 'Morgan', login: 'Morgan@Example.test', password: 'Rudder!Lake7', confirm: 'Rudder!Lake7' }), {})
  assert.deepEqual(Object.keys(validateSignIn({})).sort(), ['login', 'password'])
})

test('backend auth errors map to the right field', () => {
  assert.equal(authErrorField({ status: 409, message: 'That username or email is already in use.' }), 'login')
  assert.equal(authErrorField({ status: 401, message: 'Username/email or password is incorrect.' }), 'form')
  assert.equal(authErrorField({ status: 429, message: 'Too many sign-in attempts.' }), 'form')
  assert.equal(authErrorField({ status: 422, message: 'Password must be at least 10 characters.' }), 'password')
})

test('preferences normalize unknown values, keep default horizon inside selected horizons and clamp risk', () => {
  const clean = normalizePreferences({
    goals: ['growth', 'bogus', 'growth'], horizons: ['swing', 'long_term'], default_horizon: 'scalp',
    brokerages: ['none', 'webull'], default_risk_percent: 99, preferred_tickers: 'spy, qqq;  SPY bad$',
    experience: { stocks: 'advanced', options: 'guru' }, ai_assistance: 'everything',
  })
  assert.deepEqual(clean.goals, ['growth'])
  assert.equal(clean.default_horizon, 'swing')
  assert.deepEqual(clean.brokerages, ['webull'])
  assert.equal(clean.default_risk_percent, 5)
  assert.deepEqual(clean.preferred_tickers, ['SPY', 'QQQ'])
  assert.deepEqual(clean.experience, { stocks: 'advanced', options: 'none', algorithmic: 'none' })
  assert.equal(clean.ai_assistance, 'suggestions')
  assert.equal(normalizePreferences(null).version, 1)
  assert.equal(preferencesPayload({ ...defaultPreferences(), completed: true }).completed, true)
  assert.equal(preferenceSummary(clean).find(([key]) => key === 'Tickers')[1], 'SPY, QQQ')
})

test('toggleChoice treats "none" as exclusive', () => {
  assert.deepEqual(toggleChoice(['webull'], 'none', { exclusive: ['none'] }), ['none'])
  assert.deepEqual(toggleChoice(['none'], 'schwab', { exclusive: ['none'] }), ['schwab'])
  assert.deepEqual(toggleChoice(['schwab'], 'schwab'), [])
  assert.deepEqual(parseTickers(['aapl', 'msft aapl']), ['AAPL', 'MSFT'])
})

test('preference uses stay light: only completed answers apply and long-term maps to swing for automation', () => {
  const prefs = { ...defaultPreferences(), completed: true, default_horizon: 'long_term', preferred_tickers: ['NVDA'] }
  assert.equal(automationHorizon(prefs), 'swing')
  assert.equal(analyzerHorizon(prefs), 'long_term')
  assert.deepEqual(dashboardSymbols(prefs), ['NVDA'])
  assert.equal(automationHorizon({ ...prefs, completed: false }), null)
  assert.equal(dashboardSymbols({ ...prefs, dashboard_markets: false }), null)
})

const books = [
  { id: 'live', name: 'Default', symbol: '◆', value: '1000', day_change: '0', day_change_percent: 0,
    position_details: [{ symbol: 'SPY', shares: 2, basis: '900', value: '1000', gain: '100', price: '500' },
      { symbol: 'QQQ', shares: 0, basis: '0', value: '0', gain: '0' }] },
  { id: 'wb', name: 'Webull', symbol: 'W', webull: true, value: '2000', day_change: '100', day_change_percent: 5.263,
    position_details: [{ symbol: 'NVDA', shares: 3, basis: '600', value: '540', gain: '-60' },
      { symbol: 'SPY 261218C00500000', shares: 1, basis: '200', value: null, gain: null, instrument: 'OPTION' }] },
]

test('switcher shows account type, symbol, name, value and daily %, with All portfolios first', () => {
  assert.deepEqual(accountKind(books[1]), { id: 'webull_paper', label: 'Webull paper', short: 'WB PAPER' })
  const options = switcherOptions(books, { includeAll: true })
  assert.equal(options[0].value, ALL_PORTFOLIOS)
  assert.match(options[0].text, /^All portfolios · 2 · \$3,000\.00 · \+3\.45%$/)
  assert.match(options[1].text, /^◆ Default · \$1,000\.00 · 0\.00% · Local paper$/)
  assert.equal(switcherOptions(books).length, 2)
  assert.equal(portfolioTotals([]).day_change_percent, null)
})

test('All portfolios aggregation keeps each row\'s portfolio and totals market value and open P&L', () => {
  const { rows, totals } = aggregatePositions(books)
  assert.equal(rows.length, 3)
  assert.deepEqual(rows.map(row => row.portfolioId), ['live', 'wb', 'wb'])
  const option = rows.find(row => row.isOption)
  assert.equal(option.priced, false)
  assert.equal(option.marketValue, 200)
  assert.equal(totals.marketValue, 1740)
  assert.equal(totals.basis, 1700)
  assert.equal(totals.gain, 40)
  assert.equal(totals.portfolios, 2)
  assert.deepEqual(sortPositionRows(rows, { key: 'gain', dir: 'desc' }).map(row => row.symbol)[0], 'SPY')
  assert.deepEqual(sortPositionRows(rows, { key: 'portfolioName', dir: 'asc' }).map(row => row.portfolioName),
    ['Default', 'Webull', 'Webull'])
  assert.equal(sortPositionRows(rows, { key: 'gain', dir: 'asc' }).at(-1).gain, null)
})

test('positions scope persists per profile', () => {
  const storage = memoryStorage()
  assert.equal(readPositionsScope('p1', storage), 'current')
  writePositionsScope('p1', ALL_PORTFOLIOS, storage)
  assert.equal(readPositionsScope('p1', storage), ALL_PORTFOLIOS)
  assert.equal(readPositionsScope('p2', storage), 'current')
})

test('active profile resolution keeps passwordless profiles usable and gates protected ones', () => {
  const profiles = [{ id: 'd', has_credentials: false }, { id: 'a', has_credentials: true }, { id: 'b', has_credentials: true }]
  assert.deepEqual(resolveActiveProfile({ profiles, defaultId: 'd' }), { profileId: 'd', needsSignIn: false })
  assert.deepEqual(resolveActiveProfile({ profiles, storedId: 'a', defaultId: 'd' }), { profileId: 'a', needsSignIn: true })
  assert.deepEqual(resolveActiveProfile({ profiles, storedId: 'a', account: { id: 'a' } }), { profileId: 'a', needsSignIn: false })
  assert.deepEqual(resolveActiveProfile({ profiles, account: { id: 'b' }, defaultId: 'd' }), { profileId: 'b', needsSignIn: false })
  assert.deepEqual(resolveActiveProfile({ profiles, storedId: 'gone', defaultId: 'd' }), { profileId: 'd', needsSignIn: false })
})
