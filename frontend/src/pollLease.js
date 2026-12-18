/** Best-effort cross-tab lease used to keep optional polling to one visible tab. */
export function readLease(storage, key, now = Date.now()) {
  try {
    const value = JSON.parse(storage?.getItem(key) ?? 'null')
    if (!value || typeof value.owner !== 'string' || !Number.isFinite(value.until) || value.until <= now) return null
    return value
  } catch { return null }
}

export function claimLease(storage, key, owner, now = Date.now(), ttlMs = 10_000) {
  const current = readLease(storage, key, now)
  if (current && current.owner !== owner) return false
  try {
    storage?.setItem(key, JSON.stringify({ owner, until: now + ttlMs }))
    try { return JSON.parse(storage?.getItem(key) ?? 'null')?.owner === owner }
    catch { return true }
  } catch { return true } // Private storage: permit this tab's optional polling.
}

export function releaseLease(storage, key, owner) {
  try {
    const current = readLease(storage, key, -Infinity)
    if (current?.owner === owner) storage?.removeItem(key)
  } catch { /* storage is optional */ }
}
