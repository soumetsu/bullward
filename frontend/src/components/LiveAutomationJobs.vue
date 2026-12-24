<script setup>
// The decisions of one run, newest first, one page at a time.
import { onBeforeUnmount, ref } from 'vue'
import { requestJson } from '../api'
import { createRequestScope } from '../environment'
import { asOfText } from '../liveAccounts'
import { levelText, outcomeOf, runPath, sharesText } from '../liveAutomation'

const props = defineProps({ run: { type: String, required: true } })
const emit = defineEmits(['session-lost'])
const scope = createRequestScope()
const jobs = ref([]), next = ref(null), loading = ref(false), read = ref(false), error = ref('')
async function load(cursor) {
  scope.next()
  loading.value = true
  error.value = ''
  if (await scope.run(signal => requestJson(runPath(props.run, 'jobs') + (cursor ? '?cursor=' + cursor : ''), { signal }), result => {
    jobs.value = cursor ? [...jobs.value, ...result.jobs] : result.jobs
    next.value = result.next
    read.value = true
  }, cause => { if (cause.status === 401) emit('session-lost'); else error.value = cause.message })) loading.value = false
}
load()
onBeforeUnmount(scope.dispose)
</script>

<template>
  <div data-testid="live-automation-jobs">
    <p v-if="read && !jobs.length" class="live-empty">No decision yet. The first one comes with the next completed candle.</p>
    <ul class="auto-rows"><li v-for="job in jobs" :key="job.id"><b>{{ job.symbol }} <small>{{ job.interval }}</small></b>
      <div><p><span class="live-chip" :data-tone="outcomeOf(job).tone">{{ outcomeOf(job).label }}</span><template v-if="job.order"> {{ sharesText(job.order.quantity) }} at {{ levelText(job.order.limit) }}, stop {{ levelText(job.order.stop) }}.</template> {{ job.reason }}</p>
        <p><small>{{ asOfText(job.ended_at) }}{{ job.mode === 'armed' ? ' · armed' : '' }}</small></p></div></li></ul>
    <p v-if="error" class="live-message" role="alert">{{ error }}</p>
    <div class="auto-buttons"><button v-if="next" type="button" class="quiet" :disabled="loading" @click="load(next)">{{ loading ? 'Loading…' : 'Load older' }}</button><button v-if="read || error" type="button" class="quiet" :disabled="loading" @click="load()">Read the newest</button></div>
    <p v-if="loading && !read" role="status">Loading…</p>
  </div>
</template>
