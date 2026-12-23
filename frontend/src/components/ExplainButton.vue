<script setup>
import { computed, inject } from 'vue'
import { buildExplainQuestion, explainInChatKey } from '../explain'

const props = defineProps({ term: { type: String, required: true }, section: { type: String, required: true } })
const explainInChat = inject(explainInChatKey, null)
const question = computed(() => buildExplainQuestion(props.term, props.section))
</script>

<template>
  <button v-if="explainInChat && question" type="button" class="explain-button" :aria-label="'Explain ' + term"
          :title="'Explain ' + term + ' in chat'" @click.stop="explainInChat(question)">
    <span aria-hidden="true">?</span>
  </button>
</template>

<style scoped>
#app .explain-button {
  display:inline-grid; place-items:center; vertical-align:middle;
  inline-size:24px; block-size:24px; min-height:0; padding:0;
  border:0; border-radius:var(--term-radius); background:transparent; color:var(--term-accent);
  font:600 11px/1 var(--term-mono);
}
.explain-button span { display:grid; place-items:center; inline-size:15px; block-size:15px; border:1px solid; border-radius:50%; }
#app .explain-button:hover, #app .explain-button:focus-visible { background:var(--term-accent-soft); color:var(--term-accent-hover); }
</style>
