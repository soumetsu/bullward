<script setup>
import ExplainButton from './ExplainButton.vue'
import ShowMore from './ShowMore.vue'
import { computed, ref, watch } from 'vue'
import { createChart, LineSeries } from 'lightweight-charts'
import BullChart from './BullChart.vue'
import { chartEngine } from '../chartPreference'
import { postJson, putJson, requestJson } from '../api'
import { getHorizon } from '../horizons'

const props = defineProps({ run: Object, profile: String, book: String, webull: Boolean, guidedLocked: Boolean, lossReason: String })
const emit = defineEmits(['changed'])
const history = ref(null)
const edit = ref(null)
const templates = ref([])
const selected = ref('')
const name = ref('')
const error = ref('')
const busy = ref(false)
const chartHost = ref(null)
const endpoint = computed(() => props.run && '/api/paper/automation/' + encodeURIComponent(props.run.id))
const profileEndpoint = computed(() => props.profile && '/api/profiles/' + encodeURIComponent(props.profile) + '/automation')
const currency = new Intl.NumberFormat(undefined, { style: 'currency', currency: 'USD' })
const money = value => value == null ? '—' : currency.format(value)
const percentage = value => value == null ? '—' : value.toFixed(2) + '%'
const asPercent = value => value == null ? '' : value * 100
const fromPercent = value => value === '' ? null : Number(value) / 100
const lifecycle = computed(() => ({ running: 'Running', waiting_open: 'Waiting for the open', paused: 'Paused', stopped: 'Stopped' })[props.run?.state])
const today = computed(() => history.value?.days?.find(day => !day.final))
let sequence = 0

function adopt(payload) {
  history.value = payload
  const setup = payload?.settings
  edit.value = setup?.symbols ? {
    ...setup,
    horizon_choice: setup.horizon_mode === 'auto' ? 'auto' : (setup.horizon || ''),
    allow_overnight: setup.allow_overnight ?? (setup.horizon_mode === 'auto' || setup.horizon === 'swing'),
    option_expiry_cutoff: 'day_before',
    small_portfolio_options_override: Boolean(setup.small_portfolio_options_override),
    symbols: setup.symbols.join(', '), daily_loss: asPercent(setup.daily_loss),
    account_daily_loss: asPercent(setup.account_daily_loss), max_positions: setup.max_positions ?? 5,
    max_position_pct: asPercent(setup.max_position_pct ?? .20),
    pre_open_minutes: setup.pre_open_minutes ?? 15, max_daily_switches: setup.max_daily_switches ?? 2,
    swing_min_sessions: setup.swing_min_sessions ?? 3, intraday_hold_to_close: setup.intraday_hold_to_close ?? true,
    expectancy_margin: asPercent(setup.expectancy_margin ?? .10), fit_margin: asPercent(setup.fit_margin ?? .10),
  } : null
}

async function load() {
  const ticket = ++sequence
  try {
    const [details, saved] = await Promise.all([
      endpoint.value ? requestJson(endpoint.value + '/history') : null,
      profileEndpoint.value ? requestJson(profileEndpoint.value + '/templates') : { templates: [] },
    ])
    if (ticket !== sequence) return
    adopt(details)
    templates.value = saved.templates
    if (!templates.value.some(item => item.id === selected.value)) selected.value = ''
  } catch (cause) {
    if (ticket === sequence) error.value = cause.message
  }
}

watch([endpoint, profileEndpoint], () => {
  sequence++
  error.value = ''
  history.value = null
  edit.value = null
  load()
}, { immediate: true })

// The header shows net result and the loss limit while history is collapsed, so refresh those
// figures when the run changes state. The settings form and its version are left as they are.
watch(() => props.run?.state, async (state, previous) => {
  if (!previous || !state || !endpoint.value) return
  const ticket = sequence
  try {
    const { days, track_record } = await requestJson(endpoint.value + '/history')
    if (ticket === sequence && history.value) history.value = { ...history.value, days, track_record }
  } catch (cause) {
    if (ticket === sequence) error.value = cause.message
  }
})

// The same cumulative curves for Bullward's engine (the TradingView chart below stays for that engine choice).
const curveLines = computed(() => {
  const days = (history.value?.days ?? []).filter(day => day.final).slice().reverse()
  if (days.length < 2) return []
  return [['return_pct', '#5587ca', 'Portfolio'], ['spy_return_pct', '#9298a4', 'SPY']].map(([field, color, name]) => {
    let equity = 1
    const points = []
    for (const day of days) {
      const change = day.metrics[field]
      if (change == null) continue
      equity *= 1 + change / 100
      points.push({ time: Date.parse(day.session + 'T00:00:00Z') / 1000, value: (equity - 1) * 100 })
    }
    return { id: field, name, color, width: 2, points }
  }).filter(line => line.points.length)
})
const curvePercent = value => value.toFixed(2) + '%'

watch([chartHost, history], ([host, payload], _, cleanup) => {
  const days = (payload?.days ?? []).filter(day => day.final).slice().reverse()
  if (!host || days.length < 2) return
  const textColor = getComputedStyle(host).color
  const chart = createChart(host, {
    autoSize: true, height: 160, layout: { background: { color: 'transparent' }, textColor },
    grid: { vertLines: { visible: false }, horzLines: { visible: false } },
  })
  const theme = new MutationObserver(() => {
    chart.applyOptions({ layout: { textColor: getComputedStyle(host).color } })
  })
  theme.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
  cleanup(() => { theme.disconnect(); chart.remove() })
  for (const [field, color] of [['return_pct', '#5587ca'], ['spy_return_pct', '#9298a4']]) {
    const line = chart.addSeries(LineSeries, { color, lineWidth: 2, priceFormat: { type: 'percent' } })
    let equity = 1
    line.setData(days.map(day => {
      const change = day.metrics[field]
      if (change == null) return { time: day.session }
      equity *= 1 + change / 100
      return { time: day.session, value: (equity - 1) * 100 }
    }))
  }
  chart.timeScale().fitContent()
}, { flush: 'post' })

async function action(work) {
  busy.value = true
  error.value = ''
  try {
    await work()
    emit('changed')
    await load()
  } catch (cause) {
    error.value = cause.message
  } finally {
    busy.value = false
  }
}

function save() {
  const data = edit.value
  const isAutoHorizon = data.horizon_choice === 'auto'
  const payload = {
    expected_version: history.value.version,
    symbols: [...new Set(data.symbols.toUpperCase().split(/[\s,]+/).filter(Boolean))],
    horizon_mode: isAutoHorizon ? 'auto' : 'pinned',
    horizon: isAutoHorizon ? undefined : (data.horizon_choice || undefined),
    allow_overnight: Boolean(data.allow_overnight),
    option_expiry_cutoff: 'day_before',
    small_portfolio_options_override: Boolean(data.options && data.small_portfolio_options_override),
    interval: data.interval, risk_level: data.risk_level,
    options: data.options, mixed: data.options && data.mixed, ai_review: data.ai_review,
    daily_loss: fromPercent(data.daily_loss), account_daily_loss: fromPercent(data.account_daily_loss),
    max_positions: data.max_positions, max_position_pct: fromPercent(data.max_position_pct),
    pre_open_minutes: data.pre_open_minutes, max_daily_switches: data.max_daily_switches,
    swing_min_sessions: data.swing_min_sessions, intraday_hold_to_close: data.intraday_hold_to_close,
    expectancy_margin: fromPercent(data.expectancy_margin), fit_margin: fromPercent(data.fit_margin),
  }
  return action(() => putJson(endpoint.value + '/settings', payload))
}

function templateAction(kind) {
  const url = profileEndpoint.value + '/templates'
  if (kind === 'save') return action(() => postJson(url, { name: name.value, run: props.run.id }))
  const item = url + '/' + selected.value
  if (kind === 'rename') return action(() => putJson(item, { name: name.value }))
  if (kind === 'start') return action(() => postJson(item + '/start', { book: props.book, webull_paper: props.webull }))
  return action(async () => {
    const response = await fetch(item, { method: 'DELETE' })
    if (!response.ok) throw new Error('Could not delete template.')
  })
}
</script>

<template>
  <section class="panel tool-panel standing-automation">
    <header class="standing-heading">
      <h3>Standing automation <ExplainButton term="standing automation" section="Standing automation settings" /></h3>
      <span v-if="lifecycle">{{ lifecycle }}</span>
      <strong v-if="history?.days.length"
              :class="{ 'positive-change': history.track_record.net_pnl > 0, 'negative-change': history.track_record.net_pnl < 0 }">
        Net {{ money(history.track_record.net_pnl) }}
      </strong>
    </header>
    <p v-if="run?.next_open">Next open {{ new Date(run.next_open).toLocaleString() }}</p>
    <p v-if="lossReason || today?.metrics?.loss_limit_hit" class="standing-loss" role="status">
      Daily loss limit reached. {{ lossReason }} Exits remain active.
    </p>
    <p v-if="error" role="alert">{{ error }}</p>
    <div v-if="profileEndpoint" class="standing-actions">
      <button type="button" :disabled="busy" @click="action(() => postJson(profileEndpoint + '/pause-all', {}))">Pause all automations</button>
    </div>
    <ShowMore v-if="history" storage-key="standing-history" label="History" data-testid="standing-history-disclosure" v-slot="{ open }">
      <button type="button" :disabled="busy" @click="load">Refresh history</button>
      <p v-if="!history.days.length">No session history yet.</p>
      <p v-else>{{ history.track_record.days }} completed sessions · Net {{ money(history.track_record.net_pnl) }}
        · PF {{ history.track_record.profit_factor?.toFixed(2) ?? '—' }}
        · Expectancy {{ history.track_record.expectancy_r?.toFixed(2) ?? '—' }} R
        · Drawdown {{ percentage(history.track_record.max_drawdown * 100) }}
        · Sharpe {{ history.track_record.sharpe?.toFixed(2) ?? '—' }}
        · Sortino {{ history.track_record.sortino?.toFixed(2) ?? '—' }}</p>
      <figure v-if="open && history.track_record.days >= 2" class="standing-curve">
        <figcaption><span>Portfolio</span> · <span>SPY</span> cumulative return</figcaption>
        <BullChart v-if="chartEngine === 'bullward'" :lines="curveLines" :price-format="curvePercent" :tools="false" :wheel="false" height="170px"
                   label="Cumulative standing automation and SPY returns" />
        <div v-else ref="chartHost" aria-label="Cumulative standing automation and SPY returns"></div>
      </figure>
      <div v-if="history.days.length" class="standing-days">
        <details v-for="day in history.days" :key="day.session">
          <summary>{{ day.session }} · {{ money(day.metrics.net_pnl) }} ({{ percentage(day.metrics.return_pct) }})
            · SPY {{ percentage(day.metrics.spy_return_pct) }} · {{ day.metrics.trades ?? 0 }} exits · v{{ day.settings_version }}</summary>
          <p>Win rate {{ percentage(day.metrics.win_rate == null ? null : 100 * day.metrics.win_rate) }}
            · Drawdown {{ percentage(day.metrics.max_drawdown == null ? null : 100 * day.metrics.max_drawdown) }}</p>
          <p v-for="(record, strategy) in day.metrics.by_strategy" :key="strategy">
            {{ strategy }} · {{ record.exits }} exits · {{ money(record.realized) }} realized
          </p>
          <ul v-if="day.metrics.switches?.length">
            <li v-for="(change, index) in day.metrics.switches" :key="index">{{ change.symbol }} · {{ change.trigger }} · {{ change.rationale }}</li>
          </ul>
        </details>
      </div>
    </ShowMore>
    <p v-if="edit?.options && run?.enabled" class="standing-cutoff-note">Multi-day options always flatten by 15:30 ET one trading day before expiry (0DTE at 15:30 ET).</p>
    <ShowMore v-if="edit && run?.enabled" storage-key="standing-settings" label="Settings" advanced data-testid="standing-settings-disclosure">
      <form class="standing-form" @submit.prevent="save">
        <h3>Settings · v{{ history?.version }}</h3>
        <label>Tickers <input v-model="edit.symbols" required></label>
        <div class="standing-field"><label>Horizon <select v-model="edit.horizon_choice" @change="edit.horizon_choice && edit.horizon_choice !== 'auto' && (edit.interval = getHorizon(edit.horizon_choice).defaultInterval)">
          <option v-if="edit.selection" value="auto">Auto (Scalp · Intraday · Swing)</option>
          <option v-if="!edit.horizon && edit.horizon_choice !== 'auto'" value="">Original</option>
          <option value="scalp">Scalp</option><option value="intraday">Intraday</option><option value="swing">Swing</option>
        </select></label>
          <ExplainButton term="horizon" section="Standing automation settings" />
        </div>
        <label v-if="edit.horizon_choice !== 'auto'">Interval <input v-model="edit.interval" required></label>
        <div class="standing-field"><label><input type="checkbox" v-model="edit.allow_overnight"> Hold swing positions overnight</label>
          <ExplainButton term="overnight hold" section="Standing automation settings" />
        </div>
        <label v-if="edit.options"><input type="checkbox" v-model="edit.small_portfolio_options_override"> Small portfolio (&lt;$6k) 1-contract option override</label>
        <label>Risk <select v-model="edit.risk_level"><option>conservative</option><option>balanced</option><option>aggressive</option></select></label>
        <label><input type="checkbox" v-model="edit.ai_review" :disabled="!edit.selection"> AI trade review</label>
        <label><input type="checkbox" v-model="edit.options"> Options</label>
        <label v-if="edit.options"><input type="checkbox" v-model="edit.mixed"> Shares and options</label>
        <div class="standing-field"><label>Daily loss % <input type="number" min=".1" max="10" step=".1" v-model="edit.daily_loss" placeholder="Risk default"></label>
          <ExplainButton term="daily loss limit" section="Standing automation settings" />
        </div>
        <label>Account daily loss % <input type="number" min=".1" max="10" step=".1" v-model="edit.account_daily_loss" placeholder="Off"></label>
        <label>Maximum positions <input type="number" min="1" max="5" v-model="edit.max_positions" required></label>
        <label>Maximum position % <input type="number" min="1" max="20" step=".1" v-model="edit.max_position_pct" required></label>
        <label>Pre-open lead, minutes <input type="number" min="0" max="60" v-model="edit.pre_open_minutes" required></label>
        <label>Daily switches per ticker <input type="number" min="0" max="5" v-model="edit.max_daily_switches" required></label>
        <label>Swing dwell, sessions <input type="number" min="1" max="20" v-model="edit.swing_min_sessions" required></label>
        <label><input type="checkbox" v-model="edit.intraday_hold_to_close"> Hold intraday selections to close</label>
        <div class="standing-field"><label>Challenger expectancy margin % <input type="number" min="1" max="100" v-model="edit.expectancy_margin" required></label>
          <ExplainButton term="expectancy margin" section="Standing automation settings" />
        </div>
        <div class="standing-field"><label>Challenger fit margin % <input type="number" min="1" max="50" v-model="edit.fit_margin" required></label>
          <ExplainButton term="fit margin" section="Standing automation settings" />
        </div>
        <button :disabled="busy">Save automation settings</button>
      </form>
    </ShowMore>
    <ShowMore v-if="profileEndpoint" storage-key="standing-templates" label="Templates" advanced>
      <div class="standing-form">
        <label>Saved template <select v-model="selected"><option value="">Choose…</option>
          <option v-for="item in templates" :key="item.id" :value="item.id">{{ item.name }}</option>
        </select></label>
        <label>Template name <input v-model="name" maxlength="60"></label>
        <div class="standing-actions">
          <button :disabled="busy || !name.trim() || !run" @click="templateAction('save')">Save as template</button>
          <button :disabled="busy || !name.trim() || !selected" @click="templateAction('rename')">Rename</button>
          <button :disabled="busy || !selected || run?.enabled || guidedLocked" @click="templateAction('start')">Start template</button>
          <button :disabled="busy || !selected" @click="templateAction('delete')">Delete template</button>
        </div>
      </div>
    </ShowMore>
  </section>
</template>

<style scoped>
.standing-automation { font-variant-numeric:tabular-nums; }
.standing-heading { display:flex; flex-wrap:wrap; align-items:center; gap:6px 12px; }
.standing-heading h3 { margin:0; font-size:15px; }
.standing-heading > span { color:var(--term-text-muted); }
#app .standing-loss { color:var(--term-warn); }
.standing-field { display:grid; grid-template-columns:minmax(0,1fr) auto; gap:4px; align-items:start; }
.standing-form { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,13rem),1fr)); gap:.65rem; margin-block:1rem; }
.standing-form h3,.standing-actions { grid-column:1/-1; }
.standing-cutoff-note { margin:0; font-size:.85rem; opacity:.82; }
.standing-form label { display:grid; gap:.3rem; align-content:start; }
.standing-form label:has(input[type="checkbox"]) { display:flex; align-items:center; }
.standing-actions { display:flex; gap:.5rem; flex-wrap:wrap; }
.standing-days { display:grid; gap:.5rem; }
.standing-curve { margin:1rem 0; }
#app .standing-curve figcaption span:first-child { color:var(--term-accent); }
#app .standing-curve figcaption span:nth-child(2) { color:var(--term-text-muted); }
</style>
