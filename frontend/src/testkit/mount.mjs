// Mounts the real components of the LIVE pages in Node against a fake backend, without a browser and without a dependency
// that the app does not have already. Tests only.
import { existsSync, readFileSync } from 'node:fs'
import { createRequire, registerHooks } from 'node:module'
import { fileURLToPath } from 'node:url'
import { compileScript, parse } from 'vue/compiler-sfc'
import { installDom, walk } from './dom.mjs'

const SRC = new URL('../', import.meta.url)
const VUE = 'testkit:vue', mounted = new Set()
let vue

/** Vue looks for the document once, when it is loaded, and another test file may have loaded it without one: take a new copy. */
function freshVue() {
  const require = createRequire(import.meta.url), own = /[\\/](@vue[\\/]runtime-dom|vue)[\\/][^@]*$/
  const cached = Object.entries(require.cache).filter(([file]) => own.test(file))
  for (const [file] of cached) delete require.cache[file]
  const copy = require('vue')
  for (const file of Object.keys(require.cache)) if (own.test(file)) delete require.cache[file]
  for (const [file, module] of cached) require.cache[file] = module
  return copy
}

/**
 * The build's rules, as far as the components need them: imports without an ending, `.vue` files and styles. The app's modules
 * get a mark, so each start has its own copies: some of them read the page's address once, when they are loaded.
 */
let mark = '', starts = 0
const kitUrl = url => ({ url: url + mark, shortCircuit: true })
function resolve(specifier, context, next) {
  if (specifier === 'vue' && context.parentURL?.startsWith(SRC.href)) return { url: VUE, format: 'module', shortCircuit: true }
  if (specifier.startsWith('.') && context.parentURL?.startsWith(SRC.href)) {
    const url = new URL(specifier, context.parentURL).href
    if (!existsSync(fileURLToPath(url)) && existsSync(fileURLToPath(url + '.js'))) return kitUrl(url + '.js')
    if (context.parentURL.endsWith(mark)) return kitUrl(url)
  }
  return next(specifier, context)
}
function load(url, context, next) {
  if (url.endsWith('.css' + mark)) return { format: 'module', source: '', shortCircuit: true }
  if (url === VUE) return { format: 'module', source: `export const { ${Object.keys(vue).join(', ')} } = globalThis[Symbol.for('${VUE}')]`, shortCircuit: true }
  if (!url.endsWith('.vue' + mark)) return next(url, context)
  const filename = fileURLToPath(url)
  const { descriptor } = parse(readFileSync(filename, 'utf8'), { filename })
  return { format: 'module', source: compileScript(descriptor, { id: 'test', inlineTemplate: true }).content, shortCircuit: true }
}

/** Opens a page at this address. `component` loads one of `components/`, or `../App`. */
export async function start(address = '/?env=live') {
  const restore = installDom(address)
  mark = '?kit' + ++starts
  vue = globalThis[Symbol.for(VUE)] = freshVue()
  const hooks = registerHooks({ resolve, load })
  return { stop() { hooks.deregister(); restore() }, module: name => import(new URL(name + mark, SRC)), component: async name => (await import(new URL('components/' + name + '.vue' + mark, SRC))).default }
}

/** Lets every answer arrive and every change reach the page. */
export async function settle(turns = 40) {
  for (let turn = 0; turn < turns; turn++) {
    await new Promise(done => setImmediate(done))
    await vue.nextTick()
  }
}

/**
 * The fake backend. `answer(method, path, body)` returns the JSON of a route, `fail(status, detail)`, DOWN when nothing
 * answers, or HOLD to leave the request waiting until `release(answer)`, which takes the oldest one, or the one at `index`.
 */
export const DOWN = Symbol('down'), HOLD = Symbol('hold')
export const fail = (status, detail) => ({ status, detail, failed: true })
let waiting = []
export function backend(answer) {
  const calls = []
  globalThis.fetch = async (url, options = {}) => {
    const method = options.method ?? 'GET', path = String(url)
    calls.push(method + ' ' + path)
    let result = answer(method, path, options.body && JSON.parse(options.body))
    if (result === HOLD) result = await new Promise(done => waiting.push(done))
    if (result === DOWN) throw new TypeError('fetch failed')
    const status = result?.failed ? result.status : 200
    return { status, ok: status < 400, json: async () => structuredClone(result?.failed ? { detail: result.detail } : result) }
  }
  return { calls, release: async (result, index = 0) => { waiting.splice(index, 1)[0](result); await settle() } }
}

const label = node => node.textContent.replace(/\s+/g, ' ').trim()

/**
 * What a test gets instead of a node. A failed assertion prints its values 1000 levels deep and ignores custom printing, and
 * from a node that reaches Vue and every component, which took all the memory of the machine. The private field cannot be printed.
 */
class Handle {
  #node
  constructor(node) { this.#node = node }
  get text() { return label(this.#node) }
  get disabled() { return this.#node.disabled }
  get value() { return this.#node.value }
  /** The texts of the choices of a select. */
  get options() { return this.#node.options.map(label) }
  /** Whether it is inside a closed `<details>` of the page. */
  get folded() {
    for (let node = this.#node; node; node = node.parentNode) if (node.tag === 'details' && !node.open) return true
    return false
  }
  /** Calls the listeners with this event. Returns whether one of them prevented the browser's own action. */
  fire(type, event = {}) {
    let prevented = false
    for (const listener of this.#node.listeners[type] ?? []) listener({ target: this.#node, currentTarget: this.#node, preventDefault() { prevented = true }, stopPropagation() {}, ...event })
    return prevented
  }
  /** Like a browser, a button of a form sends the form, unless it has another type. A `form` attribute names a form elsewhere on the page. */
  press() {
    if (this.fire('click') || (this.#node.attrs.type ?? 'submit') !== 'submit') return
    const named = this.#node.attrs.form
    for (let node = this.#node.parentNode; node; node = node.parentNode) {
      const form = named ? walk(node).find(inner => inner.tag === 'form' && inner.attrs.id === named) : node.tag === 'form' && node
      if (form) return new Handle(form).fire('submit')
    }
  }
  set(value) {
    this.#node.value = value
    this.fire('input')
    this.fire('change')
  }
  /** Ticks a checkbox, or unticks it. */
  check(on = true) {
    this.#node.checked = on
    this.fire('change')
  }
}

export function mount(component, props = {}) {
  const root = document.createElement('div'), app = vue.createApp(component, props)
  app.mount(root)
  const find = test => { const node = walk(root).find(test); return node && new Handle(node) }
  const inside = name => walk(root).find(node => node.tag === 'label' && label(node).startsWith(name))?.childNodes.find(node => ['input', 'select'].includes(node.tag))
  const page = {
    text: () => label(root),
    id: name => find(node => node.attrs['data-testid'] === name),
    button: name => find(node => node.tag === 'button' && label(node).startsWith(name)),
    field: name => { const node = inside(name); return node && new Handle(node) },
    /** Whether the page has an element with this test id, or a button or field that starts with these words. */
    has: name => Boolean(page.id(name) ?? page.button(name) ?? page.field(name)),
    /** The texts of the buttons that say they are pressed. */
    pressed: () => walk(root).filter(node => node.tag === 'button' && String(node.attrs['aria-pressed']) === 'true').map(label),
    /** Like a browser, a press on a disabled button does nothing. */
    async press(name) {
      const button = page.id(name) ?? page.button(name)
      if (!button) throw new Error('No button: ' + name)
      if (!button.disabled) button.press()
      await settle()
    },
    async type(name, value) { page.field(name).set(value); await settle() },
    close() { if (mounted.delete(page)) app.unmount() },
  }
  mounted.add(page)
  return page
}
/** After each test, also a failed one: a component left behind keeps its timers, and a request without an answer holds the page. */
export async function closeAll() {
  for (const page of mounted) page.close()
  globalThis.fetch = async () => { throw new TypeError('fetch failed') }
  for (const done of waiting.splice(0)) done(DOWN)
  await settle()
}
