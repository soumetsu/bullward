<script setup>
// The positions that automation made: those it still looks after, and those that are the owner's by now. `rows` null: not readable.
import { computed } from 'vue'
import { asOfText } from '../liveAccounts'
import { madeText } from '../liveAutomation'

const props = defineProps({ rows: { type: Array, default: undefined }, killed: Boolean, mode: String })          // mode: of the kill switch
/** Only a halt stops automation's own sales. */
const halted = computed(() => props.killed && props.mode !== 'kill_new_risk')
</script>

<template>
  <div v-if="rows !== undefined" class="live-made" role="group" aria-label="Positions made by automation" data-testid="live-made">
    <strong>Positions made by automation</strong>
    <p v-if="rows === null">They could not be read. Look at your positions at the broker.</p>
    <p v-else-if="!rows.length">None.</p>
    <ul v-else><li v-for="row in rows" :key="row.lot" :data-automation="row.automation"><b>{{ madeText(row) }}</b> · {{ row.name }} <span class="live-chip" :data-tone="row.automation && halted ? 'bad' : 'warn'">{{ row.automation ? halted ? 'Automation stopped' : 'Automation' : row.lost ? 'Automation lost track' : 'Yours now' }}</span>
      <small>Bought {{ asOfText(row.bought_at) }}. {{ row.text }}{{ !row.automation || !killed ? '' : halted ? ' Automation does not sell it while the switch is on, also not before the close.' : ' Automation still sells it by its rules, also before the close.' }}</small></li></ul>
  </div>
</template>

<style>
.live-made { display:grid; gap:4px; padding:8px 12px; border:1px solid var(--term-warn-border); border-radius:var(--term-radius); background:var(--term-warn-soft); color:var(--term-text); font-size:12.5px; line-height:1.45; }
.live-made p { margin:0; }
.live-made ul { display:grid; gap:6px; margin:0; padding:0; list-style:none; }
#app .live-made small { display:block; margin:0; color:var(--term-text); }
#app .live-table tr[data-made] :is(th, td) { background:var(--term-warn-soft); }
#app .live-table tr[data-made] th[scope="row"] { box-shadow:inset 3px 0 0 var(--term-warn-border); }
</style>
