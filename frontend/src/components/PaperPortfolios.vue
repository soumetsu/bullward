<script setup>
import AutomationBadge from './AutomationBadge.vue'
import { automationCounts } from '../accounts.js'
import { computed, ref, watch } from 'vue'
import { requestJson, patchJson, postJson } from '../api'
import { money, dayChange } from '../portfolioFormatting'
import PortfolioSwitcher from './PortfolioSwitcher.vue'
import { contractLabel } from '../contractLabel'
import PaperAccount from './PaperAccount.vue'
import { openPopoutWindow, routeHref } from '../routes'
import CsvImport from './CsvImport.vue'
import HoldingsImport from './HoldingsImport.vue'
import ShowMore from './ShowMore.vue'

const props = defineProps({
  profile: { type: Object, required: true },
  portfolios: { type: Array, required: true },
  portfolio: { type: Object, required: true },
})
const emit = defineEmits(['changed', 'select', 'ordered', 'session-lost'])

const symbols = { '●': 'Circle', '◆': 'Diamond', '★': 'Star', '▲': 'Triangle', '◈': 'Gem', '⚡': 'Bolt', '🌱': 'Seedling' }
const csv = ref('')
const blocked = ref(false)
function imported(data, preview) {
  csv.value = data
  startingCash.value = preview ? String(preview.cash) : '1000'
}

const editingNew = ref(false)
const name = ref('')
const symbol = ref('')
const startingCash = ref('1000')
const addedCash = ref('')
const fundingNotice = ref('')
let fundingRequest
const saving = ref(false)
const error = ref('')
const importing = ref(false)
const locked = computed(() => saving.value || importing.value)
const confirming = ref(false)

watch([() => props.portfolio.id, editingNew], () => { confirming.value = false })

async function linkPaper() {
  saving.value = true
  error.value = ''
  try {
    const result = await postJson('/api/profiles/' + props.profile.id + '/webull-paper', {})
    emit('changed', result.id)
  } catch (e) {
    error.value = e.message
  } finally {
    saving.value = false
  }
}

async function removeBook() {
  if (saving.value || !confirming.value) return
  saving.value = true
  error.value = ''
  try {
    const result = await requestJson(`/api/profiles/${props.profile.id}/portfolios/${props.portfolio.id}`, { method: 'DELETE' })
    confirming.value = false
    emit('changed', result.selected)
  } catch (cause) {
    error.value = cause.message
  } finally {
    saving.value = false
  }
}

const choices = computed(() => symbol.value in symbols || !symbol.value ? symbols : { ...symbols, [symbol.value]: 'Current symbol' })

function resetForm(create = false) {
  csv.value = ''
  blocked.value = false
  editingNew.value = create
  name.value = create ? '' : props.portfolio.name
  symbol.value = create ? '●' : props.portfolio.symbol
  startingCash.value = '1000'
  addedCash.value = ''
  fundingNotice.value = ''
  fundingRequest = undefined
  error.value = ''
}

async function save() {
  if (locked.value || blocked.value || !name.value.trim()) return
  saving.value = true
  error.value = ''
  const collection = `/api/profiles/${props.profile.id}/portfolios`
  const payload = { name: name.value.trim(), symbol: symbol.value }
  try {
    const portfolio = editingNew.value
      ? await postJson(collection, { ...payload, starting_cash: startingCash.value, holdings_csv: csv.value })
      : await patchJson(`${collection}/${props.portfolio.id}`, payload)
    editingNew.value = false
    emit('changed', portfolio.id)
  } catch (cause) {
    error.value = cause.message
  } finally {
    saving.value = false
  }
}

async function fund() {
  if (locked.value) return
  saving.value = true
  error.value = ''
  fundingNotice.value = ''
  const amount = String(addedCash.value)
  if (fundingRequest?.amount !== amount) fundingRequest = { amount, request_id: crypto.randomUUID() }
  try {
    await postJson(`/api/profiles/${props.profile.id}/portfolios/${props.portfolio.id}/contributions`, fundingRequest)
    fundingRequest = undefined
    addedCash.value = ''
    fundingNotice.value = `${money(amount)} added to simulated cash.`
    emit('ordered')
  } catch (cause) {
    error.value = cause.message
  } finally {
    saving.value = false
  }
}

watch(() => props.portfolio.id, () => { importing.value = false; resetForm() }, { immediate: true })
</script>

<template>
  <div class="page-heading">
    <div>
      <div class="line"><h1>Paper portfolios</h1><AutomationBadge :counts="automationCounts(portfolios)" /></div>
      <p class="intro">Simulated trading accounts for <a href="/?source=profile">{{ profile.name }}</a>.</p>
    </div>
    <div class="account-tools portfolio-tools">
      <PortfolioSwitcher class="book-picker portfolio-picker" :portfolios="portfolios" :model-value="portfolio.id"
                         :disabled="locked || editingNew" @change="emit('select', $event)" />
      <button v-if="!portfolios.some(p => p.webull)" :disabled="locked || editingNew" @click="linkPaper">
        <img class="webull-logo" src="/webull.png" alt="">Link Webull Paper
      </button>
      <button class="primary-action" type="button" :disabled="locked || editingNew" @click="resetForm(true)">
        New paper portfolio
      </button>
    </div>
  </div>

  <div class="portfolio-layout">
    <section class="panel tool-panel portfolio-summary term-portfolio-card" aria-labelledby="portfolio-details">
      <header class="term-header">
        <h2 id="portfolio-details">
          <template v-if="editingNew">Create a paper portfolio</template>
          <template v-else>
            <img v-if="portfolio.webull" class="webull-logo" src="/webull.png" alt="Webull">
            <span v-else aria-hidden="true">{{ portfolio.symbol }}</span>
            {{ portfolio.name }} <AutomationBadge :automation="portfolio.automation" />
          </template>
        </h2>
      </header>

      <div class="term-portfolio-section">
        <p v-if="editingNew" class="term-ticket-foot" style="margin-top: 0;">
          Creates an isolated simulated balance and positions ledger for {{ profile.name }}.
        </p>
        <dl v-if="!editingNew" class="paper-balances">
          <div>
            <dt>Portfolio value</dt>
            <dd>{{ money(portfolio.value) }}</dd>
          </div>
          <div>
            <dt>{{ portfolio.since_import ? 'Since import' : 'Day change' }}</dt>
            <dd :class="{ 'positive-change': Number(portfolio.day_change_percent) > 0, 'negative-change': Number(portfolio.day_change_percent) < 0 }">
              {{ dayChange(portfolio.day_change_percent) }}
            </dd>
          </div>
        </dl>
        <p v-if="!editingNew && portfolio.webull" class="term-ticket-foot">
          Webull sandbox · Sync {{ new Date(portfolio.synced).toLocaleString() }} · {{ portfolio.open_orders }} open orders. Manage pending orders in Webull PaperTrade.
        </p>
      </div>

      <section v-if="!editingNew && !portfolio.webull" class="term-portfolio-section" aria-labelledby="portfolio-funding">
        <h3 id="portfolio-funding">Funding and performance</h3>
        <dl class="paper-balances">
          <div><dt>Starting funds</dt><dd>{{ money(portfolio.starting_cash) }}</dd></div>
          <div v-if="Number(portfolio.opening_basis)"><dt>Imported cost</dt><dd>{{ money(portfolio.opening_basis) }}</dd></div>
          <div v-if="Number(portfolio.opening_basis)"><dt>P&amp;L at import</dt><dd>{{ money(portfolio.opening_gain) }}</dd></div>
          <div><dt>Funds added later</dt><dd>{{ money(portfolio.extra_funds) }}</dd></div>
          <div v-if="Number(portfolio.import_flow)"><dt>Moved by CSV imports</dt><dd>{{ money(portfolio.import_flow) }}</dd></div>
          <div><dt>Total contributed</dt><dd>{{ money(portfolio.total_contributed) }}</dd></div>
          <div>
            <dt>Total gain or loss</dt>
            <dd :class="{ 'positive-change': Number(portfolio.gain_loss) > 0, 'negative-change': Number(portfolio.gain_loss) < 0 }">
              {{ money(portfolio.gain_loss) }}
            </dd>
          </div>
        </dl>
        <form class="tool-form" @submit.prevent="fund">
          <label>
            Additional funds (USD)
            <input v-model="addedCash" type="number" min="0.01" max="1000000000" step="0.01" required :disabled="locked">
          </label>
          <button type="submit" :disabled="locked || !addedCash">Add simulated funds</button>
        </form>
        <p v-if="fundingNotice" class="term-status-bar" role="status">{{ fundingNotice }}</p>
      </section>

      <section v-if="!editingNew" class="term-portfolio-section" aria-labelledby="portfolio-positions">
        <h3 id="portfolio-positions">Positions</h3>
        <p v-if="!portfolio.positions.length" class="term-empty" style="padding: 4px 0;">No open positions.</p>
        <div v-else class="table-scroll">
          <table class="term-table" aria-labelledby="portfolio-positions" aria-label="Positions">
            <thead>
              <tr>
                <th scope="col" class="col-left">Symbol</th>
                <th scope="col">Units</th>
                <th scope="col">Cost</th>
                <th scope="col">Open P&amp;L</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in portfolio.position_details" :key="item.symbol">
                <th scope="row" class="col-left term-mono" style="font-weight: 700;" :title="item.symbol">
                  {{ item.instrument === 'OPTION' ? contractLabel(item.symbol) : item.symbol }}
                </th>
                <td class="num">{{ item.shares }} {{ item.instrument === 'OPTION' ? 'contracts' : 'shares' }}</td>
                <td class="num">{{ money(item.basis) }}</td>
                <td
                  class="num"
                  :class="{
                    'positive-change': item.gain != null && Number(item.gain) > 0,
                    'negative-change': item.gain != null && Number(item.gain) < 0,
                  }"
                >
                  {{ item.gain == null ? '—' : money(item.gain) }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <ShowMore storage-key="paper-import" label="Import from a CSV">
          <p v-if="portfolio.webull">Webull manages the holdings of this portfolio, so a CSV cannot change them.</p>
          <CsvImport v-else :key="portfolio.id" kind="portfolio" :base="'/api/portfolios/' + portfolio.id + '/import'" :name="portfolio.name"
                     @applied="emit('ordered')" @busy="importing = $event" @session-lost="emit('session-lost')" />
        </ShowMore>
      </section>

      <section v-if="editingNew || !portfolio.webull" class="term-portfolio-section">
        <h3>{{ editingNew ? 'Account setup' : 'Account settings' }}</h3>
        <form class="account-form" style="border-top: 0; padding-top: 0; margin-top: 0;" @submit.prevent="save">
          <label>Portfolio name <input v-model="name" maxlength="48" required :disabled="locked"></label>
          <label>Portfolio symbol
            <select v-model="symbol" :disabled="locked">
              <option v-for="(label, glyph) in choices" :key="glyph" :value="glyph">{{ glyph }} {{ label }}</option>
            </select>
          </label>
          <HoldingsImport v-if="editingNew" portfolio @change="imported" @blocked="blocked = $event" />
          <label v-if="editingNew" class="wide-field">
            {{ csv ? 'Available cash (USD)' : 'Starting funds (USD)' }}
            <input v-model="startingCash" type="number" min="0" max="1000000000" step="0.01" required :disabled="locked">
          </label>
          <div class="account-tools">
            <button class="primary-action" :disabled="locked || blocked || !name.trim()">
              {{ editingNew ? 'Create paper portfolio' : 'Save portfolio' }}
            </button>
            <button v-if="editingNew" type="button" :disabled="locked" @click="resetForm()">Cancel</button>
          </div>
        </form>
      </section>

      <div v-if="!editingNew" class="term-portfolio-section">
        <div v-if="portfolio.id !== 'live' && portfolios.length > 1">
          <button v-if="!confirming" class="term-row-btn term-row-btn-danger" style="height: 28px; padding: 0 10px;" :disabled="locked" @click="confirming = true">
            Delete portfolio
          </button>
          <div v-else class="term-confirm-box sell">
            <p role="alert" style="margin: 0; font-size: 12px;">
              <template v-if="portfolio.webull">Remove the local link only? Webull positions and open orders remain.</template>
              <template v-else>Permanently delete {{ portfolio.name }}, its simulated positions, pending orders and history? Watchlists stay and lose this tag. Saved chart analyses remain.</template>
            </p>
            <div class="term-confirm-actions">
              <button class="term-submit-btn sell" :disabled="locked" @click="removeBook">Confirm deletion</button>
              <button class="term-confirm-cancel" :disabled="locked" @click="confirming = false">Cancel</button>
            </div>
          </div>
        </div>
        <small v-else>{{ portfolio.id === 'live' ? 'The built-in portfolio is protected.' : 'Create another portfolio before deleting this one.' }}</small>
      </div>
      <div v-if="error" class="term-portfolio-section">
        <p class="term-alert-bar" style="margin: 0;" role="alert">{{ error }}</p>
      </div>
    </section>

    <PaperAccount
      v-if="!editingNew"
      :key="portfolio.id"
      :book="portfolio.id"
      :symbol="portfolio.ticker"
      :live="true"
      :portfolio-summary="portfolio"
      :portfolio-name="portfolio.name"
      :show-replay-history="portfolio.id === 'live'"
      history-only
    >
      <template #actions>
        <button type="button" class="quiet popout-button" aria-label="Pop out portfolio blotter" title="Pop out portfolio blotter"
                @click="openPopoutWindow(routeHref('automation', { panel: 'blotter' }), 'automation-blotter', { width: 1100, height: 820 })">↗</button>
      </template>
    </PaperAccount>
  </div>
</template>
