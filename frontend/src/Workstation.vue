<script setup>
import { ref } from 'vue'
import App from './App.vue'
import DemoDesk from './components/DemoDesk.vue'

const demo = ref(history.state?.bullwardDemo ?? null)
const returnAuthMode = ref('')

function setDemo(value) {
  demo.value = value
  const state = { ...history.state }
  if (value) state.bullwardDemo = value
  else delete state.bullwardDemo
  history.replaceState(state, '')
}

function enterDemo(authMode = '') {
  setDemo({ token: '', authMode })
}

function exitDemo() {
  returnAuthMode.value = demo.value.authMode || ''
  setDemo(null)
}
</script>

<template>
  <DemoDesk v-if="demo" :token="demo.token" @connected="setDemo({ ...demo, token: $event })" @exit="exitDemo" />
  <App v-else :initial-auth-mode="returnAuthMode" @open-demo="enterDemo" />
</template>
