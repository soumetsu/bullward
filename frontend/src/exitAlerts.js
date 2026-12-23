/** Protective-exit alerts raised by the server, one row per position alert that was not dismissed. */
export function exitAlertRows(portfolios, dismissed = new Set()) {
  return (portfolios ?? []).flatMap(book => (book.exit_alerts ?? []).map(alert => ({
    key: [alert.id, alert.code, alert.at].join('/'), name: book.name, symbol: alert.symbol,
    contract: alert.contract, message: alert.message, at: Date.parse(alert.at),
  }))).filter(row => !dismissed.has(row.key)).sort((a, b) => b.at - a.at)
}
