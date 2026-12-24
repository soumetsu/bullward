<script setup>
// A request that needs the position of live automation first: the backend's message, the words, and the request again.
import { ref } from 'vue'
import { typedMatches } from '../liveOrders'
import ExplainButton from './ExplainButton.vue'

defineProps({ asked: { type: Object, required: true }, busy: Boolean, action: { type: String, default: 'Take it over and continue' } })   // asked: message, confirm_text
defineEmits(['repeat', 'close'])
const typed = ref('')
</script>

<template>
  <div class="live-hand-over" role="group" aria-label="Take over the position of live automation" data-testid="live-hand-over">
    <p role="alert"><strong>{{ asked.message }}</strong> <ExplainButton term="hand-over" section="Live Automation" /></p>
    <p>Nothing is sold by this. You look after the position from then on. If no stop rests at Schwab, the shares are then unprotected.</p>
    <label class="term-field">Type “{{ asked.confirm_text }}”<input v-model="typed" autocomplete="off" spellcheck="false" :disabled="busy"></label>
    <div class="term-confirm-actions"><button type="button" class="live-danger" :disabled="busy || !typedMatches(typed, asked.confirm_text)" @keydown.enter.prevent @click="$emit('repeat', typed)">{{ busy ? 'Waiting for the answer…' : action }}</button>
      <button type="button" :disabled="busy" @click="$emit('close')">Leave it with automation</button></div>
  </div>
</template>

<style>
.live-hand-over { display:grid; gap:8px; flex:1 1 100%; margin:8px 0; padding:10px 12px; border:1px solid var(--term-warn-border); border-radius:var(--term-radius); background:var(--term-surface); font-size:12.5px; line-height:1.45; }
#app .live-hand-over p { margin:0; }
.live-hand-over .term-confirm-actions { display:flex; flex-wrap:wrap; gap:8px; }
#app .live-hand-over button:not(.explain-button) { min-height:32px; padding:4px 12px; border-radius:var(--term-radius); font-size:12.5px; }
#app .live-hand-over .live-danger { border:1px solid var(--term-sell); background:var(--term-sell); color:#fff; font-weight:700; }
#app .live-hand-over button:disabled { opacity:.5; cursor:default; }
</style>
