import { type ReactNode, useState } from 'react'

import { useQuery } from '@tanstack/react-query'
import { Power } from 'lucide-react'

import {
  createServiceAccount,
  deleteServiceAccount,
  getServiceAccount,
  listServiceAccounts,
  updateServiceAccount,
} from '@/api/endpoints'
import { SettingsCreateButton } from '@/components/settings/SettingsCreateButton'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { SortButton, useSort } from '@/components/ui/sortable'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useAdminCrud } from '@/hooks/useAdminCrud'
import { useAdminNav } from '@/hooks/useAdminNav'
import { formatDateTime } from '@/lib/formatDate'
import { buildDiffPatch } from '@/lib/json-patch'
import type {
  PatchOperation,
  ServiceAccount,
  ServiceAccountCreate,
} from '@/types'

import { Badge } from '../ui/badge'
import { UserIdentity } from '../ui/user-identity'
import { AdminSection } from './AdminSection'
import { ColumnPicker, useHiddenColumns } from './ColumnPicker'
import { ServiceAccountForm } from './service-accounts/ServiceAccountForm'

const SORT = {
  last_auth: (a: ServiceAccount) =>
    a.last_authenticated ? Date.parse(a.last_authenticated) : 0,
  name: (a: ServiceAccount) => a.display_name,
  slug: (a: ServiceAccount) => a.slug,
  status: (a: ServiceAccount) => (a.is_active ? 'Active' : 'Inactive'),
}

type SortKey = keyof typeof SORT

const FACET_KEYS = ['status'] as const

const OPTIONAL_COLUMNS: [string, string][] = [
  ['slug', 'Slug'],
  ['status', 'Status'],
  ['last_auth', 'Last authenticated'],
]

export function ServiceAccountManagement() {
  const {
    editPath,
    goToCreate,
    goToList,
    slug: selectedAccountSlug,
    viewMode,
  } = useAdminNav()
  const [searchQuery, setSearchQuery] = useState('')
  const [hidden, setHidden] = useHiddenColumns('service-accounts')
  // The Admin page renders an organization section only with a
  // selected organization.
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''

  const {
    createMutation,
    deleteMutation,
    error,
    isLoading,
    items: serviceAccounts,
    updateMutation,
  } = useAdminCrud<
    ServiceAccount,
    ServiceAccountCreate,
    { operations: PatchOperation[]; slug: string },
    string
  >({
    createFn: (data) => createServiceAccount(orgSlug, data),
    deleteErrorLabel: 'service account',
    deleteFn: (slug) => deleteServiceAccount(orgSlug, slug),
    listFn: orgSlug ? (signal) => listServiceAccounts(orgSlug, signal) : null,
    onMutationSuccess: goToList,
    queryKey: ['serviceAccounts', orgSlug],
    updateFn: ({ operations, slug }) =>
      updateServiceAccount(orgSlug, slug, operations),
  })

  const query = searchQuery.toLowerCase()
  const searched = serviceAccounts.filter(
    (account) =>
      account.display_name.toLowerCase().includes(query) ||
      account.slug.toLowerCase().includes(query),
  )
  const { facet, matches } = useTableFacets(
    FACET_KEYS,
    (account) => [SORT.status(account)],
    searched,
  )
  const filteredAccounts = searched.filter(matches)
  const sort = useSort(filteredAccounts, SORT)
  const header = (key: SortKey, label: string, filter?: ReactNode) => {
    const button = (
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>
    )
    return {
      ariaSort: sort.ariaSort(key),
      header: filter ? headerWithFilter(button, filter) : button,
      key,
    }
  }

  // Fetch full SA detail (with orgs) when viewing/editing a specific account
  const { data: selectedAccount = null, error: selectedAccountError } =
    useQuery({
      enabled: !!orgSlug && !!selectedAccountSlug && viewMode === 'edit',
      queryFn: ({ signal }) =>
        getServiceAccount(orgSlug, selectedAccountSlug!, signal),
      queryKey: ['serviceAccount', orgSlug, selectedAccountSlug],
    })

  const handleDelete = (account: ServiceAccount) => {
    deleteMutation.mutate(account.slug)
  }

  const handleSave = (data: ServiceAccountCreate) => {
    if (viewMode === 'create') {
      createMutation.mutate(data)
    } else if (selectedAccount) {
      // The role has its own route; it is only set here on creation.
      const { role_slug: _, ...updateData } = data
      const operations = buildDiffPatch(
        selectedAccount as unknown as Record<string, unknown>,
        updateData as unknown as Record<string, unknown>,
        { fields: Object.keys(updateData) },
      )
      if (operations.length === 0) {
        goToList()
        return
      }
      updateMutation.mutate({ operations, slug: selectedAccount.slug })
    }
  }

  const handleCancel = () => {
    goToList()
  }

  // A 404 (another org's account, or a stale deep link) would otherwise
  // leave the form on its loading skeleton. A failed refetch keeps the
  // loaded account, so the form stays mounted and keeps unsaved edits.
  if (viewMode === 'edit' && selectedAccountError && !selectedAccount) {
    return (
      <div className="space-y-4">
        <ErrorBanner
          error={selectedAccountError}
          title="Failed to load service account"
        />
        <Button onClick={goToList} variant="outline">
          Back to service accounts
        </Button>
      </div>
    )
  }

  if (viewMode === 'create' || viewMode === 'edit') {
    return (
      <ServiceAccountForm
        account={selectedAccount}
        editingSlug={viewMode === 'edit' ? selectedAccountSlug : null}
        error={createMutation.error || updateMutation.error}
        isLoading={createMutation.isPending || updateMutation.isPending}
        key={selectedAccount?.slug ?? 'new'}
        onCancel={handleCancel}
        onDelete={
          selectedAccount ? () => handleDelete(selectedAccount) : undefined
        }
        onSave={handleSave}
        orgSlug={orgSlug}
      />
    )
  }

  return (
    <AdminSection
      error={error}
      errorTitle="Failed to load service accounts"
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      onSearchChange={setSearchQuery}
      search={searchQuery}
      searchPlaceholder="Search service accounts..."
    >
      <SettingsCreateButton label="New service account" onClick={goToCreate} />
      {/* Service Accounts Table */}
      <AdminTable
        columns={(
          [
            {
              ...header('name', 'Service account'),
              // A max width, so a long description truncates instead of
              // pushing the table past the page.
              render: (account) => (
                <div className="flex max-w-sm">
                  <UserIdentity
                    displayName={account.display_name}
                    image={account.avatar_url}
                    kind="bot"
                    secondary={account.description}
                    size="medium"
                  />
                </div>
              ),
            },
            {
              ...header('slug', 'Slug'),
              // A min width (twice the old column at a 1691px window) so
              // the slug fits on one line; the column still takes extra space.
              render: (account) => (
                <span className="text-tertiary block min-w-85 font-mono text-xs">
                  {account.slug}
                </span>
              ),
            },
            {
              ...header(
                'status',
                'Status',
                facet('status', 'Status', (v) => v),
              ),
              render: (account) => (
                <Badge
                  className="gap-1.5"
                  variant={account.is_active ? 'success' : 'neutral'}
                >
                  <Power className="size-3" />
                  {account.is_active ? 'Active' : 'Inactive'}
                </Badge>
              ),
            },
            {
              ...header('last_auth', 'Last authenticated'),
              // A min width (twice the old column at a 1691px window).
              render: (account) => (
                <span className="text-secondary block min-w-74 text-xs">
                  {formatDateTime(account.last_authenticated, {
                    fallback: 'Never',
                  })}
                </span>
              ),
            },
          ] satisfies AdminTableColumn<ServiceAccount>[]
        ).filter((c) => !hidden.includes(c.key))}
        emptyMessage={
          searchQuery || filteredAccounts.length < serviceAccounts.length
            ? 'No service accounts match your filters'
            : 'No service accounts created yet'
        }
        getDeleteLabel={(account) => account.display_name}
        getRowHref={(account) => editPath(account.slug)}
        getRowKey={(account) => account.slug}
        isDeleting={deleteMutation.isPending}
        loading={isLoading}
        onDelete={handleDelete}
        rows={sort.sorted}
      />

      {/* Summary */}
      {filteredAccounts.length > 0 && (
        <div className="text-secondary text-sm">
          Showing {filteredAccounts.length} of {serviceAccounts.length} service
          account(s)
        </div>
      )}
    </AdminSection>
  )
}
