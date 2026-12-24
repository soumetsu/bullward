export const explainInChatKey = Symbol('explain in chat')
export const EXPLAIN_QUESTION_LIMIT = 160

const termsBySection = new Map([
  ['Automation setup', ['horizon', 'overnight hold', 'flat by close', 'evidence gate', 'correlated cluster cap']],
  ['Automation pause', ['protective exit']],
  ['Latest decisions', ['protective exit', 'uncertain order']],
  ['Standing automation settings', ['standing automation', 'horizon', 'overnight hold', 'daily loss limit', 'expectancy margin', 'fit margin']],
  ['Replay automation', ['SMA crossover', 'AI trade review']],
  ['LIVE orders', ['protective order', 'kill switch']],
  ['Live Automation', ['observing', 'arming', 'evidence bar', 'risk per trade', 'software stop', 'hand-over']],
  ['LIVE accounts', ['buying power', 'settled cash', 'connection state', 'partial total', 'price source']],
  ['Strategy recommendations', ['evidence gate', 'base bar', 'walk-forward scorecards']],
])

export function buildExplainQuestion(term, section) {
  if (!termsBySection.get(section)?.includes(term)) return ''
  const question = `Explain '${term}' in Bullward's ${section}, briefly, for this app.`
  return question.length <= EXPLAIN_QUESTION_LIMIT ? question : ''
}

const registeredQuestions = new Set(
  [...termsBySection].flatMap(([section, terms]) => terms.map(term => buildExplainQuestion(term, section))),
)

export function isExplainQuestion(question) {
  return registeredQuestions.has(question)
}
