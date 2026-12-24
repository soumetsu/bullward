<script setup>
// The trading hours of a stock limit order, what they mean right now, and one press to the hours that trade now.
import { computed } from 'vue'
import { ORDER_HOURS, hoursNote } from '../orderHours'

const props = defineProps({ modelValue: String, market: String, remote: Boolean, disabled: Boolean })
const emit = defineEmits(['update:modelValue'])
const note = computed(() => hoursNote(props.modelValue, props.market, props.remote))
</script>

<template>
  <div class="term-hours">
    <label class="term-field">Trading hours
      <select :value="modelValue" :disabled="disabled" @change="emit('update:modelValue', $event.target.value)">
        <option v-for="item in ORDER_HOURS" :key="item.id" :value="item.id">{{ item.label }} · {{ item.span }}</option>
      </select>
    </label>
    <p v-if="note.text" data-testid="hours-note">{{ note.text }}
      <button v-if="note.offer" type="button" :disabled="disabled" @click="emit('update:modelValue', note.offer.id)">Use {{ note.offer.label.toLowerCase() }}</button></p>
  </div>
</template>
