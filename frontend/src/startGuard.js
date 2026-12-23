// Prompt 87 (AC-1): Start fixes its destination before any await. After the await, it posts only if the desk still
// shows the same portfolio and the same ready preview; otherwise the owner reviews the new preview and starts again.
export function startTargetChanged(fixed, current) {
  return Boolean(current.disposed) || current.book !== fixed.book || current.context !== fixed.context || !current.ready
}
