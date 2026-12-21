<script>
// Renders chat answers through the tested safe Markdown subset (../chatMarkdown.js); never v-html.
import { computed, defineComponent, h } from 'vue'
import { parseMarkdown, renderMarkdown } from '../chatMarkdown'

export default defineComponent({
  name: 'MarkdownText',
  props: { text: { type: String, default: '' }, tickers: { type: Array, default: () => [] } },
  emits: ['ticker'],
  setup(props, { emit }) {
    const blocks = computed(() => parseMarkdown(props.text, { tickers: props.tickers }))
    return () => h('div', { class: 'md' }, renderMarkdown(blocks.value, { onTicker: (symbol, event) => emit('ticker', symbol, event) }))
  },
})
</script>

<style scoped>
.md { display: grid; gap: 6px; min-width: 0; }
.md :deep(p) { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.md :deep(ul), .md :deep(ol) { margin: 0; padding-left: 1.3rem; }
.md :deep(li) { margin: 2px 0; white-space: pre-wrap; }
.md :deep(code) { font: .85em var(--term-mono, ui-monospace, monospace); background: var(--term-surface-alt, #f3f5f7); border: 1px solid var(--term-border, #d5dce2); border-radius: 2px; padding: 0 3px; }
.md :deep(pre.md-code) { margin: 0; padding: 8px 10px; overflow: auto; max-height: 18rem; background: var(--term-surface-alt, #f3f5f7); border: 1px solid var(--term-border, #d5dce2); border-radius: var(--term-radius, 3px); }
.md :deep(pre.md-code code) { border: 0; padding: 0; background: none; }
.md :deep(.md-table) { overflow-x: auto; }
.md :deep(table) { border-collapse: collapse; font-size: .85rem; font-variant-numeric: tabular-nums; }
.md :deep(th), .md :deep(td) { border: 1px solid var(--term-border, #d5dce2); padding: 3px 8px; text-align: left; }
.md :deep(th) { font: 700 .72rem var(--term-mono, ui-monospace, monospace); letter-spacing: .04em; text-transform: uppercase; color: var(--term-text-muted, #52606d); }
.md :deep(.md-ticker) { font-family: var(--term-mono, ui-monospace, monospace); font-weight: 600; color: var(--term-accent, #1d4ed8); text-decoration: none; border-bottom: 1px dotted currentColor; }
.md :deep(.md-ticker:hover) { color: var(--term-accent-hover, #1e40af); }
</style>
