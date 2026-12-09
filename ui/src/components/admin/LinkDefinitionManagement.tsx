import { useMemo, useState } from 'react'

import { Link2 } from 'lucide-react'

import {
  createLinkDefinition,
  deleteLinkDefinition,
  listLinkDefinitions,
  updateLinkDefinition,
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
import type {
  LinkDefinition,
  LinkDefinitionCreate,
  PatchOperation,
} from '@/types'

import { AdminSection } from './AdminSection'
import { ColumnPicker, useHiddenColumns } from './ColumnPicker'
import { LinkDefinitionForm } from './link-definitions/LinkDefinitionForm'

const projectCount = (ld: LinkDefinition) =>
  ld.relationships?.projects?.count ?? 0

const SORT = {
  name: (ld: LinkDefinition) => ld.name,
  projects: projectCount,
  slug: (ld: LinkDefinition) => ld.slug,
  updated: (ld: LinkDefinition) =>
    Date.parse(ld.updated_at ?? ld.created_at ?? ''),
  url_template: (ld: LinkDefinition) => ld.url_template ?? '',
}

type SortKey = keyof typeof SORT

const OPTIONAL_COLUMNS: [string, string][] = [
  ['slug', 'Slug'],
  ['url_template', 'URL template'],
  ['projects', 'Projects'],
  ['updated', 'Last updated'],
]

export function LinkDefinitionManagement() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug
  const {
    editPath,
    goToCreate,
    goToList,
    slug: selectedSlug,
    viewMode,
  } = useAdminNav()
  const [searchQuery, setSearchQuery] = useState('')
  const [hidden, setHidden] = useHiddenColumns('link-definitions')

  const {
    createMutation,
    deleteMutation,
    error,
    isLoading,
    items: linkDefinitions,
    updateMutation,
  } = useAdminCrud<
    LinkDefinition,
    { data: LinkDefinitionCreate; orgSlug: string },
    { operations: PatchOperation[]; orgSlug: string; slug: string },
    { orgSlug: string; slug: string }
  >({
    createFn: ({ data, orgSlug }) => createLinkDefinition(orgSlug, data),
    deleteErrorLabel: 'link definition',
    deleteFn: ({ orgSlug, slug }) => deleteLinkDefinition(orgSlug, slug),
    listFn: orgSlug ? (signal) => listLinkDefinitions(orgSlug, signal) : null,
    onMutationSuccess: goToList,
    queryKey: ['linkDefinitions', orgSlug],
    updateFn: ({ operations, orgSlug, slug }) =>
      updateLinkDefinition(orgSlug, slug, operations),
  })

  const filteredLinkDefinitions = linkDefinitions.filter((ld) => {
    if (searchQuery) {
      const query = searchQuery.toLowerCase()
      return (
        ld.name.toLowerCase().includes(query) ||
        ld.slug.toLowerCase().includes(query) ||
        (ld.description?.toLowerCase().includes(query) ?? false)
      )
    }
    return true
  })

  const sort = useSort(filteredLinkDefinitions, SORT)
  const header = (key: SortKey, label: string) => ({
    ariaSort: sort.ariaSort(key),
    header: (
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>
    ),
    key,
  })

  const selectedLinkDefinition = useMemo(
    () => linkDefinitions.find((ld) => ld.slug === selectedSlug) || null,
    [linkDefinitions, selectedSlug],
  )

  const handleDelete = (ld: LinkDefinition) => {
    deleteMutation.mutate({ orgSlug: ld.organization.slug, slug: ld.slug })
  }

  const canDeleteLinkDefinition = (ld: LinkDefinition): CanDeleteResult => {
    const projects = projectCount(ld)
    if (projects === 0) return { allowed: true }
    return {
      allowed: false,
      blockedBy: [{ count: projects, href: '/projects', label: 'project' }],
    }
  }

  const handleSave = (formOrgSlug: string, data: LinkDefinitionCreate) => {
    if (viewMode === 'create') {
      createMutation.mutate({ data, orgSlug: formOrgSlug })
    } else if (selectedSlug && selectedLinkDefinition) {
      const operations = buildDiffPatch(
        selectedLinkDefinition as unknown as Record<string, unknown>,
        data as unknown as Record<string, unknown>,
        { fields: Object.keys(data) },
      )
      if (operations.length === 0) {
        goToList()
        return
      }
      updateMutation.mutate({
        operations,
        orgSlug: selectedLinkDefinition.organization.slug || formOrgSlug,
        slug: selectedSlug,
      })
    }
  }

  const handleCancel = () => {
    goToList()
  }

  if (!orgSlug && !isLoading && !error) {
    return (
      <div className="text-tertiary py-12 text-center">
        Select an organization to manage link definitions.
      </div>
    )
  }

  if (viewMode === 'create' || viewMode === 'edit') {
    return (
      <LinkDefinitionForm
        error={createMutation.error || updateMutation.error}
        isLoading={createMutation.isPending || updateMutation.isPending}
        linkDefinition={selectedLinkDefinition}
        onCancel={handleCancel}
        onSave={handleSave}
      />
    )
  }

  if (viewMode === 'detail' && selectedLinkDefinition) {
    return (
      <LinkDefinitionForm
        error={updateMutation.error}
        isLoading={updateMutation.isPending}
        linkDefinition={selectedLinkDefinition}
        onCancel={handleCancel}
        onSave={handleSave}
      />
    )
  }

  return (
    <AdminSection
      error={error}
      errorTitle="Failed to load link definitions"
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      onSearchChange={setSearchQuery}
      search={searchQuery}
      searchPlaceholder="Search link definitions..."
    >
      <SettingsCreateButton label="New link definition" onClick={goToCreate} />
      <AdminTable
        canDelete={canDeleteLinkDefinition}
        columns={(
          [
            {
              ...header('name', 'Name'),
              render: (ld) => (
                <div className="flex items-center gap-3">
                  <div className="bg-info flex size-8 shrink-0 items-center justify-center rounded-lg">
                    {ld.icon ? (
                      <EntityIcon
                        className="size-5 object-cover"
                        icon={ld.icon}
                      />
                    ) : (
                      <Link2 className="text-info size-4" />
                    )}
                  </div>
                  <div>
                    <div className="text-primary font-medium">{ld.name}</div>
                    {ld.description && (
                      <div className="text-tertiary text-sm">
                        {ld.description}
                      </div>
                    )}
                  </div>
                </div>
              ),
            },
            {
              ...header('slug', 'Slug'),
              render: (ld) => (
                <span className="text-tertiary font-mono text-xs">
                  {ld.slug}
                </span>
              ),
            },
            {
              ...header('url_template', 'URL template'),
              render: (ld) =>
                ld.url_template ? (
                  <span className="text-secondary font-mono text-xs break-all">
                    {ld.url_template}
                  </span>
                ) : (
                  <span className="text-tertiary">—</span>
                ),
            },
            {
              ...header('projects', 'Projects'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (ld) => <Count value={projectCount(ld)} />,
            },
            {
              ...header('updated', 'Last updated'),
              render: (ld) =>
                formatRelativeDate(ld.updated_at ?? ld.created_at),
            },
          ] satisfies AdminTableColumn<LinkDefinition>[]
        ).filter((c) => !hidden.includes(c.key))}
        emptyMessage={
          searchQuery
            ? 'No link definitions found matching your search.'
            : selectedOrganization
              ? `No link definitions in ${selectedOrganization.name} yet.`
              : 'No link definitions created yet.'
        }
        getDeleteLabel={(ld) => ld.name}
        getRowHref={(ld) => editPath(ld.slug)}
        getRowKey={(ld) => ld.slug}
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
