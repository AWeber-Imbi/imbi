import { useMemo, useState } from 'react'

import { Globe } from 'lucide-react'

import {
  createEnvironment,
  deleteEnvironment,
  listEnvironments,
  updateEnvironment,
} from '@/api/endpoints'
import { SettingsCreateButton } from '@/components/settings/SettingsCreateButton'
import {
  AdminTable,
  type AdminTableColumn,
  type CanDeleteResult,
} from '@/components/ui/admin-table'
import { EntityIcon } from '@/components/ui/entity-icon'
import { LabelChip } from '@/components/ui/label-chip'
import { SortButton, useSort } from '@/components/ui/sortable'
import { IconTooltip } from '@/components/ui/tooltip'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useAdminCrud } from '@/hooks/useAdminCrud'
import { useAdminNav } from '@/hooks/useAdminNav'
import { formatRelativeDate } from '@/lib/formatDate'
import { buildDiffPatch } from '@/lib/json-patch'
import type { Environment, EnvironmentCreate, PatchOperation } from '@/types'

import { AdminSection } from './AdminSection'
import { ColumnPicker, useHiddenColumns } from './ColumnPicker'
import { EnvironmentDetail } from './environments/EnvironmentDetail'
import { EnvironmentForm } from './environments/EnvironmentForm'

const projectCount = (e: Environment) => e.relationships?.projects?.count ?? 0

const SORT = {
  name: (e: Environment) => e.name,
  order: (e: Environment) => e.sort_order ?? 0,
  projects: projectCount,
  slug: (e: Environment) => e.slug,
  updated: (e: Environment) => Date.parse(e.updated_at ?? e.created_at ?? ''),
}

type SortKey = keyof typeof SORT

const OPTIONAL_COLUMNS: [string, string][] = [
  ['slug', 'Slug'],
  ['order', 'Order'],
  ['projects', 'Projects'],
  ['updated', 'Last updated'],
]

export function EnvironmentManagement() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug
  const {
    detailPath,
    goToCreate,
    goToEdit,
    goToList,
    slug: selectedEnvSlug,
    viewMode,
  } = useAdminNav()
  const [searchQuery, setSearchQuery] = useState('')
  const [hidden, setHidden] = useHiddenColumns('environments')

  const {
    createMutation,
    deleteMutation,
    error,
    isLoading,
    items: environments,
    updateMutation,
  } = useAdminCrud<
    Environment,
    { env: EnvironmentCreate; orgSlug: string },
    { operations: PatchOperation[]; orgSlug: string; slug: string },
    { orgSlug: string; slug: string }
  >({
    createFn: ({ env, orgSlug }) => createEnvironment(orgSlug, env),
    deleteErrorLabel: 'environment',
    deleteFn: ({ orgSlug, slug }) => deleteEnvironment(orgSlug, slug),
    listFn: orgSlug ? (signal) => listEnvironments(orgSlug, signal) : null,
    onMutationSuccess: goToList,
    queryKey: ['environments', orgSlug],
    updateFn: ({ operations, orgSlug, slug }) =>
      updateEnvironment(orgSlug, slug, operations),
  })

  const filteredEnvironments = environments.filter((env) => {
    if (searchQuery) {
      const query = searchQuery.toLowerCase()
      return (
        env.name.toLowerCase().includes(query) ||
        env.slug.toLowerCase().includes(query) ||
        (env.description?.toLowerCase().includes(query) ?? false)
      )
    }
    return true
  })

  const sort = useSort(filteredEnvironments, SORT)
  const header = (key: SortKey, label: string) => ({
    ariaSort: sort.ariaSort(key),
    header: (
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>
    ),
    key,
  })

  const selectedEnvironment = useMemo(
    () => environments.find((e) => e.slug === selectedEnvSlug) || null,
    [environments, selectedEnvSlug],
  )

  const handleDelete = (env: Environment) => {
    deleteMutation.mutate({ orgSlug: env.organization.slug, slug: env.slug })
  }

  const canDeleteEnvironment = (env: Environment): CanDeleteResult => {
    const projects = projectCount(env)
    if (projects === 0) return { allowed: true }
    return {
      allowed: false,
      blockedBy: [{ count: projects, href: '/projects', label: 'project' }],
    }
  }

  const handleSave = (envData: EnvironmentCreate) => {
    if (viewMode === 'create' && orgSlug) {
      createMutation.mutate({ env: envData, orgSlug })
    } else if (selectedEnvSlug && selectedEnvironment) {
      const operations = buildDiffPatch(
        selectedEnvironment as unknown as Record<string, unknown>,
        envData as unknown as Record<string, unknown>,
        { fields: Object.keys(envData) },
      )
      if (operations.length === 0) {
        goToList()
        return
      }
      updateMutation.mutate({
        operations,
        orgSlug: selectedEnvironment.organization.slug,
        slug: selectedEnvSlug,
      })
    }
  }

  const handleCancel = () => {
    goToList()
  }

  if (!orgSlug && !isLoading && !error) {
    return (
      <div className="text-tertiary py-12 text-center">
        Select an organization to manage environments.
      </div>
    )
  }

  // The form seeds its field state from `environment` once on mount, so
  // don't mount it for an edit until the selection has resolved, and
  // remount (via key) if the selection changes.
  if (viewMode === 'edit' && !selectedEnvironment) {
    return (
      <div className="text-tertiary py-12 text-center">
        {isLoading ? 'Loading environment...' : 'Environment not found.'}
      </div>
    )
  }

  if (viewMode === 'create' || viewMode === 'edit') {
    return (
      <EnvironmentForm
        environment={selectedEnvironment}
        error={createMutation.error || updateMutation.error}
        isLoading={createMutation.isPending || updateMutation.isPending}
        key={
          selectedEnvSlug
            ? `${orgSlug ?? ''}/${selectedEnvSlug}`
            : `create:${orgSlug ?? ''}`
        }
        onCancel={handleCancel}
        onSave={handleSave}
      />
    )
  }

  if (viewMode === 'detail' && selectedEnvironment) {
    return (
      <EnvironmentDetail
        environment={selectedEnvironment}
        onBack={handleCancel}
        onEdit={() => goToEdit(selectedEnvironment.slug)}
      />
    )
  }

  return (
    <AdminSection
      error={error}
      errorTitle="Failed to load environments"
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      onSearchChange={setSearchQuery}
      search={searchQuery}
      searchPlaceholder="Search environments..."
    >
      <SettingsCreateButton label="New environment" onClick={goToCreate} />
      <AdminTable
        canDelete={canDeleteEnvironment}
        columns={(
          [
            {
              ...header('name', 'Environment'),
              render: (env) => (
                <div className="flex items-center gap-3">
                  <div className="bg-success flex size-8 shrink-0 items-center justify-center rounded-lg">
                    {env.icon ? (
                      <EntityIcon
                        className="size-5 rounded object-cover"
                        icon={env.icon}
                      />
                    ) : (
                      <Globe className="text-success size-4" />
                    )}
                  </div>
                  <div>
                    <div className="text-primary font-medium">{env.name}</div>
                    {env.description && (
                      <div className="text-tertiary text-sm">
                        {env.description}
                      </div>
                    )}
                  </div>
                </div>
              ),
            },
            {
              ...header('slug', 'Slug'),
              render: (env) =>
                env.label_color ? (
                  <LabelChip className="font-mono" hex={env.label_color}>
                    {env.slug}
                  </LabelChip>
                ) : (
                  <span className="text-tertiary font-mono text-xs">
                    {env.slug}
                  </span>
                ),
            },
            {
              ...header('order', 'Order'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (env) => (
                <span className="text-secondary">
                  {env.sort_order ?? 0}
                  {env.terminal ? (
                    <IconTooltip label="Terminal environment: ends the promotion pipeline">
                      <span
                        aria-label="Terminal environment"
                        className="text-tertiary ml-1"
                      >
                        ⊣
                      </span>
                    </IconTooltip>
                  ) : null}
                </span>
              ),
            },
            {
              ...header('projects', 'Projects'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (env) => <Count value={projectCount(env)} />,
            },
            {
              ...header('updated', 'Last updated'),
              render: (env) =>
                formatRelativeDate(env.updated_at ?? env.created_at),
            },
          ] satisfies AdminTableColumn<Environment>[]
        ).filter((c) => !hidden.includes(c.key))}
        emptyMessage={
          searchQuery
            ? 'No environments found matching your search.'
            : selectedOrganization
              ? `No environments in ${selectedOrganization.name} yet.`
              : 'No environments created yet.'
        }
        getDeleteLabel={(env) => env.name}
        getRowHref={(env) => detailPath(env.slug)}
        getRowKey={(env) => env.slug}
        isDeleting={deleteMutation.isPending}
        loading={isLoading}
        onDelete={handleDelete}
        rows={sort.sorted}
      />
    </AdminSection>
  )
}

/** A count, muted at zero. */
function Count({ value }: { value: number }) {
  return (
    <span className={value === 0 ? 'text-tertiary' : 'text-secondary'}>
      {value}
    </span>
  )
}
