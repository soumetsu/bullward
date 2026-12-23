<script setup>
import { LIVE, PAPER } from '../environment'

defineProps({ env: { type: String, required: true }, disabled: Boolean })
defineEmits(['switch'])
const choices = [
  { env: PAPER, label: 'PAPER', title: 'Simulated portfolios' },
  { env: LIVE, label: 'LIVE', title: 'Real accounts' },
]
</script>

<template>
  <div class="env-switch" role="group" aria-label="Environment" :data-env="env" data-testid="environment-switch">
    <button v-for="choice in choices" :key="choice.env" type="button" :data-env="choice.env" :aria-pressed="choice.env === env"
            :disabled="disabled" :title="disabled ? 'Wait until the request is answered' : choice.title"
            @click="choice.env !== env && $emit('switch', choice.env)">{{ choice.label }}</button>
  </div>
</template>

<style>
.env-switch { display:inline-flex; flex:none; border:1px solid var(--term-border-strong); border-radius:var(--term-radius); overflow:hidden; }
#app .env-switch button { min-height:30px; padding:0 9px; border:0; border-radius:0; background:transparent; color:var(--term-text-muted); font:700 11px/1 var(--term-mono); letter-spacing:.06em; }
#app .env-switch button:hover:enabled { background:var(--term-hover); color:var(--term-text); }
#app .env-switch button:focus-visible { outline:2px solid var(--term-accent); outline-offset:-2px; }
#app .env-switch button[aria-pressed="true"] { background:var(--term-hover); color:var(--term-text); }
#app .env-switch button[data-env="live"][aria-pressed="true"] { background:var(--env-live); color:var(--env-live-text); }
[data-theme=dark] #app .env-switch button { background:transparent; color:var(--term-text-muted); }
[data-theme=dark] #app .env-switch button[aria-pressed="true"] { background:#262626; color:var(--term-text); }
[data-theme=dark] #app .env-switch button[data-env="live"][aria-pressed="true"] { background:var(--env-live); color:var(--env-live-text); }
#app .env-bar { position:sticky; top:0; z-index:95; display:flex; align-items:center; justify-content:center; gap:8px; height:30px; padding:0 16px; background:var(--env-live); color:var(--env-live-text); font-size:12.5px; line-height:1.4; text-align:center; }
#app .env-bar strong, #app .env-bar span { color:inherit; }
#app .env-bar span::before { content:"· "; }
#app .env-bar strong { font:700 12.5px/1.4 var(--term-mono); letter-spacing:.05em; }
/* Drawers start below the bar, so nothing on a LIVE page ever covers it. */
[data-environment=live] #app :is(.side-open, .nav-drawer-layer) { top:30px; }
/* On a phone the switch would squeeze the page links into a tall column, so they get a row of their own. */
@media (max-width:650px) { #app .app-header nav { flex:1 1 100%; } }
@media (max-width:560px) { #app .env-bar span { display:none; } }
.app-header nav a.paper-running:not(.profile-button) { display:inline-flex; align-items:center; gap:6px; border:0; padding:2px 0; color:var(--term-text-muted); font-size:12px; white-space:nowrap; }
.app-header nav a.paper-running::before { content:""; width:7px; height:7px; border-radius:50%; background:currentColor; }
.app-header nav a.paper-running:not(.profile-button):hover { color:var(--term-text); text-decoration:underline; }
[data-theme=dark] #app .app-header nav a.paper-running { color:var(--term-text-muted); }
#app .env-mismatch { margin:0; padding:6px 16px; border-bottom:1px solid var(--term-border-strong); background:var(--term-surface-alt); color:var(--term-text); font-size:13px; text-align:center; }
.env-note { display:flex; flex-wrap:wrap; align-items:center; gap:10px 16px; margin:0; padding:12px 14px; border:1px solid var(--term-border); border-radius:var(--term-radius); background:var(--term-surface); font-size:14px; }
.env-note strong { margin-right:4px; }
.env-gate { max-width:640px; }
.env-gate h1 { font-size:24px; }
.env-gate p { margin:0 0 14px; font-size:14px; line-height:1.5; }
.env-gate-actions { display:flex; flex-wrap:wrap; align-items:center; gap:10px; }
</style>
