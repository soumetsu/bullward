/**
 * "/" outside text fields, or Ctrl+K (⌘K) anywhere, goes to the ticker search of the chart page. The key keeps its usual
 * meaning on a page without that search, and while a window lies over the page. A closed drawer stays in the page unseen,
 * so only a window that takes up space counts.
 */
export function focusTickerSearch(event, page = document) {
  if (event.defaultPrevented || event.repeat || event.altKey) return false
  const command = event.ctrlKey !== event.metaKey && !event.shiftKey && event.key?.toLowerCase() === 'k'
  const typing = event.target?.closest?.('input, textarea, select, [contenteditable="true"]')
  if (!command && (event.key !== '/' || event.ctrlKey || event.metaKey || typing)) return false
  const field = page.getElementById('chart-ticker')
  if (!field || field.disabled) return false
  if ([...page.querySelectorAll('[aria-modal="true"]')].some(item => item.getClientRects().length)) return false
  event.preventDefault()
  field.focus()
  return true
}
