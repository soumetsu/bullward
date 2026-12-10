const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' })
const percentage = new Intl.NumberFormat('en-US', {
  style: 'percent', signDisplay: 'exceptZero', minimumFractionDigits: 2, maximumFractionDigits: 2,
})

export const money = (value) => value == null ? 'Unavailable' : usd.format(value)
export const dayChange = (value) => value == null ? '—' : percentage.format(value / 100)
export const portfolioLabel = (portfolio) =>
  `${portfolio.symbol} ${portfolio.name} · ${money(portfolio.value)} · ${dayChange(portfolio.day_change_percent)}${portfolio.since_import ? " since import" : ""}`
