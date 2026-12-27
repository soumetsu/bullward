/**
 * Pure client-side helpers for the curated automation stock universe, presets,
 * include/exclude toggles, custom additions, and AI focus/priority weights.
 *
 * Mirrors backend/universe.py so UI and backend stay synchronized.
 */

export const TICKER_PATTERN = /^[A-Z][A-Z0-9.-]{0,15}$/
export const FOCUS_LEVELS = Object.freeze(['high', 'normal', 'low'])
export const FOCUS_RANK = Object.freeze({ high: 0, normal: 1, low: 2 })
export const FOCUS_LABELS = Object.freeze({ high: 'High', normal: 'Normal', low: 'Low' })

const UNIVERSE_PRESETS = ['curated', 'multi_sleeve', 'spy_qqq', 'custom']

export const DEFAULT_UNIVERSE_CATALOG = Object.freeze({
  default_preset: 'curated',
  max_symbols: 45,
  presets: Object.freeze([
    Object.freeze({
      id: 'curated',
      label: 'Curated Universe',
      description: '37 liquid stocks and ETFs.',
      symbols: Object.freeze(['SPY', 'QQQ', 'IWM', 'XLK', 'XLF', 'XLE', 'XLV', 'XLI', 'XLY', 'XLP', 'XLU', 'XLB', 'XLRE', 'XLC', 'SGOV', 'SHY', 'TLT', 'GLD', 'AAPL', 'MSFT', 'NVDA', 'AMZN', 'GOOGL', 'META', 'TSLA', 'AMD', 'AVGO', 'NFLX', 'JPM', 'XOM', 'LLY', 'PLTR', 'SLV', 'GDX', 'NEM', 'WPM', 'AEM']),
    }),
    Object.freeze({
      id: 'multi_sleeve',
      label: 'Multi-Sleeve',
      description: 'Broad market, sector and defensive ETFs, and liquid equities.',
      symbols: Object.freeze(['SPY', 'QQQ', 'IWM', 'XLK', 'XLF', 'XLE', 'XLV', 'XLI', 'XLY', 'XLP', 'XLU', 'XLB', 'XLRE', 'XLC', 'SGOV', 'SHY', 'TLT', 'GLD', 'AAPL', 'MSFT', 'NVDA', 'AMZN', 'GOOGL', 'META', 'TSLA', 'AMD', 'AVGO', 'NFLX', 'JPM', 'XOM', 'LLY', 'PLTR', 'SLV', 'GDX', 'NEM', 'WPM', 'AEM']),
    }),
    Object.freeze({
      id: 'spy_qqq',
      label: 'SPY & QQQ Only',
      description: 'Focus strictly on the two core US market benchmarks.',
      symbols: Object.freeze(['SPY', 'QQQ']),
    }),
  ]),
  groups: Object.freeze([
    Object.freeze({
      id: 'broad_market',
      label: 'Broad Market',
      badge: null,
      description: 'Core US index ETFs with deep liquidity and tight option spreads.',
      default_focus: 'normal',
      tickers: Object.freeze([
        { symbol: 'SPY', name: 'SPDR S&P 500 ETF' },
        { symbol: 'QQQ', name: 'Invesco QQQ Trust' },
        { symbol: 'IWM', name: 'iShares Russell 2000 ETF' },
      ]),
    }),
    Object.freeze({
      id: 'sector_etfs',
      label: 'Sector ETFs',
      badge: null,
      description: 'SPDR funds covering all 11 equity sectors.',
      default_focus: 'normal',
      tickers: Object.freeze([
        { symbol: 'XLK', name: 'Technology Select Sector SPDR' },
        { symbol: 'XLF', name: 'Financial Select Sector SPDR' },
        { symbol: 'XLE', name: 'Energy Select Sector SPDR' },
        { symbol: 'XLV', name: 'Health Care Select Sector SPDR' },
        { symbol: 'XLI', name: 'Industrial Select Sector SPDR' },
        { symbol: 'XLY', name: 'Consumer Discretionary Select Sector SPDR' },
        { symbol: 'XLP', name: 'Consumer Staples Select Sector SPDR' },
        { symbol: 'XLU', name: 'Utilities Select Sector SPDR' },
        { symbol: 'XLB', name: 'Materials Select Sector SPDR' },
        { symbol: 'XLRE', name: 'Real Estate Select Sector SPDR' },
        { symbol: 'XLC', name: 'Communication Services Select Sector SPDR' },
      ]),
    }),
    Object.freeze({
      id: 'defensive_etfs',
      label: 'Defensive & Cash ETFs',
      badge: null,
      description: 'Short- and long-duration Treasuries and gold.',
      default_focus: 'normal',
      tickers: Object.freeze([
        { symbol: 'SGOV', name: 'iShares 0–3 Month Treasury Bond ETF' },
        { symbol: 'SHY', name: 'iShares 1–3 Year Treasury Bond ETF' },
        { symbol: 'TLT', name: 'iShares 20+ Year Treasury Bond ETF' },
        { symbol: 'GLD', name: 'SPDR Gold Trust' },
      ]),
    }),
    Object.freeze({
      id: 'mag7',
      label: 'Mag 7',
      badge: null,
      description: 'Mega-cap technology and growth leaders.',
      default_focus: 'normal',
      tickers: Object.freeze([
        { symbol: 'AAPL', name: 'Apple' },
        { symbol: 'MSFT', name: 'Microsoft' },
        { symbol: 'NVDA', name: 'NVIDIA' },
        { symbol: 'AMZN', name: 'Amazon' },
        { symbol: 'GOOGL', name: 'Alphabet' },
        { symbol: 'META', name: 'Meta Platforms' },
        { symbol: 'TSLA', name: 'Tesla' },
      ]),
    }),
    Object.freeze({
      id: 'high_liquidity',
      label: 'High-Liquidity Leaders',
      badge: null,
      description: 'Liquid leaders across technology, communication services, finance, energy, and healthcare.',
      default_focus: 'normal',
      tickers: Object.freeze([
        { symbol: 'AMD', name: 'AMD' },
        { symbol: 'AVGO', name: 'Broadcom' },
        { symbol: 'NFLX', name: 'Netflix' },
        { symbol: 'JPM', name: 'JPMorgan Chase' },
        { symbol: 'XOM', name: 'Exxon Mobil' },
        { symbol: 'LLY', name: 'Eli Lilly' },
        { symbol: 'PLTR', name: 'Palantir' },
      ]),
    }),
    Object.freeze({
      id: 'precious_metals',
      label: 'Metals & Miners',
      badge: null,
      description: 'Silver, miners, and precious metal royalties.',
      default_focus: 'normal',
      tickers: Object.freeze([
        { symbol: 'SLV', name: 'iShares Silver Trust' },
        { symbol: 'GDX', name: 'VanEck Gold Miners ETF' },
        { symbol: 'NEM', name: 'Newmont' },
        { symbol: 'WPM', name: 'Wheaton Precious Metals' },
        { symbol: 'AEM', name: 'Agnico Eagle Mines' },
      ]),
    }),
  ]),
})

export function normalizeTicker(raw) {
  const sym = typeof raw === 'string' ? raw.trim().toUpperCase() : ''
  return TICKER_PATTERN.test(sym) ? sym : ''
}

export function normalizeFocus(value, fallback = 'normal') {
  const clean = typeof value === 'string' ? value.trim().toLowerCase() : ''
  return FOCUS_LEVELS.includes(clean) ? clean : fallback
}

export function cycleFocus(current) {
  const norm = normalizeFocus(current)
  return norm === 'high' ? 'normal' : norm === 'normal' ? 'low' : 'high'
}

export function normalizeUniverseCatalog(raw) {
  if (!raw || typeof raw !== 'object' || !Array.isArray(raw.groups) || !raw.groups.length) {
    return DEFAULT_UNIVERSE_CATALOG
  }
  const groups = raw.groups
    .filter(g => g && typeof g === 'object' && Array.isArray(g.tickers))
    .map(g => ({
      id: String(g.id || ''),
      label: String(g.label || g.id || ''),
      badge: g.badge ? String(g.badge) : null,
      description: String(g.description || ''),
      default_focus: normalizeFocus(g.default_focus),
      tickers: g.tickers
        .map(t => ({ symbol: normalizeTicker(t?.symbol), name: String(t?.name || t?.symbol || '') }))
        .filter(t => t.symbol),
    }))
    .filter(g => g.id && g.tickers.length)
  if (!groups.length) return DEFAULT_UNIVERSE_CATALOG
  const presets = Array.isArray(raw.presets) && raw.presets.length
    ? raw.presets.map(p => ({
        id: String(p.id || ''),
        label: String(p.label || p.id || ''),
        description: String(p.description || ''),
        symbols: (Array.isArray(p.symbols) ? p.symbols : []).map(normalizeTicker).filter(Boolean),
      })).filter(p => p.id && p.symbols.length)
    : DEFAULT_UNIVERSE_CATALOG.presets
  return {
    default_preset: UNIVERSE_PRESETS.includes(raw.default_preset) ? raw.default_preset : 'curated',
    max_symbols: Number.isInteger(raw.max_symbols) && raw.max_symbols > 0 ? raw.max_symbols : DEFAULT_UNIVERSE_CATALOG.max_symbols,
    presets,
    groups,
  }
}

export function catalogIndex(catalog = DEFAULT_UNIVERSE_CATALOG) {
  const bySymbol = new Map()
  catalog.groups.forEach((group, groupRank) => {
    group.tickers.forEach((item, idx) => {
      bySymbol.set(item.symbol, {
        symbol: item.symbol,
        name: item.name,
        category: group.id,
        categoryLabel: group.label,
        defaultFocus: normalizeFocus(group.default_focus),
        groupRank,
        order: idx,
      })
    })
  })
  return bySymbol
}

export function presetSymbols(preset, catalog = DEFAULT_UNIVERSE_CATALOG) {
  if (preset === 'spy_qqq') return ['SPY', 'QQQ']
  if (preset === 'custom') return []
  const found = catalog.presets?.find(p => p.id === preset)
  if (found?.symbols?.length) return [...found.symbols]
  return catalog.groups.flatMap(g => g.tickers.map(t => t.symbol))
}

export function createUniverseState(raw = null, catalog = DEFAULT_UNIVERSE_CATALOG) {
  const source = raw && typeof raw === 'object' ? raw : {}
  const preset = UNIVERSE_PRESETS.includes(source.preset)
    ? source.preset
    : catalog.default_preset || 'curated'
  const excluded = [...new Set((Array.isArray(source.excluded) ? source.excluded : []).map(normalizeTicker).filter(Boolean))]
  const included = [...new Set((Array.isArray(source.included) ? source.included : []).map(normalizeTicker).filter(Boolean))]
  const focus = {}
  if (source.focus && typeof source.focus === 'object') {
    for (const [k, v] of Object.entries(source.focus)) {
      const sym = normalizeTicker(k)
      if (sym) focus[sym] = normalizeFocus(v)
    }
  }
  return { preset, excluded, included, focus }
}

export function universeStateFromSymbols(symbols, catalog = DEFAULT_UNIVERSE_CATALOG) {
  const clean = [...new Set((Array.isArray(symbols) ? symbols : []).map(normalizeTicker).filter(Boolean))]
  if (!clean.length) return createUniverseState({ preset: 'curated' }, catalog)
  const sorted = [...clean].sort().join(',')
  if (sorted === 'QQQ,SPY') return createUniverseState({ preset: 'spy_qqq' }, catalog)
  const curated = presetSymbols('curated', catalog)
  const curatedSet = new Set(curated)
  const cleanSet = new Set(clean)
  const overlap = clean.filter(s => curatedSet.has(s)).length
  if (overlap >= Math.ceil(curated.length / 2)) {
    return createUniverseState({
      preset: 'curated',
      excluded: curated.filter(s => !cleanSet.has(s)),
      included: clean.filter(s => !curatedSet.has(s)),
    }, catalog)
  }
  return createUniverseState({ preset: 'custom', included: clean }, catalog)
}

export function resolveUniverseState(state, catalog = DEFAULT_UNIVERSE_CATALOG, heldSymbols = []) {
  const norm = createUniverseState(state, catalog)
  const meta = catalogIndex(catalog)
  const heldSet = new Set((Array.isArray(heldSymbols) ? heldSymbols : [...heldSymbols]).map(normalizeTicker).filter(Boolean))
  const base = presetSymbols(norm.preset, catalog)
  const baseSet = new Set(base)
  const excludedSet = new Set(norm.excluded.filter(s => baseSet.has(s) && !heldSet.has(s)))

  const active = []
  const seen = new Set()
  for (const sym of base) {
    if (!excludedSet.has(sym) && !seen.has(sym)) {
      active.push(sym)
      seen.add(sym)
    }
  }
  const customIncluded = []
  for (const sym of norm.included) {
    if (excludedSet.has(sym)) continue
    if (!seen.has(sym)) {
      active.push(sym)
      seen.add(sym)
    }
    if (norm.preset === 'custom' || !baseSet.has(sym)) {
      customIncluded.push(sym)
    }
  }
  // Open positions are never silently dropped by preset switches or exclusions.
  for (const sym of heldSet) {
    if (!seen.has(sym)) {
      active.push(sym)
      seen.add(sym)
      if (!baseSet.has(sym)) customIncluded.push(sym)
    }
  }

  const focusMap = {}
  for (const sym of active) {
    const fallback = meta.get(sym)?.defaultFocus ?? 'normal'
    focusMap[sym] = norm.focus[sym] ?? fallback
  }

  const posIndex = new Map(active.map((sym, idx) => [sym, idx]))
  const ordered = [...active].sort((a, b) => {
    const heldA = heldSet.has(a) ? 0 : 1
    const heldB = heldSet.has(b) ? 0 : 1
    if (heldA !== heldB) return heldA - heldB
    const fA = FOCUS_RANK[focusMap[a]] ?? 1
    const fB = FOCUS_RANK[focusMap[b]] ?? 1
    if (fA !== fB) return fA - fB
    return (posIndex.get(a) ?? 0) - (posIndex.get(b) ?? 0)
  })

  const counts = { high: 0, normal: 0, low: 0 }
  for (const sym of ordered) counts[focusMap[sym]] = (counts[focusMap[sym]] ?? 0) + 1

  return {
    preset: norm.preset,
    symbols: ordered,
    activeSet: new Set(ordered),
    excludedSet,
    excluded: [...excludedSet],
    customIncluded: [...new Set(customIncluded)],
    focusMap,
    heldSet,
    summary: {
      active: ordered.length,
      excluded: excludedSet.size,
      high: counts.high,
      normal: counts.normal,
      low: counts.low,
      held: [...heldSet].filter(s => seen.has(s)).length,
    },
  }
}

export function applyPreset(state, preset, catalog = DEFAULT_UNIVERSE_CATALOG, heldSymbols = []) {
  const nextPreset = UNIVERSE_PRESETS.includes(preset) ? preset : 'curated'
  const baseSet = new Set(presetSymbols(nextPreset, catalog))
  const heldIncluded = [...heldSymbols].map(normalizeTicker).filter(s => s && !baseSet.has(s))
  const keptFocus = {}
  const sourceFocus = state?.focus || {}
  for (const sym of [...baseSet, ...heldIncluded]) {
    if (sourceFocus[sym]) keptFocus[sym] = normalizeFocus(sourceFocus[sym])
  }
  return createUniverseState({ preset: nextPreset, excluded: [], included: heldIncluded, focus: keptFocus }, catalog)
}

export function toggleExclude(state, symbol, catalog = DEFAULT_UNIVERSE_CATALOG, heldSymbols = []) {
  const sym = normalizeTicker(symbol)
  if (!sym) return createUniverseState(state, catalog)
  const heldSet = new Set([...heldSymbols].map(normalizeTicker))
  if (heldSet.has(sym)) return createUniverseState(state, catalog)
  const norm = createUniverseState(state, catalog)
  const baseSet = new Set(presetSymbols(norm.preset, catalog))
  if (baseSet.has(sym)) {
    const isExcluded = norm.excluded.includes(sym)
    const excluded = isExcluded ? norm.excluded.filter(s => s !== sym) : [...norm.excluded, sym]
    return { ...norm, excluded }
  }
  // Custom-included ticker: removing drops it from included.
  return { ...norm, included: norm.included.filter(s => s !== sym) }
}

export function includeTickers(state, rawSymbols, catalog = DEFAULT_UNIVERSE_CATALOG) {
  const norm = createUniverseState(state, catalog)
  const list = (Array.isArray(rawSymbols) ? rawSymbols : [rawSymbols]).map(normalizeTicker).filter(Boolean)
  if (!list.length) return norm
  const baseSet = new Set(presetSymbols(norm.preset, catalog))
  let excluded = [...norm.excluded]
  const included = [...norm.included]
  for (const sym of list) {
    excluded = excluded.filter(s => s !== sym)
    if (!baseSet.has(sym) && !included.includes(sym)) included.push(sym)
  }
  return { ...norm, excluded, included }
}

export function setTickerFocus(state, symbol, level, catalog = DEFAULT_UNIVERSE_CATALOG) {
  const sym = normalizeTicker(symbol)
  if (!sym) return createUniverseState(state, catalog)
  const norm = createUniverseState(state, catalog)
  const meta = catalogIndex(catalog)
  const defaultFocus = meta.get(sym)?.defaultFocus ?? 'normal'
  const nextFocus = { ...norm.focus }
  const cleanLevel = normalizeFocus(level, defaultFocus)
  if (cleanLevel === defaultFocus) {
    delete nextFocus[sym]
  } else {
    nextFocus[sym] = cleanLevel
  }
  return { ...norm, focus: nextFocus }
}

export function buildUniversePayload(state, catalog = DEFAULT_UNIVERSE_CATALOG, heldSymbols = []) {
  const resolved = resolveUniverseState(state, catalog, heldSymbols)
  return {
    preset: resolved.preset,
    excluded: resolved.excluded,
    included: resolved.customIncluded,
    focus: { ...resolved.focusMap },
  }
}
