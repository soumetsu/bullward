<script setup>
import AutomationBadge from './AutomationBadge.vue'
import { automationCounts } from '../accounts.js'
import { computed, ref, watch } from 'vue'
import { patchJson, postJson } from '../api'
import { preferenceSummary, profileKindLabel } from '../accounts.js'
import { IS_LIVE } from '../environment'
import { routeHref } from '../routes'
import AIProviders from './AIProviders.vue'

const props = defineProps({
  profiles: { type: Array, required: true },
  profile: { type: Object, required: true },
  portfolios: { type: Array, default: () => [] },
  account: { type: Object, default: null },
  preferences: { type: Object, default: null },
  locked: Boolean,
})
const emit = defineEmits(['changed', 'select', 'sign-out'])
const signedIn = computed(() => Boolean(props.account && props.account.id === props.profile.id))
const onboardingHref = routeHref('onboarding')
const claimHref = routeHref('signup') + '&claim=1'
const signUpHref = routeHref('signup')
const signInHref = routeHref('signin')
const paperHref = routeHref('paper')
const stamp = value => value ? new Date(value).toLocaleString('en-US', { dateStyle: 'medium', timeStyle: 'short' }) : '—'
const avatars = {
  '👤': 'Person', '🙂': 'Smile', '🦉': 'Owl', '🦊': 'Fox', '🐻': 'Bear',
  '🐼': 'Panda', '🤖': 'Robot', '🌿': 'Fern',
}
const editingNew = ref(false)
const name = ref('')
const avatar = ref('')
const bio = ref('')
const saving = ref(false)
const error = ref('')
const choices = computed(() => avatar.value in avatars || !avatar.value ? avatars : { ...avatars, [avatar.value]: 'Current picture' })

function resetForm(create = false) {
  editingNew.value = create
  name.value = create ? '' : props.profile.name
  avatar.value = create ? '👤' : props.profile.avatar || '👤'
  bio.value = create ? '' : props.profile.bio ?? ''
  error.value = ''
}

async function save() {
  if (saving.value || !name.value.trim()) return
  error.value = ''
  saving.value = true
  const payload = { name: name.value.trim(), avatar: avatar.value, bio: bio.value.trim() }
  try {
    const profile = editingNew.value
      ? await postJson('/api/profiles', payload)
      : await patchJson(`/api/profiles/${props.profile.id}`, payload)
    editingNew.value = false
    emit('changed', profile.id)
  } catch (cause) {
    error.value = cause.message
  } finally {
    saving.value = false
  }
}

watch(() => props.profile.id, () => resetForm(), { immediate: true })
</script>

<template>
  <div class="page-heading">
    <div>
      <h1>User accounts</h1>
      <p class="intro">Manage your local user identity, picture and bio.</p>
    </div>
    <label class="book-picker">
      Active user account
      <select :value="profile.id" :disabled="saving || locked" @change="emit('select', $event.target.value)">
        <option v-for="item in profiles" :key="item.id" :value="item.id">{{ item.avatar }} {{ item.name }} · {{ item.has_credentials ? 'Password' : 'Local' }}</option>
      </select>
    </label>
  </div>
  <section class="panel tool-panel account-security" aria-labelledby="account-security-heading" data-testid="account-security">
    <header class="account-security-head">
      <div>
        <p class="eyebrow">ACCOUNT &amp; SECURITY</p>
        <h2 id="account-security-heading">{{ profile.name }}</h2>
      </div>
      <span class="account-badge" :data-kind="signedIn ? 'signed-in' : profile.has_credentials ? 'protected' : 'local'">{{ profileKindLabel(profile, account) }}</span>
    </header>
    <dl v-if="signedIn" class="account-facts">
      <div><dt>Username / email</dt><dd class="term-mono">{{ account.login }}</dd></div>
      <div><dt>Created</dt><dd>{{ stamp(account.created_at) }}</dd></div>
      <div><dt>Last sign-in</dt><dd>{{ stamp(account.last_login_at) }}</dd></div>
      <div><dt>Session</dt><dd>This browser · HttpOnly cookie · shared by tabs and pop-outs</dd></div>
    </dl>
    <p v-else-if="!profile.has_credentials" class="account-note">This local profile has no password. Anyone using this workstation can open and change it. Set a password to protect its portfolios, watchlists and preferences.</p>
    <div class="account-tools">
      <button v-if="signedIn" type="button" @click="emit('sign-out')">Sign out</button>
      <template v-else-if="!profile.has_credentials">
        <a class="primary-link" :href="claimHref">Set a password</a>
        <a :href="signUpHref">Create a separate account</a>
        <a v-if="profiles.some(item => item.has_credentials)" :href="signInHref">Sign in</a>
      </template>
    </div>
    <div class="account-preferences">
      <div class="line">
        <h3>Trading preferences</h3>
        <a :href="onboardingHref" data-testid="edit-preferences">{{ preferences?.updated_at ? 'Edit preferences' : 'Start setup' }}</a>
      </div>
      <dl v-if="preferences?.updated_at" class="account-facts compact">
        <div v-for="[label, value] in preferenceSummary(preferences)" :key="label"><dt>{{ label }}</dt><dd>{{ value }}</dd></div>
      </dl>
      <p v-else class="account-note">Not set up yet. Answer a few questions to preselect your horizon, seed a watchlist and pick dashboard markets.</p>
    </div>
  </section>
  <div v-if="IS_LIVE" class="panel tool-panel portfolio-shortcut">
    <div>
      <h2>Accounts</h2>
      <p>Open your real accounts.</p>
    </div>
    <a class="primary-link" :href="routeHref('accounts')">Open Accounts</a>
  </div>
  <div v-else class="panel tool-panel portfolio-shortcut">
    <div>
      <h2>Paper portfolios <AutomationBadge :counts="automationCounts(portfolios)" /></h2>
      <p>Open your portfolios to manage simulated balances, positions and orders.</p>
    </div>
    <a class="primary-link" :href="paperHref">Manage paper portfolios</a>
  </div>
  <section class="panel tool-panel profile-settings" aria-labelledby="profile-form-heading">
    <div class="account-tools">
      <div class="profile-preview">
        <span class="profile-avatar large-avatar" aria-hidden="true">{{ avatar }}</span>
        <h2 id="profile-form-heading">{{ editingNew ? 'Create a user account' : 'Edit user account' }}</h2>
      </div>
      <button v-if="!editingNew" type="button" :disabled="saving" @click="resetForm(true)">New user account</button>
    </div>
    <form class="account-form" @submit.prevent="save">
      <p v-if="editingNew" class="wide-field form-note">Creates a separate local user with its own default paper portfolio.</p>
      <label>User display name <input v-model="name" maxlength="48" autocomplete="nickname" required :disabled="saving"></label>
      <label>Profile picture
        <select v-model="avatar" :disabled="saving">
          <option v-for="(label, picture) in choices" :key="picture" :value="picture">{{ picture }} {{ label }}</option>
        </select>
      </label>
      <label class="wide-field">Bio <textarea v-model="bio" rows="3" maxlength="160" :disabled="saving"></textarea></label>
      <div class="account-tools">
        <button class="primary-action" :disabled="saving || !name.trim()">{{ editingNew ? 'Create user account' : 'Save user account' }}</button>
        <button v-if="editingNew" type="button" :disabled="saving" @click="resetForm()">Cancel</button>
      </div>
    </form>
    <p v-if="error" role="alert">{{ error }}</p>
  </section>
  <AIProviders />
</template>

<style>
.account-security { margin-bottom: 18px; }
.account-security-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
.account-security-head h2 { margin: 0; }
.account-badge { flex: none; padding: 3px 8px; border: 1px solid currentColor; border-radius: 3px; font: 700 11px/1.4 var(--term-mono); letter-spacing: .04em; color: var(--term-text-muted); }
.account-badge[data-kind="signed-in"] { color: var(--term-pos); }
.account-badge[data-kind="protected"] { color: var(--term-accent); }
.account-facts { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 0; margin: 0 0 12px; border: 1px solid var(--term-border); border-radius: var(--term-radius); }
.account-facts div { padding: 8px 12px; border-right: 1px solid var(--term-border); border-bottom: 1px solid var(--term-border); }
.account-facts dt { font: 700 10.5px/1.5 var(--term-mono); letter-spacing: .06em; text-transform: uppercase; color: var(--term-text-muted); }
.account-facts dd { margin: 2px 0 0; font-size: 13px; }
.account-facts.compact dd { font-size: 12.5px; }
.account-note { margin: 0 0 12px; padding: 8px 10px; border-left: 3px solid var(--term-warn-border); background: var(--term-warn-soft); font-size: 13px; }
.account-security .account-tools { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; margin-bottom: 14px; }
.account-preferences { padding-top: 12px; border-top: 1px solid var(--term-border); }
.account-preferences .line { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 10px; }
.account-preferences h3 { margin: 0; font-size: 14px; }
[data-theme=dark] #app .account-badge[data-kind="signed-in"] { color: var(--term-pos); }
[data-theme=dark] #app .account-badge[data-kind="protected"] { color: var(--term-accent-hover); }
[data-theme=dark] #app .account-note { background: var(--term-warn-soft); }
[data-theme=dark] #app .account-facts dt { color: var(--term-text-muted); }
</style>
