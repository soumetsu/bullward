<script setup>
import { computed } from 'vue'
import { asOfText, moneyText } from '../liveAccounts'
import ShowMore from './ShowMore.vue'

const props = defineProps({ rows: Array, error: String, broker: Boolean })
const FIRST = 5
const newest = computed(() => [...(props.rows ?? [])].reverse())
const pages = computed(() => [newest.value.slice(0, FIRST), newest.value.slice(FIRST)].filter(page => page.length))
const sources = { marks: 'Stored prices', partial: 'Partial', broker: 'Broker' }
</script>

<template>
  <section class="term-shell" aria-label="Daily totals" data-testid="live-history">
    <header class="term-header"><h2>Daily totals</h2>
      <small>{{ broker ? 'Saved when you refresh this account.' : 'Saved when you open this account.' }} Money you move in or out changes them too.</small></header>
    <p v-if="error" class="live-empty" role="alert">{{ error }}</p>
    <p v-else-if="!rows" class="live-empty" role="status">Loading…</p>
    <p v-else-if="!rows.length" class="live-empty">No totals saved yet.</p>
    <component :is="index ? ShowMore : 'div'" v-for="(page, index) in pages" v-else :key="index" class="live-history-page"
               v-bind="index ? { storageKey: 'live-history', label: page.length + ' earlier days' } : {}">
      <div class="table-scroll"><table class="live-table">
        <thead><tr><th scope="col">Day</th><th scope="col">Total</th><th v-if="!broker" scope="col">Cash</th><th v-if="!broker" scope="col">Positions</th><th scope="col">Based on</th><th scope="col">As of</th></tr></thead>
        <tbody><tr v-for="row in page" :key="row.day"><th scope="row">{{ row.day }}</th><td>{{ moneyText(row.equity) }}</td>
          <td v-if="!broker">{{ moneyText(row.cash) }}</td><td v-if="!broker">{{ moneyText(row.positions_value) }}</td>
          <td>{{ sources[row.source] ?? 'Unknown' }}</td><td>{{ asOfText(row.as_of) }}</td></tr></tbody>
      </table></div>
    </component>
  </section>
</template>
