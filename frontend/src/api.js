export async function requestJson(url, options) {
  const response = await fetch(url, { cache: 'no-store', ...options })
  let data
  try { data = await response.json() }
  catch (cause) {
    if (cause.name === 'AbortError') throw cause
    const error = new Error(`Workstation returned HTTP ${response.status} without readable JSON. Check service status and order history.`)
    error.status = response.status
    throw error
  }
  if (!response.ok) {
    const error = new Error(typeof data.detail === 'string' ? data.detail : `Request failed (HTTP ${response.status}).`)
    error.status = response.status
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
