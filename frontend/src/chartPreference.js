// Which chart engine draws price charts: Bullward's own (default) or TradingView Lightweight Charts.
// Remembered in this browser and kept in step across the workstation and its pop-out windows.
import { ref } from 'vue'

export const CHART_ENGINES = { bullward: 'Bullward', tradingview: 'TradingView' }
const KEY = 'bullward-chart-engine'

export function readEngine(storage) {
  try {
    const saved = storage?.getItem(KEY)
    return Object.hasOwn(CHART_ENGINES, saved ?? '') ? saved : 'bullward'
  } catch { return 'bullward' }
}

export const chartEngine = ref(readEngine(globalThis.localStorage))

export function setChartEngine(name, storage = globalThis.localStorage) {
  if (!Object.hasOwn(CHART_ENGINES, name)) return
  chartEngine.value = name
  try { storage?.setItem(KEY, name) } catch { /* private mode: this page only */ }
}

if (typeof window !== 'undefined') {
  window.addEventListener('storage', event => {
    if (event.key === KEY && Object.hasOwn(CHART_ENGINES, event.newValue ?? '')) chartEngine.value = event.newValue
  })
}
