import { type ReactNode } from 'react'

import { Link, useParams, useSearchParams } from 'react-router-dom'

import { Plus } from 'lucide-react'

import { agentsPath } from '@/components/agents/agentsNav'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { Sk } from '@/components/ui/skeleton'
import { PageTabs, ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { cn } from '@/lib/utils'

import { RunDetail } from './RunDetail'
import { RunsTab } from './RunsTab'
import { StaleSideEffects } from './StaleSideEffects'
import { WorkflowEditor } from './WorkflowEditor'
import { WorkflowList } from './WorkflowList'
import { useStepTypes, useWorkflow, useWorkflowList } from './workflowQueries'

/** A tab of a page view, as a link. */
export function ViewTab({
  active,
  children,
  to,
}: {
  active: boolean
  children: ReactNode
  to: string
}) {
  return (
    <Link
      aria-current={active ? 'page' : undefined}
      className={cn(
        '-mb-px border-b-2 px-0.5 pb-2.5 text-sm',
        active
          ? 'border-amber-border font-medium text-primary'
          : 'border-transparent text-secondary hover:text-primary',
      )}
      to={to}
    >
      {children}
    </Link>
  )
}

/**
 * Automate > Workflows. The URL picks the view:
 * `/agents/workflows?view=runs` (runs of every workflow),
 * `/agents/workflows?view=definitions`, or `/agents/workflows` (runs,
 * or definitions when the organization has no workflows yet), `/agents/workflows/new` (create),
 * `/agents/workflows/<slug>` (editor), and
 * `/agents/workflows/<slug>/runs/<run id>` (one run).
 */
export function WorkflowsManagement() {
  const { action, slug, tab } = useParams<{
    action?: string
    slug?: string
    tab?: string
  }>()
  const [search] = useSearchParams()
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug
  const canRead = useHasPermission('workflow:read', orgSlug)
  const canCreate = useHasPermission('workflow:create', orgSlug)
  const list = useWorkflowList(orgSlug)
  const stepTypes = useStepTypes(orgSlug)

  if (!orgSlug || !canRead) {
    const message = orgSlug
      ? 'You need the workflow:read permission to see workflows.'
      : 'Select an organization to manage workflows.'
    return slug ? (
      <div className="text-tertiary p-8 text-center">{message}</div>
    ) : (
      <ZonePage>
        <div className="text-tertiary text-center">{message}</div>
      </ZonePage>
    )
  }

  if (slug && action === 'runs' && tab) {
    return <RunDetail orgSlug={orgSlug} runId={tab} slug={slug} />
  }
  if (slug && (slug !== 'new' || canCreate)) {
    return (
      <EditorPage
        key={slug}
        orgSlug={orgSlug}
        slug={slug}
        stepTypes={stepTypes}
      />
    )
  }

  const view = search.get('view')
  // Runs is the default; an organization with no workflows gets the
  // definitions, where it can create one.
  const runsView =
    view === 'runs' ||
    (view !== 'definitions' && (list.isLoading || !!list.data?.length))
  return (
    <ZonePage
      actions={
        canCreate && (
          <Button asChild>
            <Link to={agentsPath('workflows', 'new')}>
              <Plus className="mr-2 size-4" />
              New workflow
            </Link>
          </Button>
        )
      }
    >
      <StaleSideEffects orgSlug={orgSlug} />
      <PageTabs
        active={runsView ? 'runs' : 'definitions'}
        tabs={[
          {
            id: 'runs',
            label: 'Runs',
            path: `${agentsPath('workflows')}?view=runs`,
          },
          {
            id: 'definitions',
            label: `Definitions${list.data ? ` ${list.data.length}` : ''}`,
            path: `${agentsPath('workflows')}?view=definitions`,
          },
        ]}
      />
      {runsView ? (
        <RunsTab orgSlug={orgSlug} workflows={list.data ?? []} />
      ) : (
        <WorkflowList
          error={list.error}
          loading={list.isLoading}
          stepTypes={stepTypes.data ?? []}
          workflows={list.data ?? []}
        />
      )}
    </ZonePage>
  )
}

function EditorPage({
  orgSlug,
  slug,
  stepTypes,
}: {
  orgSlug: string
  slug: string
  stepTypes: ReturnType<typeof useStepTypes>
}) {
  const workflow = useWorkflow(orgSlug, slug)
  const error = stepTypes.error ?? workflow.error
  if (error) {
    return (
      <div className="flex flex-col gap-4 p-8">
        <ErrorBanner error={error} title="Failed to load the workflow" />
        <Link className="text-action text-sm" to={agentsPath('workflows')}>
          Back to workflows
        </Link>
      </div>
    )
  }
  if (!stepTypes.data || (slug !== 'new' && !workflow.data)) {
    return (
      <div className="flex flex-col gap-4 p-8">
        <Sk h={32} r={6} w={240} />
        <Sk h={480} r={12} />
      </div>
    )
  }
  return (
    <WorkflowEditor
      orgSlug={orgSlug}
      stepTypes={stepTypes.data}
      workflow={slug === 'new' ? null : workflow.data!}
    />
  )
}
