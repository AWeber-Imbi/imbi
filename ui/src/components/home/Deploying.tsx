import { formatElapsed } from '@/components/agents/taskEvents'
import { useRecentDeployments } from '@/hooks/useRecentDeployments'

import { useEnvironmentName } from './queries'
import { Empty, Panel } from './ui'

/** Deploys that have started and not completed. */
export function Deploying({ orgSlug }: { orgSlug: string }) {
  // ponytail: reads the newest 50 deploys, like the old dashboard; a
  // deploy older than those is not listed.
  const { data, dataUpdatedAt } = useRecentDeployments(orgSlug, 50)
  const nameOf = useEnvironmentName(orgSlug)
  if (!data) return null
  const open = data.filter((d) => d.completed_at == null)
  return (
    <Panel title="Deploying">
      {open.length === 0 ? (
        <Empty>Nothing is deploying.</Empty>
      ) : (
        <ul className="text-secondary flex flex-col gap-1 text-[13px]">
          {open.map((d) => {
            const age = dataUpdatedAt - Date.parse(d.occurred_at)
            return (
              <li className="truncate" key={d.id}>
                <span className="text-tertiary inline-block w-9 tabular-nums">
                  {age < 60_000 ? 'now' : formatElapsed(age).split(' ')[0]}
                </span>
                <span className="font-mono text-xs">{d.project_slug}</span>{' '}
                {[d.version, `to ${nameOf(d.environment_slug)}`]
                  .filter(Boolean)
                  .join(' ')}
                {d.performed_by && `, ${d.performed_by}`}
              </li>
            )
          })}
        </ul>
      )}
    </Panel>
  )
}
