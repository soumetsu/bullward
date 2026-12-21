/**
 * Safe Markdown subset for chat answers.
 *
 * Model text is parsed into a small tree of plain objects and rendered with Vue `h()` vnodes, never `v-html`:
 * every string ends up as a text node or a whitelisted attribute value, so `<script>`, event-handler attributes
 * and quotes in model text stay inert. Links render only for absolute http(s) URLs; anything else (javascript:,
 * data:, relative or malformed URLs) is shown as plain text. Ticker links are built locally from a validated
 * symbol, never from model-supplied URLs.
 *
 * Supported: paragraphs, #–#### headings, - / * / + bullet lists, 1. / 1) numbered lists, ``` fenced code,
 * | pipe | tables |, **bold**, *italic*, `code`, [text](https://…), $TICKER cashtags and bare tickers that the
 * caller lists as known (current chart, holdings, tool results).
 */
import { h } from 'vue'
import { routeHref } from './routes.js'

const MAX_INPUT = 20_000
const MAX_TABLE_COLUMNS = 12
const MAX_TABLE_ROWS = 60
const MAX_DEPTH = 4
const TICKER = /^[A-Z][A-Z0-9]{0,5}(?:\.[A-Z])?$/
// Order matters: code spans first so markup inside them stays literal.
const INLINE = /(`+)([^`]+?)\1|\*\*(.+?)\*\*|\*([^*\s](?:[^*]*?[^*\s])?)\*|\[([^\]\n]{1,200})\]\(([^()\s]{1,500})\)|\$([A-Z][A-Z0-9]{0,5}(?:\.[A-Z])?)(?![A-Za-z0-9])/g
const BARE_TICKER = /(?<![A-Za-z0-9$.])([A-Z][A-Z0-9]{1,5}(?:\.[A-Z])?)(?![A-Za-z0-9])/g
const FENCE = /^\s{0,3}(```|~~~)/
const HEADING = /^\s{0,3}(#{1,4})\s+(.*?)\s*#*\s*$/
const BULLET = /^\s{0,3}[-*+]\s+(.*)$/
const NUMBERED = /^\s{0,3}\d{1,3}[.)]\s+(.*)$/
const TABLE_RULE = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/

/** Absolute http(s) URL with no whitespace, quotes or angle brackets; otherwise null. */
export function safeHref(value) {
  const raw = String(value ?? '').trim()
  if (!/^https?:\/\/[^\s"'<>`\\]+$/i.test(raw)) return null
  try {
    const url = new URL(raw)
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return null
    if (url.username || url.password) return null
    return url.href
  } catch {
    return null
  }
}

export function normalizeTickers(values) {
  const known = new Set()
  for (const value of values ?? []) {
    const symbol = String(value ?? '').trim().toUpperCase()
    if (symbol.length >= 2 && TICKER.test(symbol)) known.add(symbol)
  }
  return known
}

function textWithTickers(text, known) {
  if (!known.size || !text) return text ? [{ type: 'text', text }] : []
  const nodes = []
  let last = 0
  for (const match of text.matchAll(BARE_TICKER)) {
    if (!known.has(match[1])) continue
    if (match.index > last) nodes.push({ type: 'text', text: text.slice(last, match.index) })
    nodes.push({ type: 'ticker', symbol: match[1], text: match[1] })
    last = match.index + match[0].length
  }
  if (last < text.length) nodes.push({ type: 'text', text: text.slice(last) })
  return nodes
}

export function parseInline(text, known = new Set(), depth = 0) {
  const source = String(text ?? '')
  if (depth >= MAX_DEPTH) return source ? [{ type: 'text', text: source }] : []
  const nodes = []
  let last = 0
  for (const match of source.matchAll(INLINE)) {
    if (match.index > last) nodes.push(...textWithTickers(source.slice(last, match.index), known))
    const [whole, , code, strong, em, label, href, cashtag] = match
    if (code !== undefined) nodes.push({ type: 'icode', text: code.trim() || code })
    else if (strong !== undefined) nodes.push({ type: 'strong', children: parseInline(strong, known, depth + 1) })
    else if (em !== undefined) nodes.push({ type: 'em', children: parseInline(em, known, depth + 1) })
    else if (label !== undefined) {
      const safe = safeHref(href)
      const children = parseInline(label, new Set(), depth + 1)
      // An unsafe target keeps only its visible label; the URL itself is dropped.
      nodes.push(safe ? { type: 'link', href: safe, children } : { type: 'span', children })
    } else if (cashtag !== undefined) nodes.push({ type: 'ticker', symbol: cashtag, text: whole })
    last = match.index + whole.length
  }
  if (last < source.length) nodes.push(...textWithTickers(source.slice(last), known))
  return nodes
}

function splitRow(line) {
  let row = line.trim()
  if (row.startsWith('|')) row = row.slice(1)
  if (row.endsWith('|') && !row.endsWith('\\|')) row = row.slice(0, -1)
  return row.split(/(?<!\\)\|/).map(cell => cell.replace(/\\\|/g, '|').trim()).slice(0, MAX_TABLE_COLUMNS)
}

function startsBlock(line, next) {
  return FENCE.test(line) || HEADING.test(line) || BULLET.test(line) || NUMBERED.test(line) ||
    (line.includes('|') && next !== undefined && TABLE_RULE.test(next) && next.includes('-'))
}

/** Parse Markdown text into blocks. `tickers` lists symbols that may be linked when written bare. */
export function parseMarkdown(text, { tickers = [] } = {}) {
  const known = tickers instanceof Set ? tickers : normalizeTickers(tickers)
  const lines = String(text ?? '').slice(0, MAX_INPUT).replace(/\r\n?/g, '\n').split('\n')
  const blocks = []
  let i = 0
  while (i < lines.length) {
    const line = lines[i]
    if (!line.trim()) { i += 1; continue }
    const fence = line.match(FENCE)
    if (fence) {
      const body = []
      i += 1
      while (i < lines.length && !lines[i].trimStart().startsWith(fence[1])) body.push(lines[i++])
      i += 1
      blocks.push({ type: 'code', text: body.join('\n') })
      continue
    }
    const heading = line.match(HEADING)
    if (heading) {
      blocks.push({ type: 'heading', level: heading[1].length, children: parseInline(heading[2], known) })
      i += 1
      continue
    }
    if (line.includes('|') && i + 1 < lines.length && TABLE_RULE.test(lines[i + 1]) && lines[i + 1].includes('-')) {
      const header = splitRow(line)
      const rows = []
      i += 2
      while (i < lines.length && lines[i].includes('|') && lines[i].trim()) {
        if (rows.length < MAX_TABLE_ROWS) rows.push(splitRow(lines[i]))
        i += 1
      }
      blocks.push({
        type: 'table',
        header: header.map(cell => parseInline(cell, known)),
        rows: rows.map(row => header.map((_, column) => parseInline(row[column] ?? '', known))),
      })
      continue
    }
    const list = line.match(BULLET) ? ['ul', BULLET] : line.match(NUMBERED) ? ['ol', NUMBERED] : null
    if (list) {
      const [type, pattern] = list
      const items = []
      while (i < lines.length) {
        const item = lines[i].match(pattern)
        if (item) items.push(item[1])
        else if (lines[i].trim() && /^\s{2,}\S/.test(lines[i]) && items.length) items[items.length - 1] += '\n' + lines[i].trim()
        else break
        i += 1
      }
      blocks.push({ type, items: items.map(item => parseInline(item, known)) })
      continue
    }
    const paragraph = [line]
    i += 1
    while (i < lines.length && lines[i].trim() && !startsBlock(lines[i], lines[i + 1])) paragraph.push(lines[i++])
    blocks.push({ type: 'paragraph', children: parseInline(paragraph.join('\n'), known) })
  }
  return blocks
}

/** Plain text of a parsed tree (used for tests and accessible labels). */
export function plainText(nodes) {
  return (nodes ?? []).map(node => node.text ?? plainText(node.children)).join('')
}

function inlineVNodes(nodes, options) {
  return nodes.map((node) => {
    switch (node.type) {
      case 'text': return node.text
      case 'icode': return h('code', node.text)
      case 'strong': return h('strong', inlineVNodes(node.children, options))
      case 'em': return h('em', inlineVNodes(node.children, options))
      case 'span': return h('span', inlineVNodes(node.children, options))
      case 'link':
        return h('a', { href: node.href, target: '_blank', rel: 'noopener noreferrer nofollow' },
          inlineVNodes(node.children, options))
      case 'ticker':
        return h('a', {
          class: 'md-ticker', href: routeHref('live', { symbol: node.symbol }), 'data-ticker': node.symbol,
          title: `Open ${node.symbol} on the live chart`,
          onClick: options.onTicker ? (event) => options.onTicker(node.symbol, event) : undefined,
        }, node.text)
      default: return ''
    }
  })
}

/** Vue vnodes for parsed blocks. `onTicker(symbol, event)` handles ticker link clicks. */
export function renderMarkdown(blocks, options = {}) {
  return blocks.map((block) => {
    switch (block.type) {
      case 'heading': return h('p', { class: 'md-heading' }, h('strong', inlineVNodes(block.children, options)))
      case 'code': return h('pre', { class: 'md-code' }, h('code', block.text))
      case 'ul':
      case 'ol': return h(block.type, block.items.map(item => h('li', inlineVNodes(item, options))))
      case 'table':
        return h('div', { class: 'md-table' }, h('table', [
          h('thead', h('tr', block.header.map(cell => h('th', { scope: 'col' }, inlineVNodes(cell, options))))),
          h('tbody', block.rows.map(row => h('tr', row.map(cell => h('td', inlineVNodes(cell, options)))))),
        ]))
      default: return h('p', inlineVNodes(block.children, options))
    }
  })
}
