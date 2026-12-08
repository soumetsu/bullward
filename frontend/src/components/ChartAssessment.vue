<script setup>
defineProps({ decision: { type: Object, required: true } })
</script>

<template>
  <p v-if="decision.facts" class="assessment-summary" :data-decision-id="decision.id" :data-snapshot-id="decision.snapshot_id">
    <strong>{{ decision.facts.symbol }}</strong> ·
    <time :datetime="decision.facts.decision_time">{{ new Date(decision.facts.decision_time).toISOString().slice(0, 16).replace('T', ' ') }} UTC</time>
    · Choice: {{ decision.proposal ?? 'Unavailable' }}
    <template v-if="decision.probability != null">{{ ` · Returned probability: ${(decision.probability * 100).toFixed(1)}%` }}</template>
  </p>
</template>
