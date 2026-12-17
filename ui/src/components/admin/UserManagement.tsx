import { type ReactNode } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Crown, Power } from 'lucide-react'
import { toast } from 'sonner'

import {
  createAdminUser,
  deleteAdminUser,
  getAdminUser,
  listAdminUsers,
  updateAdminUser,
} from '@/api/endpoints'
import { PageCreateButton } from '@/components/PageActions'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { Sk } from '@/components/ui/skeleton'
import { sortHeader, useSort } from '@/components/ui/sortable'
import { Switch } from '@/components/ui/switch'
import { useTableFacets } from '@/components/ui/table-controls'
import { useAdminCrud } from '@/hooks/useAdminCrud'
import { useAdminNav } from '@/hooks/useAdminNav'
import { useUrlFlag, useUrlSearch } from '@/hooks/useUrlParam'
import { extractApiErrorDetail } from '@/lib/apiError'
import { formatDateTime } from '@/lib/formatDate'
import { buildDiffPatch, buildReplacePatch } from '@/lib/json-patch'
import { cn } from '@/lib/utils'
import type { AdminUser, AdminUserCreate, PatchOperation } from '@/types'

import { Badge, badgeVariants } from '../ui/badge'
import { UserIdentity } from '../ui/user-identity'
import { AdminSection } from './AdminSection'
import { ColumnPicker, useHiddenColumns } from './ColumnPicker'
import { UserDetail } from './users/UserDetail'
import { UserForm } from './users/UserForm'

const FACET_KEYS = ['status', 'type'] as const

const SORT = {
  email: (u: AdminUser) => u.email,
  last_login: (u: AdminUser) =>
    u.last_login ? Date.parse(u.last_login) : null,
  status: (u: AdminUser) => statusOf(u),
  type: (u: AdminUser) => typeOf(u),
  user: (u: AdminUser) => u.display_name || u.email,
}

type SortKey = keyof typeof SORT

// The columns the user can hide; User always shows.
const OPTIONAL_COLUMNS: [string, string][] = [
  ['email', 'Email'],
  ['type', 'Type'],
  ['status', 'Status'],
  ['last_login', 'Last login'],
]

export function UserManagement() {
  const queryClient = useQueryClient()
  const {
    detailPath,
    goToCreate,
    goToEdit,
    goToList,
    slug: selectedUserEmail,
    viewMode,
  } = useAdminNav()
  const [searchQuery, setSearchQuery] = useUrlSearch()
  const [showInactive, setShowInactive] = useUrlFlag('inactive')
  const [hidden, setHidden] = useHiddenColumns('settings-users')

  const {
    createMutation,
    deleteMutation,
    error,
    isLoading,
    items: users,
    updateMutation,
  } = useAdminCrud<
    AdminUser,
    AdminUserCreate,
    { email: string; operations: PatchOperation[] },
    string
  >({
    createFn: createAdminUser,
    deleteErrorLabel: 'user',
    deleteFn: deleteAdminUser,
    listFn: (signal) => listAdminUsers(undefined, signal),
    onMutationSuccess: goToList,
    queryKey: ['adminUsers'],
    updateFn: ({ email, operations }) => updateAdminUser(email, operations),
  })

  // Toggle-active is a bespoke mutation: it fires in the list view, mustn't
  // navigate, and toasts on failure but not via useAdminCrud's update flow.
  const toggleActiveMutation = useMutation({
    mutationFn: ({
      email,
      operations,
    }: {
      email: string
      operations: PatchOperation[]
    }) => updateAdminUser(email, operations),
    onError: (error: unknown) => {
      toast.error(`Failed to update user: ${extractApiErrorDetail(error)}`)
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['adminUsers'] })
    },
  })

  // Filter users locally - exclude service accounts (managed separately)
  const filteredUsers = users.filter((user) => {
    if (user.is_service_account) return false
    if (!showInactive && !user.is_active) return false

    if (searchQuery) {
      const query = searchQuery.toLowerCase()
      const matches =
        user.email.toLowerCase().includes(query) ||
        user.display_name.toLowerCase().includes(query)
      if (!matches) return false
    }

    return true
  })

  const { facet, matches } = useTableFacets(
    FACET_KEYS,
    facetValues,
    filteredUsers,
    // Without inactive users, each row has the same status. A Status filter
    // that stays set must not empty the table.
    showInactive ? hidden : [...hidden, 'status'],
  )
  const sort = useSort(filteredUsers.filter(matches), SORT)
  const header = (key: SortKey, label: string, filter?: ReactNode) =>
    sortHeader(sort, key, label, filter)

  const handleToggleActive = (user: AdminUser) => {
    toggleActiveMutation.mutate({
      email: user.email,
      operations: buildReplacePatch({ is_active: !user.is_active }),
    })
  }

  const handleDelete = (user: AdminUser) => {
    deleteMutation.mutate(user.email)
  }

  // Fetch full user detail (with orgs) when viewing/editing a specific user
  const {
    data: selectedUser = null,
    error: selectedUserError,
    isLoading: selectedUserLoading,
  } = useQuery({
    enabled:
      !!selectedUserEmail && (viewMode === 'detail' || viewMode === 'edit'),
    queryFn: ({ signal }) => getAdminUser(selectedUserEmail!, signal),
    queryKey: ['adminUser', selectedUserEmail],
  })

  const handleEditClick = (user: AdminUser) => {
    goToEdit(user.email)
  }

  const handleSave = (userData: AdminUserCreate) => {
    if (viewMode === 'create') {
      createMutation.mutate(userData)
    } else if (selectedUser) {
      // Strip create-only single-org fields; memberships flow via `organizations`
      const { organization_slug: _, role_slug: __, ...updateData } = userData
      // Normalize selectedUser.organizations to {organization_slug, role}
      // so the diff doesn't see organization_name as a phantom change.
      const before = {
        ...selectedUser,
        organizations: (selectedUser.organizations ?? []).map((m) => ({
          organization_slug: m.organization_slug,
          role: m.role,
        })),
      }
      const operations = buildDiffPatch(
        before as unknown as Record<string, unknown>,
        updateData as unknown as Record<string, unknown>,
        { fields: Object.keys(updateData) },
      )
      if (operations.length === 0) {
        goToList()
        return
      }
      updateMutation.mutate({ email: selectedUser.email, operations })
    }
  }

  const handleCancel = () => {
    goToList()
  }

  // For deep-linked edit/detail: resolve the per-user fetch before rendering
  // so UserForm never gets user={null} and detail doesn't flash back to list.
  if ((viewMode === 'edit' || viewMode === 'detail') && !!selectedUserEmail) {
    if (selectedUserLoading) {
      return <UserDetailSkeleton />
    }
    if (selectedUserError) {
      return (
        <ErrorBanner error={selectedUserError} title="Failed to load user" />
      )
    }
    if (!selectedUser) {
      return (
        <div className="border-tertiary text-secondary rounded-lg border p-4">
          User not found. They may have been removed.
        </div>
      )
    }
  }

  if (viewMode === 'create' || viewMode === 'edit') {
    return (
      <UserForm
        error={createMutation.error || updateMutation.error}
        isDeleting={deleteMutation.isPending}
        isLoading={createMutation.isPending || updateMutation.isPending}
        onCancel={handleCancel}
        onDelete={handleDelete}
        onSave={handleSave}
        user={selectedUser}
      />
    )
  }

  if (viewMode === 'detail' && selectedUser) {
    return (
      <UserDetail
        onBack={handleCancel}
        onEdit={() => handleEditClick(selectedUser)}
        user={selectedUser}
      />
    )
  }

  return (
    <AdminSection
      error={error}
      errorTitle="Failed to load users"
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      headerExtras={
        <label className="text-secondary flex items-center gap-2 text-sm">
          <Switch checked={showInactive} onCheckedChange={setShowInactive} />
          Show inactive users
        </label>
      }
      onSearchChange={setSearchQuery}
      search={searchQuery}
      searchPlaceholder="Search users..."
    >
      <PageCreateButton label="New user" onClick={goToCreate} />
      <AdminTable
        columns={
          [
            {
              ...header('user', 'User'),
              render: (user) => (
                <UserIdentity
                  displayName={user.display_name}
                  email={user.email}
                  linkToProfile={false}
                  size="small"
                />
              ),
            },
            {
              ...header('email', 'Email'),
              render: (user) => (
                <span className="text-secondary text-sm">{user.email}</span>
              ),
            },
            {
              ...header('type', 'Type', facet('type', 'Type')),
              render: (user) =>
                user.is_admin ? (
                  <Badge className="gap-1" variant="danger">
                    <Crown className="size-3" />
                    Admin
                  </Badge>
                ) : (
                  <Badge variant="info">User</Badge>
                ),
            },
            {
              ...header(
                'status',
                'Status',
                showInactive && facet('status', 'Status'),
              ),
              // The badge is a button: it turns the user on or off.
              interactive: true,
              render: (user) => (
                <Button
                  aria-label={`${user.is_active ? 'Deactivate' : 'Activate'} ${user.email}`}
                  className={cn(
                    badgeVariants({
                      variant: user.is_active ? 'success' : 'neutral',
                    }),
                    'h-auto gap-1',
                  )}
                  disabled={toggleActiveMutation.isPending}
                  onClick={(e) => {
                    e.stopPropagation()
                    handleToggleActive(user)
                  }}
                  variant="ghost"
                >
                  <Power className="size-3" />
                  {statusOf(user)}
                </Button>
              ),
            },
            {
              ...header('last_login', 'Last login'),
              render: (user) => (
                <span className="text-secondary text-xs">
                  {formatDateTime(user.last_login, { fallback: 'Never' })}
                </span>
              ),
            },
          ] satisfies AdminTableColumn<AdminUser>[]
        }
        emptyMessage={
          users.some((u) => !u.is_service_account)
            ? 'No users match your filters'
            : 'No users created yet'
        }
        getRowHref={(user) => detailPath(user.email)}
        getRowKey={(user) => user.email}
        getRowLabel={(user) => user.display_name || user.email}
        hiddenColumns={hidden}
        loading={isLoading}
        rows={sort.sorted}
      />
    </AdminSection>
  )
}

function facetValues(u: AdminUser, key: (typeof FACET_KEYS)[number]) {
  return [key === 'status' ? statusOf(u) : typeOf(u)]
}

function statusOf(u: AdminUser) {
  return u.is_active ? 'Active' : 'Inactive'
}

function typeOf(u: AdminUser) {
  return u.is_admin ? 'Admin' : 'User'
}

function UserDetailSkeleton() {
  return (
    <div className="space-y-6">
      <Sk h={36} r={6} w={88} />
      <div className="border-tertiary rounded-lg border">
        <div className="flex items-center gap-3 border-b px-6 py-5">
          <Sk circle h={48} w={48} />
          <div className="flex flex-col gap-2">
            <Sk h={16} w={180} />
            <Sk line w={220} />
          </div>
        </div>
        <div className="border-tertiary border-b px-6 py-5">
          <Sk h={28} r={4} w={120} />
        </div>
        <div className="grid grid-cols-2 gap-6 p-6">
          {[0, 1, 2, 3].map((i) => (
            <div className="flex flex-col gap-2" key={i}>
              <Sk line w={100} />
              <Sk line w="60%" />
            </div>
          ))}
        </div>
      </div>
    </div>
  )
}
