/**
 * The holdings or watchlist pop-out and the chart of the window that opened it. A ticker chosen in the pop-out shows in that
 * chart, and the pop-out marks the ticker the chart shows. PAPER only: LIVE has no list pop-outs.
 */
import { PAPER } from './environment.js'
import { chartHref, isValidSymbol, parseRoute } from './routes.js'

const ASK = 'bullward-show-ticker'
const SHOWS = 'bullward-chart-shows'
export const CHART_SYMBOL_KEY = 'bullward-chart-symbol'

/** The window that opened this one and the ticker in its address, while it shows the PAPER chart. Else null. */
export function openerChart(win = globalThis.window) {
  try {
    const opener = win.opener
    if (!opener || opener.closed || opener.location.origin !== win.location.origin) return null
    const { view, env, popout, sandbox, symbol } = parseRoute(opener.location.href)
    return view === 'live' && env === PAPER && !popout && !sandbox ? { window: opener, symbol } : null
  } catch { return null }        // it left this origin
}

/** Shows a ticker in the opener's chart. Any other page there stays as it is, and a separate chart tab opens instead. */
export function showInChart(symbol, win = globalThis.window) {
  const chart = openerChart(win)
  if (chart) chart.window.postMessage({ type: ASK, symbol }, win.location.origin)
  else win.open(chartHref({ symbol, env: PAPER }), 'bullward-chart')
  return Boolean(chart)
}

/** The chart's side: `select` may keep its ticker (an order is on its way), so the answer names the ticker shown now. */
export function answerPopout(event, select, current, win = globalThis.window) {
  if (event.origin !== win.location.origin || event.data?.type !== ASK || !isValidSymbol(event.data.symbol)) return
  select(event.data.symbol)
  event.source?.postMessage({ type: SHOWS, symbol: current() }, event.origin)
}

/** The ticker in the chart's answer, or '' for any other message. */
export function chartAnswer(event, win = globalThis.window) {
  return event.origin === win.location.origin && event.data?.type === SHOWS && isValidSymbol(event.data.symbol) ? event.data.symbol : ''
}

/** Tells open pop-outs that the chart changed its ticker. They read the ticker from their own opener. */
export function announceChart(symbol, storage, now = Date.now()) {
  try { storage.setItem(CHART_SYMBOL_KEY, JSON.stringify({ symbol, at: now })) } catch { /* storage blocked */ }
}
