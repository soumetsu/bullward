import assert from 'node:assert/strict'
import { readdirSync, readFileSync } from 'node:fs'
import test from 'node:test'
import { compileScript, parse } from 'vue/compiler-sfc'

// The Vite build accepts a reference to a name that no longer exists, and it only fails when the line
// runs (a watcher, a click handler). This reads each component's script for names declared nowhere.
const BROWSER = new Set([
  'window', 'document', 'localStorage', 'sessionStorage', 'location', 'history', 'navigator', 'matchMedia',
  'requestAnimationFrame', 'cancelAnimationFrame', 'getComputedStyle', 'innerWidth', 'innerHeight',
  'MutationObserver', 'ResizeObserver', 'IntersectionObserver', 'Notification', 'Image', 'Audio', 'FileReader',
  'HTMLElement', 'indexedDB', 'speechSynthesis', 'SpeechSynthesisUtterance', 'MediaRecorder', 'MediaStream', 'RTCPeerConnection', 'Option',
  'defineProps', 'defineEmits', 'defineExpose', 'defineModel', 'withDefaults', 'arguments',
])

function undeclared(script) {
  const declared = new Set(), used = new Set()
  const declare = node => {
    if (!node) return
    if (node.type === 'Identifier') declared.add(node.name)
    else if (node.type === 'ObjectPattern') node.properties.forEach(p => declare(p.value ?? p.argument))
    else if (node.type === 'ArrayPattern') node.elements.forEach(declare)
    else declare(node.left ?? node.argument)
  }
  const visit = (node, parent, key) => {
    if (Array.isArray(node)) return node.forEach(child => visit(child, parent, key))
    if (typeof node?.type !== 'string') return
    if (node.type === 'Identifier') {
      const label = key === 'property' && !parent.computed || key === 'key' && !parent.computed
      if (!label && !['imported', 'exported', 'label'].includes(key)) used.add(node.name)
    }
    if (/Specifier$/.test(node.type)) declare(node.local)
    if (/Declarator$|Declaration$|Expression$|Method$/.test(node.type)) declare(node.id)
    node.params?.forEach(declare)
    if (node.type === 'CatchClause') declare(node.param)
    for (const [name, child] of Object.entries(node)) visit(child, node, name)
  }
  visit(script, {}, '')
  return [...used].filter(name => !declared.has(name) && !BROWSER.has(name) && !(name in globalThis))
}

const scriptOf = source => compileScript(parse(source).descriptor, { id: 'check' }).scriptSetupAst

test('the check reports a name left behind in a watcher', () => {
  const source = '<script setup>\nimport { ref, watch } from "vue"\nconst id = ref(1)\nwatch(id, () => { more.value = false })\n</script>'
  assert.deepEqual(undeclared(scriptOf(source)), ['more'])
})

test('no component script refers to an undeclared name', () => {
  const root = new URL('./', import.meta.url)
  const files = [
    'App.vue',
    ...readdirSync(new URL('components/', root)).map(name => 'components/' + name),
    ...readdirSync(new URL('components/markets/', root)).map(name => 'components/markets/' + name),
  ]
  for (const file of files.filter(name => name.endsWith('.vue'))) {
    const source = readFileSync(new URL(file, root), 'utf8')
    if (source.includes('<script setup')) assert.deepEqual(undeclared(scriptOf(source)), [], file)
  }
})
