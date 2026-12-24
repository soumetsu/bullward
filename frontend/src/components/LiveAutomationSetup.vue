<script setup>
// The setup of a live run, new or changed. It is checked first, and what is saved is exactly what was checked. No order can come of it.
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { postJson, putJson } from '../api'
import { createRequestScope } from '../environment'
import { LIMITS, LIVE_AUTOMATION_URL, RISK, answerWithin, automationAnswer, runPath, setupBody, setupForm, standing } from '../liveAutomation'
import ExplainButton from './ExplainButton.vue'
import LiveAnswer from './LiveAnswer.vue'
import ShowMore from './ShowMore.vue'

const props = defineProps({ account: { type: Object, required: true }, page: { type: Object, required: true }, run: Object, old: Boolean, busy: Boolean })
const emit = defineEmits(['save', 'close', 'session-lost'])
const scope = createRequestScope()
const form = reactive(setupForm(props.account.limits, props.run?.settings))
const found = ref(null), checking = ref(false), answer = ref(null), note = ref('')
const setup = computed(() => setupBody(form, props.account.limits, props.page.max_tickers))
const touched = computed(() => form.tickers.some(row => row.symbol.trim()))
const locked = computed(() => props.busy || checking.value)
const observes = computed(() => standing(props.run ? [props.run] : []).observes)
const none = computed(() => found.value && !found.value.some(row => row.qualifies))

watch(() => JSON.stringify(setup.value), () => { scope.next(); found.value = answer.value = null; checking.value = false; note.value = '' })
watch(() => props.run?.settings_hash, (hash, before) => {
  if (!before || hash === before) return
  Object.assign(form, setupForm(props.account.limits, props.run.settings))
  Promise.resolve().then(() => { note.value = 'The settings were changed. These are the current ones.' })
})
async function check() {
  if (setup.value.error || locked.value) return
  checking.value = true
  answer.value = found.value = null
  if (await scope.run(() => answerWithin(postJson(LIVE_AUTOMATION_URL + '/preview', { account: props.account.id, ...setup.value.body })), result => { found.value = result.tickers }, cause => {
    if (cause.status === 401) return emit('session-lost')
    const failure = automationAnswer(cause)
    answer.value = failure.kind === 'lost' ? { kind: 'refused', message: 'The check did not arrive. ' + cause.message, reasons: [] } : failure        // a check changes nothing
  })) checking.value = false
}
function save() {
  if (!found.value || locked.value || props.old) return
  const body = setup.value.body, { id, settings_hash: hash } = props.run ?? props.account
  emit('save', props.run ? () => putJson(runPath(id), { ...body, settings_hash: hash }) : () => postJson(LIVE_AUTOMATION_URL + '/runs', { account: id, ...body }))
}
onBeforeUnmount(scope.dispose)
</script>

<template>
  <section class="auto-setup" :class="{ 'term-shell': !run }" :aria-label="run ? 'Change the settings' : 'Set up a live run'" data-testid="live-automation-setup">
    <div><h2>{{ run ? 'Change the settings' : 'Set up a run' }}</h2>
      <p>{{ account.name }} · {{ run ? (run.armed ? 'Saving a change ends the arming.' : observes) : 'It starts by observing, and buys nothing until you arm it.' }}</p></div>
    <p v-if="note" role="status">{{ note }}</p>
    <div class="auto-tickers" role="group" aria-label="Tickers">
      <div v-for="(row, index) in form.tickers" :key="index" class="auto-ticker">
        <label class="term-field">Ticker {{ index + 1 }}<input v-model="row.symbol" maxlength="5" autocomplete="off" autocapitalize="characters" spellcheck="false" placeholder="SPY" :disabled="locked"></label>
        <label class="term-field">Interval {{ index + 1 }}<select v-model="row.interval" :disabled="locked"><option v-for="item in page.intervals" :key="item" :value="item">{{ item }}</option></select></label>
        <button v-if="form.tickers.length > 1" type="button" :disabled="locked" :aria-label="'Remove ticker ' + (index + 1)" @click="form.tickers.splice(index, 1)">✕</button>
      </div>
      <button v-if="form.tickers.length < page.max_tickers" type="button" :disabled="locked" @click="form.tickers.push({ symbol: '', interval: form.tickers.at(-1).interval })">Add ticker</button>
    </div>
    <template v-for="advanced in [false, true]" :key="advanced">
      <component :is="advanced ? ShowMore : 'div'" v-bind="advanced ? { storageKey: 'live-automation-limits', label: 'Limits', advanced: true } : {}">
        <div class="auto-limits">
          <div v-for="[name, label, unit] in LIMITS.filter(([name]) => (name !== RISK) === advanced)" :key="name">
            <label class="term-field wide">{{ label }}<input v-model="form[name]" :inputmode="unit ? 'decimal' : 'numeric'" autocomplete="off" :disabled="locked"></label>
            <small>{{ [unit, account.limits[name] ? 'at most ' + account.limits[name].most + (unit ? '%' : '') : 'maximum not known'].filter(Boolean).join(', ') }}</small><ExplainButton v-if="name === RISK" term="risk per trade" section="Live Automation" />
          </div>
        </div>
        <p v-if="advanced"><small>The account’s own limits apply on top.</small></p>
      </component>
    </template>
    <div class="auto-buttons">
      <button type="button" :class="{ 'primary-action': !found }" :disabled="locked || !!setup.error" data-testid="live-automation-check" @click="check">{{ checking ? 'Checking…' : found ? 'Check again' : 'Check setup' }}</button>
      <button v-if="found" type="button" class="primary-action" :disabled="locked || old" data-testid="live-automation-save" @click="save">{{ busy ? 'Saving…' : run ? 'Save settings' : 'Start observing' }}</button>
      <button v-if="run" type="button" :disabled="busy" @click="$emit('close')">Close</button>
    </div>
    <p v-if="old && found" role="status">This page is old. Save when it is current again.</p>
    <p v-if="setup.error && touched" role="status" data-testid="live-automation-invalid">{{ setup.error }}</p>
    <LiveAnswer v-if="answer" :answer="answer" />
    <div v-if="found" data-testid="live-automation-checked">
      <ul class="auto-rows"><li v-for="row in found" :key="row.symbol"><b>{{ row.symbol }} <small>{{ row.interval }}</small></b>
        <div><span class="live-chip" :data-tone="row.qualifies ? 'good' : ''">{{ row.qualifies ? 'Qualifies' : 'Does not qualify' }}</span> {{ row.qualifies ? row.strategy : row.reason }}</div></li></ul>
      <p v-if="none">{{ page.notice }} You can still let it observe.</p>
    </div>
  </section>
</template>
