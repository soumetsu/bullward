<script setup>
import { ref } from 'vue'
import { postJson } from '../api'
import { money } from '../portfolioFormatting'
const props = defineProps({ portfolio:Boolean })
const emit = defineEmits(['change','blocked'])
const preview = ref(null), error = ref('')
let version = 0
async function read(event) {
  const id = ++version, file = event.target.files[0]
  preview.value=null
  error.value=''
  emit('change','',null)
  emit('blocked',!!file)
  if (!file) return
  try {
    if (file.size > 2000000) throw Error('Choose a CSV under 2 MB.')
    const data = await file.text()
    const result = await postJson('/api/import-preview',{data,portfolio:props.portfolio})
    if (id !== version) return
    preview.value=result
    emit('change',data,result)
    emit('blocked',false)
  } catch(e) { if (id===version) error.value=e.message }
}
</script>
<template>
  <div class="wide-field">
    <label>Import holdings CSV (optional)<input type="file" accept=".csv,text/csv" @change="read"></label>
    <p v-if="error" role="alert">{{ error }}</p>
    <template v-if="preview">
      <p>{{ preview.rows.length }} symbols · Reported P&amp;L {{ money(preview.rows.reduce((n,r)=>n+Number(r.gain || 0),0)) }}
        <template v-if="portfolio"> · Cash {{ money(preview.cash) }}. Adjust available cash below if needed.</template></p>
      <small>Opening cost uses value minus reported gain when available. Importing does not submit orders.</small>
      <details><summary>Review holdings</summary>
        <p v-for="r in preview.rows" :key="r.symbol">{{ r.symbol }} · {{ r.shares ?? '—' }} shares · P&amp;L {{ r.gain == null ? '—' : money(r.gain) }}</p>
      </details>
    </template>
  </div>
</template>
