<script setup>
// What LIVE shows instead of a page while nobody with a password is signed in on this profile.
import { computed } from 'vue'
import { routeHref } from '../routes'

const props = defineProps({
  access: { type: String, required: true }, profile: Object, account: Object, error: { type: String, default: '' }, popout: Boolean, disabled: Boolean,
})
defineEmits(['paper', 'use-account'])
const signInHref = routeHref('signin')
const passwordHref = routeHref('signup') + '&claim=1'
const text = computed(() => ({
  signed_out: `“${props.profile?.name}” is signed out. LIVE shows real accounts, so sign in with your password first.`,
  no_password: `“${props.profile?.name}” has no password. LIVE shows real accounts, so it needs a profile that only you can open.`,
  other_profile: `You are signed in as “${props.account?.name}”, but “${props.profile?.name}” is open. LIVE shows the accounts of the signed-in profile only.`,
}[props.access]))
</script>

<template>
  <main class="live-gate" data-testid="live-gate">
    <p v-if="access === 'checking'" role="status">{{ error || 'Checking your sign-in…' }}</p>
    <section v-else class="env-gate" aria-labelledby="live-gate-title">
      <h1 id="live-gate-title">LIVE needs a password</h1>
      <p>{{ text }}</p>
      <!-- A pop-out keeps its page and environment, so signing in happens in the main window. -->
      <p v-if="popout">Do that in the main window. This one continues by itself.</p>
      <div v-else class="env-gate-actions">
        <button v-if="access === 'other_profile'" type="button" class="primary-action" @click="$emit('use-account', account.id)">Open {{ account.name }}</button>
        <a v-if="access === 'no_password'" class="primary-link" :href="passwordHref">Set a password</a>
        <a v-if="access !== 'other_profile'" :class="{ 'primary-link': access === 'signed_out' }" :href="signInHref">{{ access === 'signed_out' ? 'Sign in' : 'Sign in to another profile' }}</a>
        <button type="button" :disabled="disabled" @click="$emit('paper')">Back to PAPER</button>
      </div>
    </section>
  </main>
</template>
