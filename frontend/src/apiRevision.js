// Prompt 87 (G20): the browser/backend contract revision. Keep equal to API_REVISION in backend/main.py.
export const API_REVISION = 101

// Returns null when the running backend matches this page, otherwise a message for the owner. A backend that is
// unreachable is not reported here (other requests already say "Backend unavailable").
export async function backendRevisionProblem(fetchImpl = globalThis.fetch) {
  let data
  try {
    const response = await fetchImpl('/api/health', { cache: 'no-store' })
    if (!response.ok) return null
    data = await response.json()
  } catch {
    return null
  }
  const running = Number.isInteger(data?.api_revision) ? data.api_revision : null
  if (running === API_REVISION) return null
  const which = running === null || running < API_REVISION ? 'older' : 'newer'
  return `The running backend is ${which} than this page (backend ${running ?? 'unknown'}, page ${API_REVISION}). `
    + 'Restart the services or reload the page before starting automation.'
}
