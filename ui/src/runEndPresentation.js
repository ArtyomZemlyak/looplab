// Older run_abort records cover both deliberate finalization and interruption.
// The terminal reason alone cannot distinguish the two.
export function runEndText(reason, language = 'en') {
  const ru = language === 'ru'
  switch (reason) {
    case null:
    case undefined:
    case '':
    case 'done':
    case 'finalized':
      return ru ? 'Серия завершена' : 'Run finished'
    case 'aborted':
      return ru ? 'Серия закрыта, причина не уточнена' : 'Run closed, reason unspecified'
    case 'error':
      return ru ? 'Серия остановлена из-за ошибки' : 'Run stopped due to an error'
    case 'budget':
    case 'budget_exhausted':
      return ru ? 'Достигнут лимит ресурсов' : 'Resource limit reached'
    case 'no_eligible_candidate':
      return ru ? 'Серия завершена без подходящего результата' : 'Run finished without an eligible result'
    case 'stopped':
    case 'interrupted':
      return ru ? 'Серия прервана' : 'Run interrupted'
    default:
      return ru ? 'Работа серии завершена' : 'Run ended'
  }
}
