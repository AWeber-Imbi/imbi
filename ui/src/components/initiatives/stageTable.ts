import type { InitiativeStage } from '@/types'

const NAME = /^[a-z0-9][a-z0-9_-]*$/

export const blankStage = (): InitiativeStage => ({
  approver: { agent: null, role: null },
  exit: 'finished',
  holder: holderOf(''),
  instructions: '',
  on_no: null,
  stage: '',
})

/** The holder of the value `agent:…`, `team:…`, or `''` for roles. */
export function holderOf(value: string): InitiativeStage['holder'] {
  const [kind, slug] = value.split(':')
  return { agent: null, roles: [], team: null, ...(slug && { [kind]: slug }) }
}

export const holderValue = ({ holder }: InitiativeStage) =>
  holder?.agent
    ? `agent:${holder.agent}`
    : holder?.team
      ? `team:${holder.team}`
      : ''

/** The table without a stage; a no that went to it closes the ticket. */
export const removeStage = (stages: InitiativeStage[], at: number) =>
  stages
    .filter((_, i) => i !== at)
    .map((s) => (s.on_no === stages[at].stage ? { ...s, on_no: null } : s))

/** The problem of each stage, as the server checks them. */
export function stageErrors(stages: InitiativeStage[]): (string | undefined)[] {
  const workers = new Set(stages.map((s) => s.holder?.agent).filter(Boolean))
  return stages.map(({ approver, exit, holder, on_no, stage }, at) => {
    const earlier = stages.slice(0, at).map((s) => s.stage)
    if (!NAME.test(stage))
      return 'Give the stage a name with letters, digits, and hyphens.'
    if (earlier.includes(stage)) return 'Two stages have this name.'
    if (exit === 'decision') {
      if (on_no && !earlier.includes(on_no))
        return `${on_no} is not before this stage. Change where a no goes.`
      if (approver?.agent && workers.has(approver.agent))
        return 'This agent does work in another stage. It cannot approve it.'
      return undefined
    }
    return holder?.agent || holder?.team || holder?.roles?.length
      ? undefined
      : 'Choose who does this stage.'
  })
}
