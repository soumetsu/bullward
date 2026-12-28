export const explainInChatKey = Symbol('explain in chat')
export const EXPLAIN_QUESTION_LIMIT = 160

const termsBySection = new Map([
  ['Automation setup', ['horizon', 'overnight hold', 'flat by close', 'evidence gate', 'correlated cluster cap',
    'portfolio heat', 'stop-risk cap', 'minimum hold', 'defensive rotation', 'earnings blackout', 'drift band']],
  ['Guided Investing', ['drift band']],
  ['Automation pause', ['protective exit']],
  ['Latest decisions', ['protective exit', 'uncertain order']],
  ['Standing automation settings', ['standing automation', 'horizon', 'overnight hold', 'daily loss limit', 'expectancy margin', 'fit margin']],
  ['Replay automation', ['SMA crossover', 'AI trade review']],
  ['LIVE orders', ['protective order', 'kill switch']],
  ['Live Automation', ['observing', 'arming', 'evidence bar', 'risk per trade', 'software stop', 'hand-over']],
  ['LIVE accounts', ['buying power', 'settled cash', 'connection state', 'partial total', 'price source']],
  ['Strategy recommendations', ['evidence gate', 'base bar', 'walk-forward scorecards']],
])

export function buildExplainQuestion(term, section) {
  if (!termsBySection.get(section)?.includes(term)) return ''
  const question = `Explain '${term}' in Bullward's ${section}, briefly, for this app.`
  return question.length <= EXPLAIN_QUESTION_LIMIT ? question : ''
}

const registeredQuestions = new Set(
  [...termsBySection].flatMap(([section, terms]) => terms.map(term => buildExplainQuestion(term, section))),
)

export function isExplainQuestion(question) {
  return registeredQuestions.has(question)
}

/** Every [section, term] pair a "?" can be placed on. */
export function registeredTerms() {
  return [...termsBySection].flatMap(([section, terms]) => terms.map(term => [section, term]))
}

// Local definitions shown in the popover. Fixed text only: nothing about the owner, an account or a position goes in here.
const glossary = {
  'horizon': ['Horizon', 'How long a trade is meant to last: scalp (minutes), intraday (same day) or swing (days).'],
  'overnight hold': ['Overnight hold', 'Lets swing positions stay open after the close. Scalp and intraday positions still close the same day.'],
  'flat by close': ['Flat by close', 'Same-day positions are exited before the regular session ends.'],
  'evidence gate': ['Evidence gate', 'A strategy trades on its own only if its historical test passes the pass bar. Otherwise the ticker is watch-only until you confirm it.'],
  'correlated cluster cap': ['Correlated cluster cap', 'Limits how much can be open at once in tickers that tend to move together.'],
  'portfolio heat': ['Portfolio heat', 'The share of equity that would be lost from entry if every open position hit its current stop. Gaps can lose more.'],
  'stop-risk cap': ['Stop-risk cap', 'The most open stop risk the Active rules allow: 4% conservative, 7% balanced, 10% aggressive.'],
  'minimum hold': ['Minimum hold', 'Signal-based exits wait at least 24 hours after entry. Stops and adverse-news exits are not delayed.'],
  'defensive rotation': ['Defensive rotation', 'In weak or volatile markets, unused capital moves to short-term Treasury funds.'],
  'earnings blackout': ['Earnings blackout', 'No new single-stock entries within two trading days before scheduled earnings or a Fed rate decision.'],
  'drift band': ['Drift band', 'How far a holding may move from its target weight (±5 points) before it is rebalanced.'],
  'protective exit': ['Protective exit', 'A stop, target, trailing or time rule that closes an open position. It keeps working while new entries are paused.'],
  'uncertain order': ['Uncertain order', 'An order whose result is not yet confirmed. It is checked before anything else is sent for it.'],
  'standing automation': ['Standing automation', 'A run that repeats each trading session with saved settings until you pause or stop it.'],
  'daily loss limit': ['Daily loss limit', 'When the day\'s loss reaches this share of equity, new entries stop. Exits stay active.'],
  'expectancy margin': ['Expectancy margin', 'How much better a challenger strategy\'s expected result per trade must be before it replaces the current one.'],
  'fit margin': ['Fit margin', 'How much better a challenger must suit current market conditions before it replaces the current strategy.'],
  'SMA crossover': ['SMA crossover', 'Buys when the short moving average crosses above the long one and sells on the reverse cross.'],
  'AI trade review': ['AI trade review', 'An AI check of each buy or sell signal before an order. Sizing, gates and exits are still set by fixed rules.'],
  'protective order': ['Protective order', 'A resting sell order at the broker that limits the loss on a position.'],
  'kill switch': ['Kill switch', 'Stops new buy orders and automation at once. It does not by itself sell what you hold.'],
  'observing': ['Observing', 'The run checks signals and records what it would do. It sends no orders.'],
  'arming': ['Arming', 'Your approval for one run to send real orders for one session. A restart, pause, settings change or kill switch ends it.'],
  'evidence bar': ['Evidence bar', 'The historical-test standard a ticker\'s strategy must meet before the run may buy it.'],
  'risk per trade': ['Risk per trade', 'The share of equity you accept losing if a new position hits its stop. It sets the position size.'],
  'software stop': ['Software stop', 'A stop price watched by this workstation, not resting at the broker. It works only while the workstation is running.'],
  'hand-over': ['Hand-over', 'You take over a position. Automation sends nothing more for it and nothing is sold.'],
  'buying power': ['Buying power', 'The amount the broker reports as available to place new buy orders.'],
  'settled cash': ['Settled cash', 'Cash from completed trades that can be used without settlement restrictions.'],
  'connection state': ['Connection state', 'Whether the broker link is working and how recently the account was read.'],
  'partial total': ['Partial total', 'A total that leaves out at least one account or value that could not be read.'],
  'price source': ['Price source', 'Where the shown price came from and therefore how current it is.'],
  'base bar': ['Base bar', 'The minimum historical-test checks. Passing only these is not enough to trade without your confirmation.'],
  'walk-forward scorecards': ['Walk-forward scorecards', 'Results of testing a strategy on later data it was not tuned on, after costs and estimated tax.'],
}
// A term that means something else in one place.
const overrides = {
  'Guided Investing': { 'drift band': ['Drift limit', 'How far a fund may move from its target before a rebalance is suggested. At 5 points, a 60% fund can sit anywhere between 55% and 65%. Most people never need to change it.'] },
}

/** {title, summary} for a registered term, or null. */
export function getGlossaryEntry(term, section) {
  if (!termsBySection.get(section)?.includes(term)) return null
  const found = overrides[section]?.[term] ?? glossary[term]
  return found ? { title: found[0], summary: found[1] } : null
}
