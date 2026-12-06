<script setup>
import { onBeforeUnmount, ref } from 'vue'
import { postJson } from '../api'

const props = defineProps({ id: { type: String, required: true } })
const messages = ref([])
const question = ref('')
const busy = ref(false)
const error = ref('')
const controller = new AbortController()
onBeforeUnmount(() => controller.abort())
async function send() {
  const content = question.value.trim()
  if (!content || busy.value) return
  busy.value = true
  error.value = ''
  try {
    const result = await postJson('/api/decisions/' + props.id + '/chat',
      { question: content, history: messages.value.slice(-8) }, controller.signal)
    messages.value.push({ role: 'user', content }, { role: 'assistant', content: result.answer })
    question.value = ''
  } catch (cause) { error.value = cause.message }
  finally { busy.value = false }
}
</script>

<template>
  <section aria-label="Decision chat">
    <h2>Ask about this decision</h2>
    <p class="muted">Chat sends the saved decision, linked paper outcome and last four exchanges to OpenAI. It can explain a fill or skip. It cannot trade. Leaving clears the conversation.</p>
    <div role="log"><p v-for="(message, i) in messages" :key="i">
      <strong>{{ message.role === 'user' ? 'You' : 'Assistant' }}</strong> · {{ message.content }}
    </p></div>
    <form class="tool-form" @submit.prevent="send">
      <label>Question<input v-model="question" maxlength="1200" placeholder="What happened after the crossover?" :disabled="busy" required></label>
      <button :disabled="busy || !question.trim()">{{ busy ? 'Asking…' : 'Send question' }}</button>
    </form>
    <p v-if="error" role="alert">{{ error }}</p>
  </section>
</template>

<style scoped>
section { margin: 20px 0; padding: 16px 0; border-block: 1px solid #dfe6df; }
section input { width: min(28rem, 70vw); max-width: 100%; }
[role=log] { white-space: pre-wrap; overflow-wrap: anywhere; max-width: 76ch; }
</style>
