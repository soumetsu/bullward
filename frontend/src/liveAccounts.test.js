import assert from 'node:assert/strict'
import { readFileSync, readdirSync } from 'node:fs'
import test from 'node:test'
import { responseErrorMessage } from './api.js'
import {
  accountState, accountTypeText, archiveNeedsName, barStatus, claimBody, connectBlock, executionSummary, loginProblem, loginSummary, amountError, asOfText, brokerAccountPath, connectionState, liveAccountPath, moneyText, occSymbol, pickAccount,
  priceText, quantityText, signedMoneyText, sourceLabel, splitOrders, tone, totalText, hasAmount,
} from './liveAccounts.js'

const ID = 'lv_' + '1'.repeat(32)
const PRINT = 'f'.repeat(64)

test('a missing amount is never shown as zero, and a stated zero is', () => {
  for (const missing of [null, undefined, '', 'n/a', NaN]) {
    assert.equal(moneyText(missing), '—')
    assert.equal(priceText(missing), '—')
    assert.equal(quantityText(missing), '—')
    assert.equal(signedMoneyText(missing), '—')
    assert.equal(moneyText(missing, 'Unavailable'), 'Unavailable')
  }
  assert.equal(moneyText('0'), '$0.00')
  assert.equal(moneyText('0.00'), '$0.00')
  assert.equal(quantityText('0'), '0')
  assert.equal(signedMoneyText('0'), '$0.00')
  assert.equal(moneyText('1234.5'), '$1,234.50')
  assert.equal(moneyText('-20'), '-$20.00')
  assert.equal(signedMoneyText('20'), '+$20.00')
  assert.equal(priceText('0.0125'), '$0.0125')
})

test('quantities keep every digit the server sent', () => {
  assert.equal(quantityText('10.0000'), '10')
  assert.equal(quantityText('1234567.12345678'), '1,234,567.12345678')
  assert.equal(quantityText('999999999999.12345678'), '999,999,999,999.12345678')
  assert.equal(quantityText('-3'), '-3')
  assert.equal(quantityText('0.50'), '0.5')
})

test('a total says when it is partial or unknown', () => {
  assert.deepEqual(totalText({ equity: '100.00', source: 'marks' }), { text: '$100.00', partial: false })
  assert.deepEqual(totalText({ equity: '100.00', source: 'partial' }), { text: '$100.00', partial: true })
  assert.deepEqual(totalText({ equity: '0.00', source: 'marks' }), { text: '$0.00', partial: false })
  assert.deepEqual(totalText(null), { text: 'Unavailable', partial: false })
})

test('every connection state has its own label', () => {
  const states = ['connected', 'connected_empty', 'permission_unavailable', 'auth_expired', 'rate_limited', 'provider_error', 'not_configured']
  const labels = states.map(state => connectionState(state).label)
  assert.deepEqual(labels, ['Connected', 'Connected · empty', 'Permission unavailable', 'Sign-in expired', 'Rate limited',
    'Provider error', 'Not configured'])
  assert.deepEqual([connectionState('connected').tone, connectionState('connected_empty').tone], ['good', 'good'])
  assert.ok(states.slice(2).every(state => connectionState(state).tone !== 'good'))
  assert.equal(connectionState(undefined).label, 'Checking…')
  assert.equal(connectionState('something_new').label, 'Unknown')
  assert.notEqual(connectionState('something_new').tone, 'good')
  assert.equal(connectionState('auth_expired', { message: 'Sign in again.' }).message, 'Sign in again.')
})

test('an account shows its own state, not the worst one of its login', () => {
  const account = { kind: 'broker', provider: 'schwab', fingerprint: PRINT, status: 'active' }
  const section = (state, as_of) => ({ state, message: state, as_of })
  const providers = [{ provider: 'schwab', state: 'permission_unavailable', message: 'One account is denied.', as_of: 'T0', accounts: [
    { fingerprint: PRINT, state: 'connected', sections: { balances: section('connected', 'T1') }, problems: {} },
    { fingerprint: '0'.repeat(64), state: 'permission_unavailable', sections: {}, problems: {} },
  ] }]
  assert.deepEqual(accountState(account, providers), { state: 'connected', message: '', as_of: 'T1' })
  // Without a row the login itself failed, so its state stands in.
  assert.deepEqual(accountState(account, [{ provider: 'schwab', state: 'auth_expired', message: 'Expired.', as_of: 'T2', accounts: [] }]),
    { state: 'auth_expired', message: 'Expired.', as_of: 'T2' })
  assert.equal(accountState(account, null).state, undefined)
  assert.equal(accountState({ kind: 'manual', status: 'active' }, providers), null)
  assert.equal(accountState({ ...account, status: 'archived' }, providers), null)
  const denied = [{ ...providers[0], accounts: [{ fingerprint: PRINT, state: 'permission_unavailable', sections: { balances: section('connected', 'T1') },
    problems: { orders: { state: 'permission_unavailable', message: 'Orders are not shared.' } } }] }]
  assert.equal(accountState(account, denied).message, 'Orders are not shared.')
})

test('LIVE paths take LIVE ids only', () => {
  assert.equal(liveAccountPath(ID, 'holdings'), `/api/live/accounts/${ID}/holdings`)
  assert.equal(liveAccountPath(ID), `/api/live/accounts/${ID}`)
  assert.equal(liveAccountPath(ID, 'holdings', 'BRK.B'), `/api/live/accounts/${ID}/holdings/BRK.B`)
  for (const paper of ['live', '2b1f0a2e-8c35-4f8a-9d07-0a3b7a1c9e11', '', null, undefined, ID + '/x']) {
    assert.throws(() => liveAccountPath(paper), /LIVE account/)
  }
  assert.equal(brokerAccountPath(PRINT, 'orders'), `/api/live/brokers/accounts/${PRINT}/orders`)
  assert.throws(() => brokerAccountPath(ID, 'orders'), /brokerage account/)
})

test('option contracts become OCC symbols without rounding the strike', () => {
  assert.equal(occSymbol({ underlying: 'spy', expiry: '2027-01-15', type: 'C', strike: '600' }), 'SPY270115C00600000')
  assert.equal(occSymbol({ underlying: 'F', expiry: '2027-01-15', type: 'P', strike: '12.5' }), 'F270115P00012500')
  for (const bad of [{ strike: '0' }, { strike: '1.2345' }, { strike: '' }, { expiry: '' }, { underlying: '' }, { type: 'X' }, { strike: '100000' }]) {
    assert.equal(occSymbol({ underlying: 'SPY', expiry: '2027-01-15', type: 'C', strike: '600', ...bad }), null)
  }
})

test('typed amounts are checked as text, so no digit is lost', () => {
  assert.equal(amountError('1200.50', { decimals: 2 }), '')
  assert.equal(amountError('0', { decimals: 2 }), '')
  assert.match(amountError('0', { decimals: 8, positive: true }), /above zero/)
  assert.match(amountError('1.234', { decimals: 2 }), /2 decimals/)
  assert.match(amountError('-5', { decimals: 2 }), /number/)
  assert.match(amountError('abc', { decimals: 2 }), /number/)
  assert.match(amountError('', { decimals: 2 }), /Enter/)
  assert.equal(amountError('', { decimals: 2, optional: true }), '')
})

test('money keeps every cent and has no negative zero', () => {
  assert.equal(moneyText('99999999999999.99'), '$99,999,999,999,999.99')
  assert.equal(signedMoneyText('-99999999999999.99'), '-$99,999,999,999,999.99')
  assert.deepEqual(['-0.00', '-0.001', '-1.50'].map(value => moneyText(value)), ['$0.00', '$0.00', '-$1.50'])
  assert.deepEqual(['-0.00', '0.00', '-0.001', '2'].map(value => signedMoneyText(value)), ['$0.00', '$0.00', '$0.00', '+$2.00'])
  assert.equal(priceText('-0.0000'), '$0.00')
  assert.deepEqual(['-0.00', '0', '0.01', '-3', null].map(tone), ['', '', 'up', 'down', ''])
  assert.deepEqual(['0', '-0.00', '0.001', null].map(hasAmount), [false, false, true, false])
})

test('a claim names a class for every account and falls back to read-only retirement', () => {
  const [a, b, c, d] = ['a', 'b', 'c', 'd'].map(letter => letter.repeat(64))
  const found = [{ fingerprint: a }, { fingerprint: b }, { fingerprint: c, linked: true }, { fingerprint: d, account_type: 'ira' }]
  assert.deepEqual(claimBody(found, { [a]: true, [b]: true, [c]: true, [d]: true }, { [a]: 'taxable', [d]: 'taxable' }), { accounts: [
    { fingerprint: a, account_class: 'taxable' }, { fingerprint: b, account_class: 'retirement' }, { fingerprint: d, account_class: 'retirement' },
  ] })
  assert.deepEqual(claimBody(found, { [a]: true }, { [a]: 'something else' }).accounts, [{ fingerprint: a, account_class: 'retirement' }])
  assert.deepEqual(claimBody(found, { [a]: false }, {}), { accounts: [] })
})

test('an account says whether it is taxable or a retirement account', () => {
  assert.equal(accountTypeText({ kind: 'broker', account_class: 'taxable', account_type: 'margin' }), 'Taxable · Margin')
  assert.equal(accountTypeText({ kind: 'broker', account_class: 'taxable', account_type: 'unknown' }), 'Taxable')
  assert.equal(accountTypeText({ kind: 'broker', account_class: 'retirement', account_type: 'ira' }), 'Retirement')
  assert.equal(accountTypeText({ kind: 'manual', account_class: null, account_type: 'ira' }), 'Retirement (IRA)')
})

test('what stands before Connect is said before it is pressed', () => {
  const ready = { available: true, authorized: true, state: 'ok' }
  const free = { provider: 'schwab', configured: true, available: true, owned: true }
  assert.equal(connectBlock(free, ready), '')
  const webull = { ...free, provider: 'webull', owned: false }
  assert.equal(connectBlock(webull, { state: 'none', signed_in: true }), '')
  assert.match(connectBlock(webull, { state: 'waiting', signed_in: false }), /Sign in to Webull first/)
  assert.match(connectBlock(webull, null), /Checking/)
  assert.match(connectBlock({ ...webull, configured: false }, null), /WEBULL_LIVE_READ_ENABLED=1, WEBULL_LIVE_APP_KEY.*WEBULL_LIVE_APP_SECRET/)
  assert.match(connectBlock({ ...free, configured: false }, ready), /not configured/i)
  // Not known yet, unreachable, signed out, and signed in by someone else all keep Connect closed.
  assert.match(connectBlock(free, null), /Checking/)
  assert.match(connectBlock(free, { available: false }), /could not be checked/)
  assert.match(connectBlock(free, { ...ready, authorized: false, state: 'needs_login' }), /Sign in to Schwab first/)
  assert.match(connectBlock({ ...free, owned: false }, ready), /this profile.*once/i)
})

test('a login whose accounts disagree is summed up', () => {
  const entry = (...states) => ({ state: states.at(-1), accounts: states.map(state => ({ state })) })
  assert.deepEqual(loginSummary(entry('connected', 'permission_unavailable')), { label: '1 of 2 connected · 1 permission unavailable', tone: 'warn' })
  assert.equal(loginSummary(entry('connected', 'connected_empty', 'rate_limited', 'rate_limited')).label, '2 of 4 connected · 2 rate limited')
  assert.equal(loginSummary(entry('permission_unavailable', 'rate_limited')).label, '0 of 2 connected · 1 permission unavailable · 1 rate limited')
  for (const same of [entry('connected', 'connected_empty'), entry('auth_expired', 'auth_expired'), entry('connected'), { state: 'connected' }, null]) {
    assert.equal(loginSummary(same), null)
  }
})

test('archiving asks for the name while the account holds anything, or while that is not known', () => {
  assert.equal(archiveNeedsName({ cash: null }, []), false)
  assert.equal(archiveNeedsName({ cash: '0.00' }, []), false)
  assert.equal(archiveNeedsName({ cash: '0.01' }, []), true)
  assert.equal(archiveNeedsName({ cash: null }, [{ instrument: 'AAPL' }]), true)
  assert.equal(archiveNeedsName({ cash: null }, undefined), true)
})

test('orders are called locked or unlocked only when the backend says so', () => {
  const locks = [{ id: 'code', name: 'Live execution in the code', open: false, detail: 'Locked in the code.' }]
  assert.deepEqual(executionSummary({ locked: true, locks, kill: { on: false } }).label, 'Orders locked')
  // A kill comes before everything else, whatever the locks are.
  assert.equal(executionSummary({ locked: false, locks: [], kill: { on: true } }).label, 'Kill switch on')
  assert.deepEqual(executionSummary({ locked: true, locks, kill: { on: true, reason: 'The kill switch is on.' } }),
    { label: 'Kill switch on', tone: 'bad', rows: [
      { name: 'Live execution in the code', open: false, detail: 'Locked in the code.' },
      { name: 'Kill switch on', open: false, detail: 'The kill switch is on.' }] })
  assert.equal(executionSummary({ locked: false, locks: [{ ...locks[0], open: true, detail: null }], kill: { on: false } }).label, 'Order locks open')
  assert.equal(executionSummary({ locked: false, locks: [], kill: { on: false } }).tone, 'warn')
  for (const unknown of [null, undefined, {}, { locked: 'no' }]) assert.equal(executionSummary(unknown).label, 'Lock state unavailable')
})

test('the bar says nothing about orders before the backend does, and a kill before anything else', () => {
  for (const unknown of [null, undefined, {}, { locked: 'no' }]) assert.deepEqual(barStatus(unknown), { kill: false, text: '' })
  assert.deepEqual(barStatus({ locked: true, kill: { on: false } }), { kill: false, text: 'Bullward reads balances and positions only' })
  assert.deepEqual(barStatus({ locked: false, kill: { on: false } }), { kill: false, text: 'Confirmed orders use real money' })
  for (const locked of [true, false]) assert.deepEqual(barStatus({ locked, kill: { on: true } }), { kill: true, text: 'No new buys, and automation has stopped' })
})

test('orders split into open ones and the rest', () => {
  const rows = [{ ref: 'a', outcome: 'known' }, { ref: 'b', outcome: 'working' }, { ref: 'c', outcome: 'uncertain' }]
  assert.deepEqual(splitOrders(rows).open.map(row => row.ref), ['b'])
  assert.deepEqual(splitOrders(rows).recent.map(row => row.ref), ['a', 'c'])
  assert.deepEqual(splitOrders(null), { open: [], recent: [] })
})

test('a saved selection only wins while that account exists', () => {
  const accounts = [{ id: 'old', status: 'archived' }, { id: 'a', status: 'active' }, { id: 'b', status: 'active' }]
  assert.equal(pickAccount(accounts, 'b'), 'b')
  assert.equal(pickAccount(accounts, 'gone'), 'a')
  assert.equal(pickAccount(accounts, null), 'a')
  assert.equal(pickAccount([accounts[0]], null), null)
  assert.equal(pickAccount([accounts[0]], 'old'), 'old')
})

test('price sources and times are readable', () => {
  assert.deepEqual(['mark', 'cost', 'unpriced', 'expired'].map(sourceLabel), ['Stored price', 'At cost', 'No price', 'Expired'])
  assert.equal(asOfText(null), 'Time unknown')
  assert.equal(asOfText('not a time'), 'Time unknown')
  assert.equal(asOfText('2026-12-23T20:45:00Z', new Date('2026-12-23T21:00:00Z')), 'Dec 23, 3:45 PM ET')
  assert.equal(asOfText('2025-12-23T20:45:00Z', new Date('2026-12-23T21:00:00Z')), 'Dec 23, 2025, 3:45 PM ET')
})

test('connecting a brokerage happens only when the owner presses Connect or Reconnect, or approves the Webull sign-in on the phone', () => {
  const components = new URL('./components/', import.meta.url)
  const sources = readdirSync(components, { recursive: true })
    .filter(name => String(name).endsWith('.vue'))
    .map(name => [String(name), readFileSync(new URL(String(name), components), 'utf8')])
  sources.push(['App.vue', readFileSync(new URL('./App.vue', import.meta.url), 'utf8')])
  const callers = sources.flatMap(([name, source]) => [...source.matchAll(/\/connect[`'"]/g)].map(() => name))
  assert.deepEqual(callers, ['LiveConnect.vue'])
  // Defined once and used twice, as a click handler and for an approval: never on load, refresh or retry.
  const source = sources.find(([name]) => name === 'LiveConnect.vue')[1]
  assert.deepEqual(source.match(/\bconnect\(.*?\)|const connect = \S+/g), ['const connect = provider', 'connect(provider)', 'connect(provider)'])
  assert.match(source, /const approved = provider => \{ if \(busy\.value \|\| props\.disabled\) .*; else connect\(provider\) \}/)
  assert.equal(source.match(/\bapproved\(/g).length, 1)
  assert.match(source, /@click="connect\(provider\)"/)
  assert.match(source, /<WebullSignIn [^>]*@approved="approved\(provider\)"/)
  // Asking Webull for access can send a request to the phone, so only a press does it. An approval is said once.
  const signIn = sources.find(([name]) => name === 'WebullSignIn.vue')[1]
  assert.equal(sources.flatMap(([, text]) => text.match(/\/webull\/sign-in`/g) ?? []).length, 1)
  assert.deepEqual(signIn.match(/\bstart\b\(?/g), ['start(', 'start'])
  assert.match(signIn, /@click="start"/)
  assert.deepEqual(signIn.match(/emit\('approved'\)/g), ["emit('approved')"])
  // While the sign-in is expired the button stays, as Reconnect: only Connect clears a stopped Webull login.
  assert.match(source, /v-if="!connected \|\| expired\(provider\)"/)
  assert.match(source, /'Reconnect '/)
})

test('a login that changed in the meantime is said and read again, never retried', () => {
  // Recorded: the login changed while each of the four requests waited for Schwab.
  const recorded = JSON.parse(readFileSync(new URL('./liveOrders.fixture.json', import.meta.url), 'utf8'))
  const answers = ['connect', 'discover', 'accounts', 'refresh'].map(name => recorded['changed_' + name])
  for (const answer of answers) assert.deepEqual(answer, { status: 409, body: { detail: 'The Schwab connection changed in the meantime. Try again.' } })
  const changed = Object.assign(new Error(responseErrorMessage(answers[0].body, 409)), { status: 409 })
  for (const [step, owned] of [['connect', true], ['connect', false], ['discover', true], ['add', true], [undefined, undefined]]) {
    assert.deepEqual(loginProblem(changed, { provider: 'schwab', step, owned }), { message: changed.message, reload: true })
  }
  const signIn = Object.assign(new Error('Sign in to Schwab with this profile first.'), { status: 409 })
  assert.match(loginProblem(signIn, { provider: 'schwab', step: 'connect', owned: false }).message, /first\. After this upgrade/)
  assert.equal(loginProblem(Object.assign(new Error('Busy'), { status: 503 })).reload, false)
  const page = name => readFileSync(new URL('./components/' + name, import.meta.url), 'utf8')
  assert.match(page('LiveConnect.vue'), /if \(!problem\.reload\) return\n\s+delete found\[provider\].*\n\s+emit\('reload'\)/)
  // The reload of the page is the list read: `load` posts nothing.
  const load = page('LiveAccounts.vue').match(/async function load\([\s\S]*?\n}/)[0]
  assert.doesNotMatch(load, /postJson|refresh\(/)
  assert.match(page('LiveAccounts.vue'), /loginProblem\(problem\)\.reload\) load\(\{ keepError: true \}\)/)
})
