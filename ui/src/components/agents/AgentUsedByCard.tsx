import type { ReactNode } from 'react'

import { Link } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'
import { Bot, Workflow } from 'lucide-react'

import { listAgentDelegators, listWorkflowsUsingAgent } from '@/api/endpoints'
import { WorkflowStatusBadge } from '@/components/workflows/WorkflowStatusBadge'
import { useHasPermission } from '@/hooks/useHasPermission'
import { queryKeys } from '@/lib/queryKeys'
import type { Agent } from '@/types'

import { agentsPath } from './agentsNav'

/**
 * The workflows whose active version runs this agent, and the agents
 * that list it as a subagent.
 */
export function AgentUsedByCard({ agent }: { agent: Agent }) {
  const orgSlug = agent.organization.slug
  // Workflows need their own permission; without it the card shows the
  // agents only and says the workflows are hidden.
  const canReadWorkflows = useHasPermission('workflow:read', orgSlug)
  const workflows = useQuery({
    enabled: canReadWorkflows,
    queryFn: ({ signal }) => listWorkflowsUsingAgent(orgSlug, agent.id, signal),
    queryKey: queryKeys.workflowsUsingAgent(orgSlug, agent.id),
  })
  const delegators = useQuery({
    queryFn: ({ signal }) => listAgentDelegators(orgSlug, agent.id, signal),
    queryKey: queryKeys.agentDelegators(orgSlug, agent.id),
  })
  // An agent can be its own subagent; that is not a use by another.
  const parents = (delegators.data ?? []).filter((a) => a.id !== agent.id)
  const flows = canReadWorkflows ? (workflows.data ?? []) : []
  const message =
    (canReadWorkflows && workflows.isLoading) || delegators.isLoading
      ? 'Loading…'
      : (canReadWorkflows && workflows.isError) || delegators.isError
        ? 'Could not load what uses this agent.'
        : flows.length + parents.length === 0
          ? canReadWorkflows
            ? 'Not used by any workflow or agent.'
            : 'Not used by any agent.'
          : null
  return (
    <div className="border-border bg-card rounded-lg border">
      <div className="border-border flex items-center justify-between border-b px-6 py-4">
        <h3 className="text-card-title">Used by</h3>
        {!message && (
          <span className="text-tertiary font-mono text-sm tabular-nums">
            {flows.length + parents.length}
          </span>
        )}
      </div>
      {message ? (
        <p className="text-tertiary px-6 py-5 text-sm">{message}</p>
      ) : (
        <div className="flex flex-col">
          {flows.length > 0 && (
            <UsedBySection label="Workflows">
              {flows.map((w) => (
                <UsedByRow
                  icon={<Workflow className="text-secondary size-4 shrink-0" />}
                  key={w.id}
                  name={w.name}
                  to={agentsPath('workflows', w.slug)}
                >
                  <span className="text-tertiary min-w-0 flex-1 truncate text-right text-xs">
                    {w.owner_team_name ?? '—'}
                  </span>
                  <WorkflowStatusBadge status={w.status} />
                </UsedByRow>
              ))}
            </UsedBySection>
          )}
          {parents.length > 0 && (
            <UsedBySection label="Agents">
              {parents.map((a) => (
                <UsedByRow
                  icon={<Bot className="text-secondary size-4 shrink-0" />}
                  key={a.id}
                  name={a.name}
                  to={agentsPath('manage', a.slug)}
                >
                  <span className="text-tertiary min-w-0 flex-1 truncate text-right text-xs">
                    {a.team?.name ?? '—'}
                  </span>
                </UsedByRow>
              ))}
            </UsedBySection>
          )}
        </div>
      )}
      {!canReadWorkflows && !delegators.isLoading && (
        <p className="text-tertiary border-border border-t px-6 py-3 text-xs">
          Workflows that use this agent are hidden: you can't read workflows.
        </p>
      )}
    </div>
  )
}

function UsedByRow({
  children,
  icon,
  name,
  to,
}: {
  children: ReactNode
  icon: ReactNode
  name: string
  to: string
}) {
  return (
    <li className="border-border flex items-center gap-3 border-b px-6 py-3 last:border-b-0">
      {icon}
      <Link className="text-action text-sm font-medium hover:underline" to={to}>
        {name}
      </Link>
      {children}
    </li>
  )
}

function UsedBySection({
  children,
  label,
}: {
  children: ReactNode
  label: string
}) {
  return (
    <section
      aria-label={label}
      className="border-border border-b last:border-b-0"
    >
      <h4 className="text-overline text-tertiary px-6 pt-4 pb-1 uppercase">
        {label}
      </h4>
      <ul>{children}</ul>
    </section>
  )
}
