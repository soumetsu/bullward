<script setup>
// Bid, mid and ask as buttons beside a price field. A press fills the field once; the price does not follow the quote.
import { computed } from 'vue'
import { pricePicks } from '../orderTicket'

const props = defineProps({ bid: [Number, String], ask: [Number, String], side: String, option: Boolean, value: [Number, String], note: String, disabled: Boolean })
defineEmits(['pick'])
const picks = computed(() => pricePicks(props.bid, props.ask, { side: props.side, option: props.option }))
const chosen = pick => pick.price !== null && Number(props.value) === Number(pick.price)
</script>

<template>
  <div class="term-picks" data-testid="price-picks">
    <div role="group" aria-label="Use a quoted price">
      <button v-for="pick in picks" :key="pick.key" type="button" :aria-pressed="chosen(pick)" :disabled="disabled || !pick.price"
              :title="pick.price ? 'Use this price' : 'Not quoted now'" @click="$emit('pick', pick.price)"><span>{{ pick.label }}</span> <b>{{ pick.price ?? '—' }}</b></button>
    </div>
    <small v-if="picks.every(pick => !pick.price)">No usable bid and ask right now. Type a price.</small>
    <small v-else-if="note">{{ note }}</small>
  </div>
</template>
