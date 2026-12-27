// The smallest DOM that Vue's runtime needs to mount a component, press a button and type. Tests only: it has no layout,
// no focus and no CSS, so what a page looks like needs a browser.
import { inspect } from 'node:util'

class Node {
  /** One line in a log. An assertion ignores this and prints a node with all that Vue hangs on it, so tests get handles only (mount.mjs). */
  [inspect.custom]() { return `<${this.tag ?? 'node'}> ${this.textContent.slice(0, 60)}` }
  constructor() { this.childNodes = []; this.parentNode = null }
  get nextSibling() { const siblings = this.parentNode?.childNodes; return siblings?.[siblings.indexOf(this) + 1] ?? null }
  insertBefore(child, anchor) {
    child.remove()
    this.childNodes.splice(anchor ? this.childNodes.indexOf(anchor) : this.childNodes.length, 0, child)
    child.parentNode = this
    return child
  }
  appendChild(child) { return this.insertBefore(child, null) }
  removeChild(child) { child.remove() }
  remove() {
    if (!this.parentNode) return
    this.parentNode.childNodes.splice(this.parentNode.childNodes.indexOf(this), 1)
    this.parentNode = null
  }
  get textContent() { return this.childNodes.map(node => node.textContent).join('') }
  set textContent(value) { for (const node of [...this.childNodes]) node.remove(); if (value !== '') this.appendChild(new Text(value)) }
}
class Text extends Node {
  constructor(value) { super(); this.nodeValue = String(value); this.nodeType = 3 }
  get textContent() { return this.nodeValue }
  set textContent(value) { this.nodeValue = value }
}
class Comment extends Node {
  constructor() { super(); this.nodeType = 8 }
  get textContent() { return '' }
  set textContent(_) { /* a comment shows nothing */ }
}
class Element extends Node {
  constructor(tag) {
    super()
    Object.assign(this, { tag, nodeType: 1, attrs: {}, listeners: {}, style: { setProperty(name, value) { this[name] = value } }, typed: '', disabled: false, checked: false, selected: false, multiple: false, open: false, className: '' })
  }
  get tagName() { return this.tag.toUpperCase() }
  setAttribute(name, value) { this.attrs[name] = String(value); if (name === 'value') this.typed = String(value); if (name === 'disabled') this.disabled = true }
  removeAttribute(name) { delete this.attrs[name]; if (name === 'disabled') this.disabled = false }
  getAttribute(name) { return this.attrs[name] ?? null }
  hasAttribute(name) { return name in this.attrs }
  addEventListener(type, listener) { (this.listeners[type] ??= []).push(listener) }
  removeEventListener(type, listener) { this.listeners[type] = (this.listeners[type] ?? []).filter(item => item !== listener) }
  /** Like a browser, a select has the value of its selected option. */
  get value() {
    if (this.tag === 'select') return this.options.find(option => option.selected)?.value ?? this.typed
    return this.tag === 'option' && !this.typed ? this.textContent : this.typed
  }
  set value(value) {
    this.typed = value
    if (this.tag === 'select') for (const option of this.options) option.selected = option.value === String(value)
  }
  get options() { return walk(this).filter(node => node.tag === 'option') }
  get selectedIndex() { return this.options.findIndex(option => option.selected) }
  set selectedIndex(index) { this.options.forEach((option, at) => { option.selected = at === index }) }
  get type() { return this.attrs.type ?? (this.tag === 'select' ? 'select-one' : 'text') }
  set type(value) { this.attrs.type = value }
  focus() {}
  /** There is no layout: everything is a point in the corner. */
  getBoundingClientRect() { return { left: 0, right: 0, top: 0, bottom: 0, width: 0, height: 0 } }
  getRootNode() { return globalThis.document }
}
export const walk = node => node.childNodes.flatMap(child => child.nodeType === 1 ? [child, ...walk(child)] : [])

function storage() {
  const items = new Map()
  return { getItem: key => items.get(key) ?? null, setItem: (key, value) => items.set(key, String(value)), removeItem: key => items.delete(key) }
}

/** Puts a LIVE page's globals in place and returns a function that takes them away again. */
export function installDom(address) {
  const events = new Element('window'), location = new URL(address, 'http://localhost')
  const document = {
    hidden: false, title: '', activeElement: null, body: new Element('body'), documentElement: Object.assign(new Element('html'), { dataset: {}, classList: { toggle() {} } }), getElementById: () => null, querySelector: name => name === 'body' ? document.body : null, addEventListener() {}, removeEventListener() {},
    createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag), createTextNode: value => new Text(value), createComment: () => new Comment(),
  }
  const window = { document, location, open: () => null, scrollTo() {}, listeners: events.listeners,
    addEventListener: (...args) => events.addEventListener(...args), removeEventListener: (...args) => events.removeEventListener(...args),
    dispatchEvent: event => { for (const listener of events.listeners[event.type] ?? []) listener(event) } }
  const globals = { document, window, location, localStorage: storage(), sessionStorage: storage(), Element, SVGElement: class {}, ShadowRoot: class {}, Document: class {},
    MutationObserver: class { observe() {} disconnect() {} }, fetch: undefined }
  const before = Object.keys(globals).map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)])
  for (const [name, value] of Object.entries(globals)) Object.defineProperty(globalThis, name, { value, configurable: true, writable: true, enumerable: true })
  return () => { for (const [name, descriptor] of before) if (descriptor) Object.defineProperty(globalThis, name, descriptor); else delete globalThis[name] }
}
