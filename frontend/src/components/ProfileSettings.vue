<script setup>
import { computed, ref, watch } from 'vue'
import { patchJson, postJson } from '../api'

const props = defineProps({
  profiles: { type: Array, required: true },
  profile: { type: Object, required: true },
})
const emit = defineEmits(['changed', 'select'])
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
      <select :value="profile.id" :disabled="saving" @change="emit('select', $event.target.value)">
        <option v-for="item in profiles" :key="item.id" :value="item.id">{{ item.avatar }} {{ item.name }}</option>
      </select>
    </label>
  </div>
  <div class="panel tool-panel portfolio-shortcut">
    <div>
      <h2>Paper portfolios</h2>
      <p>Open your portfolios to manage simulated balances, positions and orders.</p>
    </div>
    <a class="primary-link" href="/?source=paper">Manage paper portfolios</a>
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
</template>
