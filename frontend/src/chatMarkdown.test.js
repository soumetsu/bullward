import assert from 'node:assert/strict'
import { test } from 'node:test'
import { h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { parseMarkdown, parseInline, plainText, renderMarkdown, safeHref } from './chatMarkdown.js'

const html = (text, options = {}) => renderToString(h('div', renderMarkdown(parseMarkdown(text, options), options)))

test('renders the supported Markdown subset', async () => {
  const output = await html([
    '### Summary', '', 'The **choice** is *wait* with `RSI 48`.', '',
    '- first', '- second', '', '1. one', '2. two', '',
    '| Field | Value |', '| --- | --- |', '| Proposal | wait |', '',
    '```', 'a < b', '```',
  ].join('\n'))
  assert.match(output, /<p class="md-heading"><strong>Summary<\/strong><\/p>/)
  assert.match(output, /<strong>choice<\/strong> is <em>wait<\/em> with <code>RSI 48<\/code>/)
  assert.match(output, /<ul><li>first<\/li><li>second<\/li><\/ul>/)
  assert.match(output, /<ol><li>one<\/li><li>two<\/li><\/ol>/)
  assert.match(output, /<th scope="col">Field<\/th>.*<td>Proposal<\/td><td>wait<\/td>/s)
  assert.match(output, /<pre class="md-code"><code>a &lt; b<\/code><\/pre>/)
})

test('script tags and raw HTML stay inert text', async () => {
  const output = await html('<script>alert(1)</script> and <img src=x onerror=alert(1)> **<b>bold</b>**')
  assert.doesNotMatch(output, /<script|<img|<b>/i)
  assert.match(output, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/)
  assert.match(output, /&lt;img src=x onerror=alert\(1\)&gt;/)
  assert.match(output, /<strong>&lt;b&gt;bold&lt;\/b&gt;<\/strong>/)
})

test('javascript:, data: and relative links never become anchors', async () => {
  for (const target of ['javascript:alert(1)', 'javascript:alert`1`', 'JaVaScRiPt:void(0)', 'data:text/html,x',
    '//evil.example', '/api/admin', 'vbscript:x']) {
    const output = await html(`[click](${target})`)
    assert.doesNotMatch(output, /<a /, target)
    assert.doesNotMatch(output, /href=/, target)
  }
  assert.equal(safeHref('javascript:alert(1)'), null)
  assert.equal(safeHref('https://user:pw@example.com/'), null)
  assert.equal(safeHref('https://example.com/a b'), null)
  assert.equal(safeHref('https://example.com/docs'), 'https://example.com/docs')
})

test('quotes in URLs and text cannot inject attributes', async () => {
  const injected = await html('[x](https://example.com/"onmouseover="alert(1))')
  assert.doesNotMatch(injected, /onmouseover="/)
  const quoted = await html('A "quoted" \'value\' with onclick="alert(1)"')
  assert.doesNotMatch(quoted, /onclick="alert/)
  assert.match(quoted, /&quot;quoted&quot;/)
  const safe = await html('[docs](https://example.com/?q=1&x=2)')
  assert.match(safe, /<a href="https:\/\/example.com\/\?q=1&amp;x=2" target="_blank" rel="noopener noreferrer nofollow">docs<\/a>/)
})

test('cashtags and known bare tickers link to the live chart; other capitals stay text', async () => {
  const nodes = parseInline('Buy $NVDA? SPY held, but WAIT and RSI are not tickers. BRK.B too.', new Set(['SPY', 'BRK.B']))
  const tickers = nodes.filter(node => node.type === 'ticker').map(node => node.symbol)
  assert.deepEqual(tickers, ['NVDA', 'SPY', 'BRK.B'])
  assert.equal(plainText(nodes), 'Buy $NVDA? SPY held, but WAIT and RSI are not tickers. BRK.B too.')
  const output = await html('Compare $AAPL', { tickers: [] })
  assert.match(output, /<a class="md-ticker" href="\/\?source=live&amp;symbol=AAPL" data-ticker="AAPL"/)
  const coded = parseMarkdown('`SPY` stays code', { tickers: ['SPY'] })[0].children
  assert.deepEqual(coded[0], { type: 'icode', text: 'SPY' })
})

test('ticker clicks call the handler and tables stay bounded', async () => {
  let clicked = ''
  const [paragraph] = renderMarkdown(parseMarkdown('See $QQQ'), { onTicker: symbol => { clicked = symbol } })
  paragraph.children[1].props.onClick({})
  assert.equal(clicked, 'QQQ')
  const wide = '|' + Array.from({ length: 30 }, (_, i) => `c${i}`).join('|') + '|\n|' + '--|'.repeat(30)
  const [table] = parseMarkdown(wide)
  assert.equal(table.header.length, 12)
})
