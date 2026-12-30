<script setup>
import { computed, ref, watch } from 'vue'
import { formatMoney, formatPct, points, toneOf } from '../simLab'

const props = defineProps({ report: { type: Object, required: true } })
const index = ref(0)
watch(() => props.report, report => { index.value = Math.max(0, report.rolling.length - 1) }, { immediate: true })
const focus = computed(() => props.report.rolling[index.value])
const labels = {
  coverage: 'Complete data', five_years: '5 full years', excess_cagr: 'Annual lead ≥ 1 pp',
  consistency: 'Win ≥ 70% of periods', drawdown: 'Drawdown ≤ SPY and ≤ 20%',
}
const status = computed(() => ({meets_targets:'Meets historical targets', below_targets:'Below targets',
  insufficient_data:'Insufficient evidence'})[props.report.status])
const scale = computed(() => Math.max(1, ...props.report.rolling.map(w => Math.abs(w.excess_pp))))
</script>
<template>
  <section class="proof" aria-label="SPY benchmark" data-testid="spy-evidence">
    <header><h3>Beat SPY <span>· {{ report.sessions }} sessions</span></h3><strong>{{ status }}</strong></header>
    <p>Historical research · SPY includes reinvested distributions where available. Costs are included before tax.</p>
    <div class="reading">
      <div><span>Strategy return</span><b :class="toneOf(report.return_pct)">{{ formatPct(report.return_pct) }}</b></div>
      <div><span>SPY return</span><b>{{ formatPct(report.spy_return_pct) }}</b></div>
      <div><span>Annual lead</span><b :class="toneOf(report.excess_cagr_pp)">{{ points(report.excess_cagr_pp) }}</b></div>
      <div><span>3-year wins</span><b>{{ report.rolling_count ? report.rolling_wins + ' / ' + report.rolling_count : '—' }}</b></div>
    </div>
    <table>
      <thead><tr><th>Measure</th><th>Strategy</th><th>SPY</th></tr></thead>
      <tbody>
        <tr><td>Compounded annual return</td><td>{{ formatPct(report.cagr_pct) }}</td><td>{{ formatPct(report.spy_cagr_pct) }}</td></tr>
        <tr><td>Worst closing drawdown</td><td>{{ formatPct(-report.drawdown_pct) }}</td><td>{{ formatPct(-report.spy_drawdown_pct) }}</td></tr>
        <tr v-if="report.tax_scenario"><td>Net gain after flat {{ (report.tax_scenario.rate * 100).toFixed(0) }}% tax scenario</td>
          <td>{{ formatMoney(report.tax_scenario.portfolio.after_tax) }}</td><td>{{ formatMoney(report.tax_scenario.spy.after_tax) }}</td></tr>
      </tbody>
    </table>
    <p>SPY price only {{ formatPct(report.spy_price_return_pct) }} · Volatility-matched SPY and cash {{ formatPct(report.risk_matched_return_pct) }} (descriptive)</p>
    <div v-if="focus" class="timeline">
      <header><strong>Rolling three-year lead</strong><span>{{ report.rolling_win_pct.toFixed(1) }}% won</span></header>
      <div class="bars" aria-hidden="true">
        <i v-for="(row, i) in report.rolling" :key="row.end" :class="{below: !row.won, highlight: i===index}"
          @mouseenter="index = i" :style="{ height: Math.max(1, 48*Math.abs(row.excess_pp)/scale)+'%', alignSelf: row.won ? 'end':'start' }"></i>
      </div>
      <input v-model.number="index" type="range" min="0" :max="report.rolling.length-1" aria-label="Period ending" :aria-valuetext="focus.end">
      <p>Through {{ focus.end }} · Strategy {{ formatPct(focus.return_pct) }} · SPY {{ formatPct(focus.spy_return_pct) }} · <b :class="toneOf(focus.excess_pp)">{{ points(focus.excess_pp) }}</b></p>
    </div>
    <div class="checks"><span v-for="(ok, key) in report.checks" :key="key" :class="{gain:ok}">{{ ok ? '✓' : '○' }} {{ labels[key] || key }}</span></div>
    <details v-if="report.blockers?.length">
      <summary>Incomplete coverage · {{ report.blockers.length }} issues. Results are provisional.</summary>
      <ul><li v-for="reason in report.blockers" :key="reason">{{ reason }}</li></ul>
    </details>
  </section>
</template>
<style scoped>
.proof { font-variant-numeric:tabular-nums; margin:14px 0; font-size:13px; }
header,.checks { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:8px 15px }
h3 { margin:0; font-size:17px }
span,p { color:var(--term-text-muted); font-size:12px; font-weight:400 }
.reading { display:grid; grid-template-columns:repeat(auto-fit,minmax(125px,1fr)); background:var(--term-surface-alt); gap:14px; padding:14px; border-radius:6px }
.reading b { display:block; margin-top:4px; font-size:20px }
table { width:100%; border-collapse:collapse; margin:10px 0 }
td,th { padding:7px 5px; text-align:right; font-size:12px; white-space:normal; border-bottom:1px solid var(--term-border) }
td:first-child,th:first-child { text-align:left }
.checks { justify-content:flex-start }
.timeline { margin:16px 0 }
.bars { display:flex; position:relative; height:96px; gap:1px; background:linear-gradient(transparent 49.5%,var(--term-border) 49.5% 50.5%,transparent 50.5%) }
.bars i { flex:1; background:#16947d; margin-bottom:0; position:relative; bottom:50% }
.bars i.below { bottom:auto; top:50%; background:#cf6158 }
.bars .highlight { outline:2px solid var(--term-text) }
input { width:100%; padding:0; cursor:ew-resize }
summary { cursor:pointer; margin-top:12px; color:var(--term-text) }
ul { max-height:140px; overflow:auto; line-height:1.6 }
</style>
