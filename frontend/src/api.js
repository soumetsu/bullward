import { environmentRequest } from './environment.js'

export function responseErrorMessage(data, status) {
  if (typeof data?.detail === 'string') return data.detail
  if (Array.isArray(data?.detail)) {
    const messages = data.detail.map(item => typeof item?.msg === 'string'
      ? item.msg.replace(/^Value error,\s*/i, '')
      : '').filter(Boolean)
    if (messages.length) return [...new Set(messages)].join(' · ')
  }
  if (typeof data?.detail?.message === 'string') return data.detail.message
  return `Request failed (HTTP ${status}).`
}

// Every page request goes through here, so this is the one place that names the environment (see environment.js).
export async function requestJson(url, options) {
  const request = environmentRequest(url, options)
  let response
  try {
    response = await fetch(url, { cache: 'no-store', ...request })
  } catch (cause) {
    if (cause?.name === 'AbortError') throw cause
    const error = new Error('Backend unavailable (restarting or stopped). Try again shortly.')
    error.code = 'backend_unavailable'
    error.cause = cause
    throw error
  }
  if (response.status === 204) return null
  let data
  try { data = await response.json() }
  catch (cause) {
    if (cause.name === 'AbortError') throw cause
    if (response.status === 502 || response.status === 503 || response.status === 504) {
      const error = new Error('Backend unavailable (restarting or stopped). Try again shortly.')
      error.code = 'backend_unavailable'
      error.status = response.status
      throw error
    }
    const error = new Error(`Workstation returned HTTP ${response.status} without readable JSON. Check service status and order history.`)
    error.status = response.status
    throw error
  }
  if (!response.ok) {
    const error = new Error(responseErrorMessage(data, response.status))
    error.status = response.status
    error.detail = data?.detail
    throw error
  }
  return data
}

export function postJson(url, data, signal) {
  return requestJson(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
    signal,
  })
}

export function patchJson(url, data) {
  return requestJson(url, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  })
}

export function putJson(url, data, signal) {
  return requestJson(url, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
    signal,
  })
}
