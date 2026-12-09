import { useMemo, useState } from 'react'

import { Building2 } from 'lucide-react'

import {
  createOrganization,
  deleteOrganization,
  listOrganizations,
  updateOrganization,
} from '@/api/endpoints'
import { SettingsCreateButton } from '@/components/settings/SettingsCreateButton'
import {
  AdminTable,
  type AdminTableColumn,
  type CanDeleteResult,
} from '@/components/ui/admin-table'
import { EntityIcon } from '@/components/ui/entity-icon'
import { SortButton, useSort } from '@/components/ui/sortable'
import { useAdminCrud } from '@/hooks/useAdminCrud'
import { useAdminNav } from '@/hooks/useAdminNav'
import { formatRelativeDate } from '@/lib/formatDate'
import { buildDiffPatch } from '@/lib/json-patch'
import { settingsPath } from '@/lib/nav'
import type { Organization, OrganizationCreate, PatchOperation } from '@/types'

import { AdminSection } from './AdminSection'
import { ColumnPicker, useHiddenColumns } from './ColumnPicker'
import { OrganizationDetail } from './organizations/OrganizationDetail'
import { OrganizationForm } from './organizations/OrganizationForm'

const SORT = {
  members: (o: Organization) => o.relationships?.members?.count ?? 0,
  name: (o: Organization) => o.name,
  projects: (o: Organization) => o.relationships?.projects?.count ?? 0,
  slug: (o: Organization) => o.slug,
  teams: (o: Organization) => o.relationships?.teams?.count ?? 0,
  updated: (o: Organization) => Date.parse(o.updated_at ?? o.created_at ?? ''),
}

type SortKey = keyof typeof SORT

const OPTIONAL_COLUMNS: [string, string][] = [
  ['slug', 'Slug'],
  ['teams', 'Teams'],
  ['members', 'Members'],
  ['projects', 'Projects'],
  ['updated', 'Last updated'],
]

export function OrganizationManagement() {
  const {
    detailPath,
    goToCreate,
    goToEdit,
    goToList,
    slug: selectedOrgSlug,
    viewMode,
  } = useAdminNav()
  const [searchQuery, setSearchQuery] = useState('')
  const [hidden, setHidden] = useHiddenColumns('settings-organizations')

  const {
    createMutation,
    deleteMutation,
    error,
    isLoading,
    items: organizations,
    updateMutation,
  } = useAdminCrud<
    Organization,
    OrganizationCreate,
    { operations: PatchOperation[]; slug: string },
    string
  >({
    createFn: createOrganization,
    deleteErrorLabel: 'organization',
    deleteFn: deleteOrganization,
    listFn: listOrganizations,
    onMutationSuccess: goToList,
    queryKey: ['organizations'],
    updateFn: ({ operations, slug }) => updateOrganization(slug, operations),
  })

  const canDeleteOrganization = (org: Organization): CanDeleteResult => {
    if (organizations.length <= 1) {
      return { allowed: false, reason: 'Cannot delete the only organization' }
    }
    const teamCount = org.relationships?.teams?.count ?? 0
    if (teamCount > 0) {
      return {
        allowed: false,
        blockedBy: [
          { count: teamCount, href: settingsPath('teams'), label: 'team' },
        ],
      }
    }
    return { allowed: true }
  }

  const filteredOrgs = organizations.filter((org) => {
    if (searchQuery) {
      const query = searchQuery.toLowerCase()
      return (
        org.name.toLowerCase().includes(query) ||
        org.slug.toLowerCase().includes(query) ||
        (org.description?.toLowerCase().includes(query) ?? false)
      )
    }
    return true
  })

  const sort = useSort(filteredOrgs, SORT)
  const header = (key: SortKey, label: string) => ({
    ariaSort: sort.ariaSort(key),
    header: (
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>
    ),
    key,
  })

  const selectedOrg = useMemo(
    () => organizations.find((o) => o.slug === selectedOrgSlug) || null,
    [organizations, selectedOrgSlug],
  )

  const handleDelete = (org: Organization) => {
    deleteMutation.mutate(org.slug)
  }

  const handleSave = (orgData: OrganizationCreate) => {
    if (viewMode === 'create') {
      createMutation.mutate(orgData)
    } else if (selectedOrgSlug && selectedOrg) {
      const operations = buildDiffPatch(
        selectedOrg as unknown as Record<string, unknown>,
        orgData as unknown as Record<string, unknown>,
        { fields: Object.keys(orgData) },
      )
      if (operations.length === 0) {
        goToList()
        return
      }
      updateMutation.mutate({ operations, slug: selectedOrgSlug })
    }
  }

  const handleCancel = () => {
    goToList()
  }

  // Guard for invalid organization slug in URL
  if (
    !isLoading &&
    !error &&
    (viewMode === 'edit' || viewMode === 'detail') &&
    !!selectedOrgSlug &&
    !selectedOrg
  ) {
    return (
      <div className="border-tertiary text-secondary rounded-lg border p-4">
        Organization not found. It may have been deleted.
      </div>
    )
  }

  if (viewMode === 'create' || viewMode === 'edit') {
    return (
      <OrganizationForm
        error={createMutation.error || updateMutation.error}
        isLoading={createMutation.isPending || updateMutation.isPending}
        onCancel={handleCancel}
        onSave={handleSave}
        organization={selectedOrg}
      />
    )
  }

  if (viewMode === 'detail' && selectedOrg) {
    return (
      <OrganizationDetail
        onBack={handleCancel}
        onEdit={() => goToEdit(selectedOrg.slug)}
        organization={selectedOrg}
      />
    )
  }

  return (
    <AdminSection
      error={error}
      errorTitle="Failed to load organizations"
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      onSearchChange={setSearchQuery}
      search={searchQuery}
      searchPlaceholder="Search organizations..."
    >
      <SettingsCreateButton label="New organization" onClick={goToCreate} />
      <AdminTable
        canDelete={canDeleteOrganization}
        columns={(
          [
            {
              ...header('name', 'Organization'),
              render: (org) => (
                <div className="flex items-center gap-3">
                  <div className="bg-info flex size-8 shrink-0 items-center justify-center rounded-lg">
                    {org.icon ? (
                      <EntityIcon
                        className="size-5 rounded object-cover"
                        icon={org.icon}
                      />
                    ) : (
                      <Building2 className="text-info size-4" />
                    )}
                  </div>
                  <div>
                    <div className="text-primary font-medium">{org.name}</div>
                    {org.description && (
                      <div className="text-tertiary text-sm">
                        {org.description}
                      </div>
                    )}
                  </div>
                </div>
              ),
            },
            {
              ...header('slug', 'Slug'),
              render: (org) => (
                <span className="text-tertiary font-mono text-xs">
                  {org.slug}
                </span>
              ),
            },
            {
              ...header('teams', 'Teams'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (org) => <Count value={SORT.teams(org)} />,
            },
            {
              ...header('members', 'Members'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (org) => <Count value={SORT.members(org)} />,
            },
            {
              ...header('projects', 'Projects'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (org) => <Count value={SORT.projects(org)} />,
            },
            {
              ...header('updated', 'Last updated'),
              render: (org) =>
                formatRelativeDate(org.updated_at ?? org.created_at),
            },
          ] satisfies AdminTableColumn<Organization>[]
        ).filter((c) => !hidden.includes(c.key))}
        emptyMessage={
          searchQuery
            ? 'No organizations match your search.'
            : 'No organizations created yet.'
        }
        getDeleteLabel={(org) => org.name}
        getRowHref={(org) => detailPath(org.slug)}
        getRowKey={(org) => org.slug}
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
