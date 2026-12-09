import { useMemo, useState } from 'react'

import { Layers } from 'lucide-react'

import {
  createProjectType,
  deleteProjectType,
  listProjectTypes,
  updateProjectType,
} from '@/api/endpoints'
import { SettingsCreateButton } from '@/components/settings/SettingsCreateButton'
import {
  AdminTable,
  type AdminTableColumn,
  type CanDeleteResult,
} from '@/components/ui/admin-table'
import { EntityIcon } from '@/components/ui/entity-icon'
import { SortButton, useSort } from '@/components/ui/sortable'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useAdminCrud } from '@/hooks/useAdminCrud'
import { useAdminNav } from '@/hooks/useAdminNav'
import { formatRelativeDate } from '@/lib/formatDate'
import { buildDiffPatch } from '@/lib/json-patch'
import { queryKeys } from '@/lib/queryKeys'
import type { PatchOperation, ProjectType, ProjectTypeCreate } from '@/types'

import { AdminSection } from './AdminSection'
import { ColumnPicker, useHiddenColumns } from './ColumnPicker'
import { ProjectTypeForm } from './project-types/ProjectTypeForm'

const projectCount = (pt: ProjectType) => pt.relationships?.projects?.count ?? 0

const SORT = {
  name: (pt: ProjectType) => pt.name,
  projects: projectCount,
  slug: (pt: ProjectType) => pt.slug,
  updated: (pt: ProjectType) =>
    Date.parse(pt.updated_at ?? pt.created_at ?? ''),
}

type SortKey = keyof typeof SORT

const OPTIONAL_COLUMNS: [string, string][] = [
  ['slug', 'Slug'],
  ['projects', 'Projects'],
  ['updated', 'Last updated'],
]

export function ProjectTypeManagement() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug
  const {
    editPath,
    goToCreate,
    goToList,
    slug: selectedPtSlug,
    viewMode,
  } = useAdminNav()
  const [searchQuery, setSearchQuery] = useState('')
  const [hidden, setHidden] = useHiddenColumns('project-types')

  const {
    createMutation,
    deleteMutation,
    error,
    isLoading,
    items: projectTypes,
    updateMutation,
  } = useAdminCrud<
    ProjectType,
    { orgSlug: string; pt: ProjectTypeCreate },
    { operations: PatchOperation[]; orgSlug: string; slug: string },
    { orgSlug: string; slug: string }
  >({
    createFn: ({ orgSlug, pt }) => createProjectType(orgSlug, pt),
    deleteErrorLabel: 'project type',
    deleteFn: ({ orgSlug, slug }) => deleteProjectType(orgSlug, slug),
    listFn: orgSlug ? (signal) => listProjectTypes(orgSlug, signal) : null,
    onMutationSuccess: goToList,
    queryKey: queryKeys.projectTypes(orgSlug ?? ''),
    updateFn: ({ operations, orgSlug, slug }) =>
      updateProjectType(orgSlug, slug, operations),
  })

  const filteredProjectTypes = projectTypes.filter((pt) => {
    if (searchQuery) {
      const query = searchQuery.toLowerCase()
      return (
        pt.name.toLowerCase().includes(query) ||
        pt.slug.toLowerCase().includes(query) ||
        (pt.description?.toLowerCase().includes(query) ?? false)
      )
    }
    return true
  })

  const sort = useSort(filteredProjectTypes, SORT)
  const header = (key: SortKey, label: string) => ({
    ariaSort: sort.ariaSort(key),
    header: (
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>
    ),
    key,
  })

  const selectedProjectType = useMemo(
    () => projectTypes.find((pt) => pt.slug === selectedPtSlug) || null,
    [projectTypes, selectedPtSlug],
  )

  const handleDelete = (pt: ProjectType) => {
    deleteMutation.mutate({ orgSlug: pt.organization.slug, slug: pt.slug })
  }

  const canDeleteProjectType = (pt: ProjectType): CanDeleteResult => {
    const projects = projectCount(pt)
    if (projects === 0) return { allowed: true }
    return {
      allowed: false,
      blockedBy: [{ count: projects, href: '/projects', label: 'project' }],
    }
  }

  const handleSave = (formOrgSlug: string, ptData: ProjectTypeCreate) => {
    if (viewMode === 'create') {
      createMutation.mutate({ orgSlug: formOrgSlug, pt: ptData })
    } else if (selectedPtSlug && selectedProjectType) {
      const operations = buildDiffPatch(
        selectedProjectType as unknown as Record<string, unknown>,
        ptData as unknown as Record<string, unknown>,
        { fields: Object.keys(ptData) },
      )
      if (operations.length === 0) {
        goToList()
        return
      }
      updateMutation.mutate({
        operations,
        orgSlug: selectedProjectType.organization.slug || formOrgSlug,
        slug: selectedPtSlug,
      })
    }
  }

  const handleCancel = () => {
    goToList()
  }

  if (!orgSlug && !isLoading && !error) {
    return (
      <div className="text-tertiary py-12 text-center">
        Select an organization to manage project types.
      </div>
    )
  }

  if (viewMode === 'create' || viewMode === 'edit') {
    return (
      <ProjectTypeForm
        error={createMutation.error || updateMutation.error}
        isLoading={createMutation.isPending || updateMutation.isPending}
        onCancel={handleCancel}
        onSave={handleSave}
        projectType={selectedProjectType}
      />
    )
  }

  return (
    <AdminSection
      error={error}
      errorTitle="Failed to load project types"
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      onSearchChange={setSearchQuery}
      search={searchQuery}
      searchPlaceholder="Search project types..."
    >
      <SettingsCreateButton label="New project type" onClick={goToCreate} />
      <AdminTable
        canDelete={canDeleteProjectType}
        columns={(
          [
            {
              ...header('name', 'Project type'),
              render: (pt) => (
                <div className="flex items-center gap-3">
                  <div className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-purple-50 dark:bg-purple-900/30">
                    {pt.icon ? (
                      <EntityIcon
                        className="size-5 rounded object-cover"
                        icon={pt.icon}
                      />
                    ) : (
                      <Layers className="size-4 text-purple-600 dark:text-purple-400" />
                    )}
                  </div>
                  <div>
                    <div className="text-primary font-medium">{pt.name}</div>
                    {pt.description && (
                      <div className="text-tertiary text-sm">
                        {pt.description}
                      </div>
                    )}
                  </div>
                </div>
              ),
            },
            {
              ...header('slug', 'Slug'),
              render: (pt) => (
                <span className="text-tertiary font-mono text-xs">
                  {pt.slug}
                </span>
              ),
            },
            {
              ...header('projects', 'Projects'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (pt) => <Count value={projectCount(pt)} />,
            },
            {
              ...header('updated', 'Last updated'),
              render: (pt) =>
                formatRelativeDate(pt.updated_at ?? pt.created_at),
            },
          ] satisfies AdminTableColumn<ProjectType>[]
        ).filter((c) => !hidden.includes(c.key))}
        emptyMessage={
          searchQuery
            ? 'No project types found matching your search.'
            : selectedOrganization
              ? `No project types in ${selectedOrganization.name} yet.`
              : 'No project types created yet.'
        }
        getDeleteLabel={(pt) => pt.name}
        getRowHref={(pt) => editPath(pt.slug)}
        getRowKey={(pt) => pt.slug}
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
