<script setup>
import { computed } from 'vue'
import { accountAutomationRows, automationCounts } from '../accounts.js'
import AutomationBadge from './AutomationBadge.vue'

const props = defineProps({ portfolios: { type: Array, default: () => [] }, profileId: String,
  selected: String, disabled: Boolean })
const emit = defineEmits(['select'])
const rows = computed(() => accountAutomationRows(props.portfolios, props.profileId))
const count = computed(() => automationCounts(props.portfolios.filter(p => p.profile_id === props.profileId)))
</script>

<template>
  <section v-if="rows.length" class="panel tool-panel account-automations" aria-label="Account automations"
           data-testid="account-automations">
    <h2>Account automations <AutomationBadge :counts="count"/></h2>
    <ul>
      <li v-for="row in rows" :key="row.id" :data-book="row.id">
        <button type="button" :aria-current="row.id === selected ? 'true' : undefined" :disabled="disabled"
                @click="emit('select', row.id)">
          <span class="account-run-name">{{ row.name }} <AutomationBadge :automation="row.automation"/></span>
          <span>{{ row.stateLabel }}<template v-if="row.nextOpen"> · {{ row.nextOpen }}</template></span>
          <small class="account-run-tickers" :title="row.tickers">{{ row.tickers }}</small>
          <small>{{ row.sinceImport ? 'Since import' : 'Today' }} {{ row.pnl }} · {{ row.change }}</small>
        </button>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.account-automations h2 { display:flex; align-items:center; gap:.6rem; }
.account-automations ul { list-style:none; padding:0; margin:.5rem 0 0; }
.account-automations li + li { border-top:1px solid var(--term-border); }
.account-automations button {
  display:grid; width:100%; grid-template-columns:minmax(0, 1fr) minmax(0, 1.5fr) minmax(0,1fr) auto;
  align-items:center; gap:.6rem; border:0; padding:.55rem; text-align:left; background:transparent;
}
.account-automations button[aria-current=true] { box-shadow:inset 2px 0 var(--term-accent); }
.account-run-name,.account-run-tickers { overflow:hidden; white-space:nowrap; text-overflow:ellipsis; }
@media (max-width:580px) {
  .account-automations button { grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:.35rem; }
}
</style>
