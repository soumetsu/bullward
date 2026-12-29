// /api/history wraps each candle with its status ({ candle, ended, observed_minutes, ... }); charts take them flat.
export function historyRows(data, limit = 3000) {
  return Array.isArray(data?.candles) ? data.candles.slice(-limit).map(({ candle, ...status }) => ({ ...candle, ...status })) : []
}
