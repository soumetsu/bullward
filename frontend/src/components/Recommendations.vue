<script setup>
import { computed, ref } from 'vue'
import Scorecard from './Scorecard.vue'
import {
  formatTimestamp,
  getHorizon,
  normalizeHorizon,
} from '../horizons'
import { formatSignalParams } from '../automationOptions'

const props = defineProps({
  horizon: { type: String, default: 'intraday' },
  symbol: { type: String, default: '' },
  recommendations: { type: Object, default: null },
  loading: Boolean,
  refreshing: Boolean,
  refreshError: { type: String, default: '' },
  selectedId: { type: String, default: '' },
  disabled: Boolean,
})

const emit = defineEmits(['select', 'refresh'])

const horizonInfo = computed(() => getHorizon(normalizeHorizon(props.horizon)))
const expandedCards = ref(new Set())

function toggleDetails(id) {
  const next = new Set(expandedCards.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  expandedCards.value = next
}

const available = computed(() => Boolean(props.recommendations?.available))
const passingItems = computed(() => available.value ? (props.recommendations.items ?? []) : [])
const failingItems = computed(() => available.value ? (props.recommendations.failing ?? []) : [])
const nonePass = computed(() => available.value && (props.recommendations.nonePass || passingItems.value.length === 0))
</script>

<template>
  <section class="recommendations-box" data-testid="recommendations-panel" aria-labelledby="recommendations-heading">
    <div class="recommendations-head">
      <div>
        <h3 id="recommendations-heading">
          Recommended strategies · {{ horizonInfo.label }}
          <span v-if="symbol" class="rec-symbol">{{ symbol.toUpperCase() }}</span>
        </h3>
        <div v-if="available" class="rec-meta">
          <span>Generated {{ formatTimestamp(recommendations.generatedAt) }}</span>
          <span v-if="recommendations.stale" class="rec-stale" data-testid="recommendations-stale">
            <span aria-hidden="true">⚠</span> Stale — refresh to re-evaluate
          </span>
        </div>
      </div>
      <button
        v-if="available"
        type="button"
        class="quiet"
        :disabled="disabled || loading || refreshing"
        data-testid="recommendations-refresh"
        @click="emit('refresh')"
      >
        {{ refreshing ? 'Refreshing…' : 'Refresh' }}
      </button>
    </div>

    <p v-if="refreshError" class="rec-error" role="alert">{{ refreshError }}</p>

    <p v-if="loading && !available" class="rec-calm" data-testid="recommendations-loading">
      Checking strategy recommendations…
    </p>

    <p v-else-if="!available" class="rec-calm" data-testid="recommendations-unavailable">
      {{ recommendations?.unavailableReason || 'Recommendations are not available yet.' }}
    </p>

    <template v-else>
      <div v-if="nonePass" class="rec-none-pass" data-testid="recommendations-none-pass">
        <strong><span aria-hidden="true">ⓘ</span> No strategy passes the bar for this horizon</strong>
        <p>No candidate met every pass-bar check for {{ horizonInfo.label }}{{ symbol ? ` on ${symbol.toUpperCase()}` : '' }}. Adjust your horizon or pass bar, or inspect failing candidates below.</p>
      </div>

      <ol v-else class="rec-list" aria-label="Passing strategy recommendations">
        <li
          v-for="(item, idx) in passingItems"
          :key="item.id"
          class="rec-item"
          :class="{ selected: selectedId === item.id }"
          data-testid="recommendation-item"
        >
          <div class="rec-item-bar">
            <span class="rec-rank">#{{ idx + 1 }}</span>
            <button
              type="button"
              :class="selectedId === item.id ? 'primary-action' : ''"
              :disabled="disabled"
              :aria-pressed="selectedId === item.id"
              :data-testid="`use-recommendation-${idx}`"
              @click="emit('select', item)"
            >
              {{ selectedId === item.id ? '✓ Selected' : 'Use strategy' }}
            </button>
            <button
              type="button"
              class="quiet"
              :aria-expanded="expandedCards.has(item.id)"
              @click="toggleDetails(item.id)"
            >
              {{ expandedCards.has(item.id) ? 'Compact scorecard' : 'Full scorecard' }}
            </button>
          </div>
          <p v-if="formatSignalParams(item.strategy, item.params)" class="rec-params"
             :data-testid="`recommendation-params-${idx}`">
            Signal params: {{ formatSignalParams(item.strategy, item.params) }}
          </p>
          <Scorecard :scorecard="item.scorecard" :compact="!expandedCards.has(item.id)" />
        </li>
      </ol>

      <details v-if="failingItems.length" class="rec-failing" data-testid="recommendations-failing">
        <summary>
          <span>Failing candidates (not recommended)</span>
          <small>{{ failingItems.length }} failed</small>
        </summary>
        <p class="rec-failing-note">
          These candidates did not pass the validation bar and are shown for inspection only. Loading one requires confirmation before starting automation.
        </p>
        <ul class="rec-list">
          <li
            v-for="(item, idx) in failingItems"
            :key="item.id"
            class="rec-item"
            :class="{ selected: selectedId === item.id }"
            data-testid="failing-recommendation-item"
          >
            <div class="rec-item-bar">
              <button
                type="button"
                class="quiet"
                :disabled="disabled"
                :aria-pressed="selectedId === item.id"
                :data-testid="`load-failing-${idx}`"
                @click="emit('select', item)"
              >
                {{ selectedId === item.id ? 'Loaded (requires confirm)' : 'Load for inspection' }}
              </button>
            </div>
            <Scorecard :scorecard="item.scorecard" compact />
          </li>
        </ul>
      </details>
    </template>
  </section>
</template>

<style scoped>
.rec-params { margin: 4px 0 6px; font-size: 13px; opacity: 0.85; }
.recommendations-box {
  margin: 14px 0;
  padding: 12px 14px;
  border: 1px solid #dfe6df;
  border-radius: 8px;
  background: #fafbf9;
}
.recommendations-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.recommendations-head h3 {
  margin: 0;
  font-size: 14px;
  font-weight: 700;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.rec-symbol {
  font-size: 11px;
  padding: 2px 7px;
  border-radius: 4px;
  border: 1px solid #cfdcd3;
  background: #ffffff;
  color: #284c3f;
}
.rec-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  margin-top: 4px;
  font-size: 12px;
  color: #6a7b70;
}
.rec-stale {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 7px;
  border: 1px solid #e6c67c;
  border-radius: 4px;
  background: #fffbeb;
  color: #854d0e;
  font-weight: 600;
}
.rec-calm {
  margin: 4px 0 0;
  font-size: 13px;
  color: #536a5e;
}
.rec-error {
  margin: 6px 0;
  font-size: 13px;
  color: #b91c1c;
}
.rec-none-pass {
  padding: 10px 12px;
  border: 1px solid #d5e2d7;
  border-left: 4px solid #64748b;
  border-radius: 6px;
  background: #ffffff;
  font-size: 13px;
}
.rec-none-pass strong {
  display: flex;
  align-items: center;
  gap: 6px;
}
.rec-none-pass p {
  margin: 5px 0 0;
  color: #536a5e;
}
.rec-list {
  list-style: none;
  margin: 10px 0 0;
  padding: 0;
  display: grid;
  gap: 12px;
}
.rec-item {
  display: grid;
  gap: 6px;
}
.rec-item-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.rec-rank {
  font-size: 12px;
  font-weight: 700;
  color: #536a5e;
  font-variant-numeric: tabular-nums;
}
.rec-failing {
  margin-top: 12px;
  padding: 8px 10px;
  border: 1px solid #dfe6df;
  border-radius: 6px;
  background: #ffffff;
}
.rec-failing summary {
  cursor: pointer;
  font-size: 13px;
  font-weight: 600;
  display: flex;
  align-items: baseline;
  gap: 8px;
  flex-wrap: wrap;
}
.rec-failing-note {
  margin: 8px 0 4px;
  font-size: 12px;
  color: #536a5e;
}
</style>
