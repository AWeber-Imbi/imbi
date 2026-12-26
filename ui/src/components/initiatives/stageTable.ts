import type { InitiativeStage } from '@/types'

const NAME = /^[a-z0-9][a-z0-9_-]*$/

export const blankStage = (): InitiativeStage => ({
  approver: { agent: null, role: null },
  environment: null,
  exit: 'finished',
  fact: null,
  holder: holderOf(''),
  instructions: '',
  on_failed_check: 'hold',
  on_no: null,
  promote: false,
  review_agent: null,
  stage: '',
})

/** The facts that a stage can wait for, for every pull request of a ticket. */
export const FACTS = {
  deployed: 'the work is deployed',
  merged: 'every pull request is merged',
  pr_ready: 'every pull request is ready for review',
  released: 'the work is released',
} as const

export const factText = ({ environment, fact }: InitiativeStage) =>
  fact && `${FACTS[fact]}${environment ? ` to ${environment}` : ''}`

export const OWNER_TEAM = 'owner_team'

/** The holder of the value `agent:…`, `team:…`, `owner_team`, or `''` for
 * roles. */
export function holderOf(
  value: string,
): NonNullable<InitiativeStage['holder']> {
  const [kind, slug] = value.split(':')
  return {
    agent: null,
    owner_team: value === OWNER_TEAM,
    roles: [],
    team: null,
    ...(slug && { [kind]: slug }),
  }
}

export const holderValue = ({ holder }: InitiativeStage) =>
  holder?.agent
    ? `agent:${holder.agent}`
    : holder?.team
      ? `team:${holder.team}`
      : holder?.owner_team
        ? OWNER_TEAM
        : ''

/** The table without a stage; a no that went to it closes the ticket. */
export const removeStage = (stages: InitiativeStage[], at: number) =>
  stages
    .filter((_, i) => i !== at)
    .map((s) => (s.on_no === stages[at].stage ? { ...s, on_no: null } : s))

/** The problem of each stage, as the server checks them. */
export function stageErrors(stages: InitiativeStage[]): (string | undefined)[] {
  const workers = new Set(stages.map((s) => s.holder?.agent).filter(Boolean))
  return stages.map((row, at) => {
    const { approver, environment, exit, fact, holder, on_no, stage } = row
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
    if (exit === 'fact') {
      if (fact === 'deployed' && !environment) return 'Choose an environment.'
      const before = stages
        .slice(0, at)
        .filter((s) => s.fact === 'deployed')
        .pop()
      if (
        row.promote &&
        fact === 'deployed' &&
        (!before || before.environment === environment)
      )
        return 'A stage before this one must wait for a deploy to another environment.'
      return undefined
    }
    return holderValue(row) || holder?.roles?.length
      ? undefined
      : 'Choose who does this stage.'
  })
}
