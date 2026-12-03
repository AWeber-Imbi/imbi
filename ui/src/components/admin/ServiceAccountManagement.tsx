import { useState } from 'react'

import { useQuery } from '@tanstack/react-query'
import { Power } from 'lucide-react'

import {
  createServiceAccount,
  deleteServiceAccount,
  getServiceAccount,
  listServiceAccounts,
  updateServiceAccount,
} from '@/api/endpoints'
import { AdminTable } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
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
import { ServiceAccountForm } from './service-accounts/ServiceAccountForm'

type StatusFilter = 'active' | 'all' | 'inactive'

export function ServiceAccountManagement() {
  const {
    editPath,
    goToCreate,
    goToList,
    slug: selectedAccountSlug,
    viewMode,
  } = useAdminNav()
  const [searchQuery, setSearchQuery] = useState('')
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all')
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

  // Filter service accounts
  const filteredAccounts = serviceAccounts.filter((account: ServiceAccount) => {
    if (statusFilter === 'active' && !account.is_active) return false
    if (statusFilter === 'inactive' && account.is_active) return false

    if (searchQuery) {
      const query = searchQuery.toLowerCase()
      return (
        account.display_name.toLowerCase().includes(query) ||
        account.slug.toLowerCase().includes(query)
      )
    }

    return true
  })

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
      createLabel="New Service Account"
      error={error}
      errorTitle="Failed to load service accounts"
      headerExtras={
        <Select
          onValueChange={(v) => setStatusFilter(v as StatusFilter)}
          value={statusFilter}
        >
          <SelectTrigger
            aria-label="Filter service accounts by status"
            className="w-36"
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">All Status</SelectItem>
            <SelectItem value="active">Active</SelectItem>
            <SelectItem value="inactive">Inactive</SelectItem>
          </SelectContent>
        </Select>
      }
      onCreate={goToCreate}
      onSearchChange={setSearchQuery}
      search={searchQuery}
      searchPlaceholder="Search service accounts..."
    >
      {/* Service Accounts Table */}
      <AdminTable
        columns={[
          {
            cellAlign: 'left',
            header: 'Service Account',
            headerAlign: 'left',
            key: 'name',
            render: (account) => (
              <UserIdentity
                displayName={account.display_name}
                image={account.avatar_url}
                kind="bot"
                secondary={account.description}
                size="medium"
              />
            ),
          },
          {
            cellAlign: 'left',
            header: 'Slug',
            headerAlign: 'left',
            key: 'slug',
            render: (account) => (
              <code
                className={
                  'bg-secondary text-secondary rounded px-2 py-0.5 text-xs'
                }
              >
                {account.slug}
              </code>
            ),
          },
          {
            cellAlign: 'center',
            header: 'Status',
            headerAlign: 'center',
            key: 'status',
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
            cellAlign: 'left',
            header: 'Last Authenticated',
            headerAlign: 'left',
            key: 'last_auth',
            render: (account) => (
              <span className="text-secondary text-xs">
                {formatDateTime(account.last_authenticated, {
                  fallback: 'Never',
                })}
              </span>
            ),
          },
        ]}
        emptyMessage={
          searchQuery || statusFilter !== 'all'
            ? 'No service accounts match your filters'
            : 'No service accounts created yet'
        }
        getDeleteLabel={(account) => account.display_name}
        getRowHref={(account) => editPath(account.slug)}
        getRowKey={(account) => account.slug}
        isDeleting={deleteMutation.isPending}
        loading={isLoading}
        onDelete={handleDelete}
        rows={filteredAccounts}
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
