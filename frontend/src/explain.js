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
  ['Crypto', ['24/7 market', 'fractional sizing', 'maker/taker fee', 'spread bps', 'BTC regime filter', 'staged trimming']],
  ['Events', ['binary contract', 'implied probability', 'resolution rules', 'quarter-Kelly sizing', 'event settlement', 'Brier score']],
  ['Futures', ['notional vs margin', 'initial margin', 'maintenance margin', 'tick value', 'contract rollover', 'Globex maintenance']],
  ['Forex', ['pip', 'micro-lot', 'carry differential', 'FX session overlap', 'FX leverage']],
  ['Fixed Income & Commodities', ['yield curve', '2s10s spread', 'modified duration', 'TIPS real yield', 'credit spread', 'spot commodities']],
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
  '24/7 market': ['24/7 Market', 'Spot crypto trades non-stop every day of the year, including nights, weekends, and holidays, with no closing bell.'],
  'fractional sizing': ['Fractional Sizing', 'Unlike whole shares, you can buy any fraction of a coin—such as 0.005 BTC—so orders size cleanly by dollar risk.'],
  'maker/taker fee': ['Maker / Taker Fee', 'Exchange trading fee in basis points. Market orders cross the spread and pay taker fees; resting limits pay maker fees.'],
  'spread bps': ['Spread (bps)', 'The gap between bid and ask in hundredths of a percent (10 bps = 0.10%). Wide weekend spreads raise entry cost.'],
  'BTC regime filter': ['BTC Regime Filter', 'Checks whether Bitcoin is trending up before buying smaller coins, since most crypto moves with Bitcoin.'],
  'staged trimming': ['Staged Trimming', 'Takes partial profits in steps as a winner climbs and moves the stop to breakeven, leaving a trailing runner.'],
  'binary contract': ['Binary YES/NO Contract', 'Pays $1.00 if the stated outcome happens and $0.00 if not. Buying YES at 40¢ risks 40¢ to win 60¢.'],
  'implied probability': ['Implied Probability', 'A contract price of 65¢ roughly reflects a 65% market-implied chance of YES before fees and spread.'],
  'resolution rules': ['Resolution Rules', 'The exact official source and wording deciding YES or NO. Always read these before entering an event contract.'],
  'quarter-Kelly sizing': ['Quarter-Kelly Sizing', 'Sizes stakes at 25% of the theoretical Kelly fraction based on edge over ask price, capped per event to limit drawdowns.'],
  'event settlement': ['Event Settlement', 'When the official outcome is confirmed, winning contracts pay $1.00 each automatically and losing contracts settle at $0.00.'],
  'Brier score': ['Brier Score', 'Measures probability forecast accuracy from 0 (perfect) to 1 (worst). Lower scores mean better-calibrated event entries.'],
  'notional vs margin': ['Notional vs Margin', 'One micro future controls far more value (notional) than the cash deposit (margin) required to hold it.'],
  'initial margin': ['Initial Margin', 'The refundable good-faith deposit reserved from cash to open one futures contract—not the full purchase price.'],
  'maintenance margin': ['Maintenance Margin', 'The minimum equity needed to keep a futures position open. Dropping below it triggers a margin call or liquidation.'],
  'tick value': ['Tick Value', 'The exact dollar gain or loss per minimum price step—for example, $1.25 per 0.25-point tick on Micro S&P (/MES).'],
  'contract rollover': ['Contract Rollover', 'Futures expire on a fixed schedule. Active trading shifts to the next contract month several days before expiry.'],
  'Globex maintenance': ['Globex Maintenance Break', 'CME futures pause daily from 17:00 to 18:00 ET (and over weekends). New automated entries pause around the halt.'],
  'pip': ['Pip', 'Standard Forex price step: 0.0001 on most pairs (EUR/USD) and 0.01 on Japanese yen pairs (USD/JPY).'],
  'micro-lot': ['Micro-Lot (1,000 Units)', 'The smallest standard FX trade size (0.01 lot = 1,000 base units), roughly $0.10 per pip on EUR/USD.'],
  'carry differential': ['Carry Differential', 'The interest-rate gap between a pair\'s two central banks. Positive carry favors holding the higher-yielding currency.'],
  'FX session overlap': ['FX Session Overlap', 'London and New York overlap (08:00–12:00 ET) brings the deepest Forex liquidity and tightest spreads.'],
  'FX leverage': ['FX Leverage', 'Controls larger currency notional with a smaller margin deposit. Higher leverage magnifies both gains and losses.'],
  'yield curve': ['US Treasury Yield Curve', 'Plots Treasury yields from 1-month bills to 30-year bonds. Shapes signal growth, inflation, and rate expectations.'],
  '2s10s spread': ['2s10s Spread', '10-year minus 2-year Treasury yield. Negative values (inversion) mean short rates exceed long rates.'],
  'modified duration': ['Modified Duration', 'Estimates bond price sensitivity: a duration of 7 means roughly a 7% price drop if yields jump 1 percentage point.'],
  'TIPS real yield': ['TIPS Real Yield', 'Inflation-adjusted Treasury yield. Rising real yields often pressure long-duration assets and non-yielding metals.'],
  'credit spread': ['High-Yield Credit Spread', 'Extra yield investors demand for risky corporate bonds over Treasuries. Sharp spikes signal market stress.'],
  'spot commodities': ['Spot Commodities', 'Direct exposure to raw materials like gold, silver, oil, and copper, often used to hedge inflation or supply shocks.'],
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
