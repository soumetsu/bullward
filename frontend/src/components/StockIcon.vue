<script setup>
import { ref } from 'vue'
defineProps({ symbol: String })
const missing = ref('')
</script>

<template>
  <span class="stock-icon" aria-hidden="true">
    <img v-if="missing !== symbol" :key="symbol" :src="'/api/stocks/logo?symbol=' + encodeURIComponent(symbol)"
         alt="" @error="missing = symbol">
    <template v-else>{{ symbol.slice(0, 2) }}</template>
  </span>
</template>

<style scoped>
.stock-icon { display:grid; place-items:center; flex:none; width:34px; height:34px; background:#eef4ef; color:#245640; border-radius:8px; font-size:13px; font-weight:650; overflow:hidden; }
img { width:100%; height:100%; object-fit:contain; background:white; }
/* The letters that stand in for a missing logo. */
:global([data-theme=dark] #app .stock-icon) { background:#1d2a23; color:#cfe6d8; }
</style>
