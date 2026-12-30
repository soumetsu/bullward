<script setup>
// One list of the corporate actions section. On a phone each row becomes a block with its column names.
defineProps({ label: { type: String, required: true }, columns: { type: Array, required: true }, rows: { type: Array, required: true } })
</script>

<template>
  <div class="ca-scroll" tabindex="0" role="region" :aria-label="label">
    <table class="term-table">
      <thead><tr><th v-for="[key, name] in columns" :key="key" scope="col" class="col-left">{{ name }}</th></tr></thead>
      <tbody>
        <tr v-for="row in rows" :key="row.key" :class="{ 'ca-replaced': row.replaced }">
          <td v-for="[key, name, look] in columns" :key="key" class="col-left" :class="look" :data-label="name" :data-tone="key === 'status' ? row.tone : null">{{ row[key] || '—' }}</td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<style scoped>
.ca-scroll { max-height:320px; overflow:auto; border:1px solid var(--term-border); border-radius:var(--term-radius); }
.ca-scroll:focus-visible { outline:2px solid var(--term-accent); outline-offset:1px; }
td.mono { font-family:var(--term-mono); font-variant-numeric:tabular-nums; }
td.wrap { min-width:180px; white-space:normal; overflow-wrap:anywhere; }
#app .ca-scroll td[data-tone="ok"] { color:var(--term-pos); }
#app .ca-scroll td[data-tone="warn"] { color:var(--term-warn); }
#app .ca-scroll td[data-tone="bad"] { color:var(--term-neg); }
#app .ca-scroll .ca-replaced td { color:var(--term-text-muted); }
@media (max-width: 640px) {
  .ca-scroll { max-height:60vh; }
  .ca-scroll :is(table, tbody, tr, td) { display:block; }
  .ca-scroll thead { position:absolute; width:1px; height:1px; overflow:hidden; clip-path:inset(50%); }
  #app .ca-scroll tr { height:auto; padding:6px 0; border-top:1px solid var(--term-border); }
  #app .ca-scroll td { display:grid; grid-template-columns:96px minmax(0, 1fr); gap:8px; min-width:0; padding:3px 10px; border-top:0; white-space:normal; overflow-wrap:anywhere; }
  .ca-scroll td::before { content:attr(data-label); color:var(--term-text-muted); font-family:'Segoe UI', system-ui, sans-serif; font-size:11px; }
}
</style>
