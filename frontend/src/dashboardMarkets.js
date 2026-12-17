export const DEFAULT_DASHBOARD_SYMBOLS = Object.freeze(['SPY', 'QQQ', 'DIA', 'USO', 'IBIT'])
export const DASHBOARD_MARKET_LIMIT = 12

const STOCK = /^stock:([A-Z][A-Z0-9.-]{0,15})$/
const PORTFOLIO = /^portfolio:([a-z0-9][a-z0-9_-]{0,63})$/i

export const stockMarketKey = symbol => `stock:${String(symbol).trim().toUpperCase()}`
export const portfolioMarketKey = id => `portfolio:${id}`
export const defaultMarketKeys = () => DEFAULT_DASHBOARD_SYMBOLS.map(stockMarketKey)

export function normalizeMarketKeys(value) {
  const source = Array.isArray(value) ? value : defaultMarketKeys()
  const keys = []
  for (const raw of source) {
    const key = typeof raw === 'string' ? raw.trim() : ''
    if (!(STOCK.test(key) || PORTFOLIO.test(key)) || keys.includes(key)) continue
    keys.push(key)
    if (keys.length === DASHBOARD_MARKET_LIMIT) break
  }
  return keys
}

export function parseMarketKey(key) {
  const stock = STOCK.exec(key)
  if (stock) return { type: 'stock', id: stock[1] }
  const portfolio = PORTFOLIO.exec(key)
  return portfolio ? { type: 'portfolio', id: portfolio[1] } : null
}

export function parseStockDraft(value) {
  return [...new Set(String(value).toUpperCase().split(/[\s,;]+/)
    .filter(symbol => /^[A-Z][A-Z0-9.-]{0,15}$/.test(symbol)))]
}
