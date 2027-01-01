/** The forward comparison names its incomplete sessions, how many are allowed and why each one happened. */
import assert from 'node:assert/strict'
import { after, afterEach, before, describe, test } from 'node:test'
import { backend, closeAll, mount, settle, start } from './testkit/mount.mjs'

describe('incomplete sessions of the forward comparison', () => {
  let kit, SpyComparison
  before(async () => { kit = await start('/?source=lab'); SpyComparison = await kit.component('SpyComparison') })
  afterEach(closeAll)
  after(() => kit.stop())
  const book = { variant: 'control', review: {}, benchmark: { sessions: 5, blockers: [], drawdown_pct: 1 } }
  async function open(incomplete_sessions) {
    backend(() => ({ history: [], expected_trials: 35, arena: { books: [book], status: 'running', health: 'closed', attempts: 6,
      current_code: true, valid_sessions: 5, allowed_incomplete: 3, incomplete_sessions } }))
    const page = mount(SpyComparison, { profile: { id: 'p' }, expanded: true })
    await settle()
    return page
  }
  test('none are mentioned while there are none', async () => {
    assert.equal((await open({})).has('incomplete-sessions'), false)
  })
  test('each one shows its day and reason, and the counter stays at the complete sessions', async () => {
    const page = await open({ '2027-01-12': ['Incomplete intraday monitoring.', 'Stop monitoring gap for SPY.'] })
    assert.match(page.text(), /Incomplete sessions · 1 of 3 allowed\. Not counted, but part of the returns\./)
    assert.match(page.text(), /2027-01-12 ?· Incomplete intraday monitoring\. Stop monitoring gap for SPY\./)
    assert.match(page.text(), /5 \/ 126/)
  })
})
