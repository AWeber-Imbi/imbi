import { type ReactNode, useState } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import {
  getRoles,
  inviteOrganizationMember,
  listOrganizationMembers,
  removeOrganizationMember,
  updateOrganizationMemberRole,
} from '@/api/endpoints'
import { SettingsCreateButton } from '@/components/settings/SettingsCreateButton'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { FormField } from '@/components/ui/form-field'
import { Input } from '@/components/ui/input'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { SortButton, useSort } from '@/components/ui/sortable'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { UserIdentity } from '@/components/ui/user-identity'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { extractApiErrorDetail } from '@/lib/apiError'
import { buildReplacePatch } from '@/lib/json-patch'
import { queryKeys } from '@/lib/queryKeys'
import type { MemberInvite, OrganizationMember, Role } from '@/types'

import { AdminSection } from './AdminSection'
import { ColumnPicker, useHiddenColumns } from './ColumnPicker'

/** The roles of Imbi's own service accounts. The API refuses them here. */
const SERVICE_ROLES = new Set([
  'imbi-assistant',
  'imbi-gateway',
  'imbi-scheduler',
  'imbi-slackbot',
  'imbi-workflows',
])

/**
 * The users of the organization and their roles. A member with
 * `organization:members:manage` invites users, changes roles, and
 * removes members.
 */
export function MemberManagement() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? ''
  const canManage = useHasPermission('organization:members:manage', orgSlug)
  const queryClient = useQueryClient()
  const [search, setSearch] = useState('')
  const [inviting, setInviting] = useState(false)
  const [hidden, setHidden] = useHiddenColumns('members')

  const membersKey = queryKeys.organizationMembers(orgSlug)
  const {
    data: members = [],
    error,
    isLoading,
  } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listOrganizationMembers(orgSlug, signal),
    queryKey: membersKey,
  })
  const {
    data: roles = [],
    error: rolesError,
    isSuccess: rolesReady,
  } = useQuery({
    enabled: canManage,
    queryFn: ({ signal }) => getRoles(signal),
    queryKey: ['roles'],
    // The API refuses platform and service account roles here.
    select: (all: Role[]) =>
      all.filter((r) => !r.platform && !SERVICE_ROLES.has(r.slug)),
  })

  const onSuccess = () => {
    queryClient.invalidateQueries({ queryKey: membersKey })
  }
  const onError = (e: Error) => toast.error(extractApiErrorDetail(e))

  const updateRole = useMutation({
    mutationFn: (args: { email: string; role: string }) =>
      updateOrganizationMemberRole(
        orgSlug,
        args.email,
        buildReplacePatch({ role_slug: args.role }),
      ),
    onError,
    onSuccess,
  })
  const remove = useMutation({
    mutationFn: (email: string) => removeOrganizationMember(orgSlug, email),
    onError,
    onSuccess,
  })
  const invite = useMutation({
    mutationFn: (data: MemberInvite) => inviteOrganizationMember(orgSlug, data),
    onError,
    onSuccess: (result) => {
      onSuccess()
      setInviting(false)
      toast.success(`Invited ${result.email}`)
    },
  })

  const roleName = (slug: null | string | undefined) =>
    slug ? (roles.find((r) => r.slug === slug)?.name ?? slug) : 'No role'
  const q = search.trim().toLowerCase()
  const searched = members.filter(
    (m) =>
      !q ||
      m.email.toLowerCase().includes(q) ||
      (m.display_name ?? '').toLowerCase().includes(q),
  )
  const { facet, matches } = useTableFacets(FACET_KEYS, facetValues, searched)
  const sort = useSort(searched.filter(matches), SORT_KEYS)
  const header = (
    key: keyof typeof SORT_KEYS,
    label: string,
    filter?: ReactNode,
  ) => {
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

  if (!orgSlug) {
    return (
      <div className="text-tertiary py-12 text-center">
        Select an organization to manage members.
      </div>
    )
  }

  return (
    <AdminSection
      error={error ?? rolesError}
      errorTitle={error ? 'Failed to load members' : 'Failed to load roles'}
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      onSearchChange={setSearch}
      search={search}
      searchPlaceholder="Search members..."
    >
      <SettingsCreateButton
        label="Invite member"
        onClick={canManage && rolesReady ? () => setInviting(true) : undefined}
      />
      <AdminTable
        columns={(
          [
            {
              ...header('member', 'Member'),
              render: (m) => (
                <UserIdentity
                  displayName={m.display_name}
                  email={m.email}
                  linkToProfile={false}
                  secondary={m.display_name ? m.email : undefined}
                  size="medium"
                />
              ),
            },
            {
              ...header('role', 'Role', facet('role', 'Role', roleName)),
              interactive: canManage,
              render: (m) =>
                canManage ? (
                  <Select
                    disabled={updateRole.isPending || !rolesReady}
                    onValueChange={(role) =>
                      updateRole.mutate({ email: m.email, role })
                    }
                    value={m.role ?? ''}
                  >
                    <SelectTrigger
                      aria-label={`Role for ${m.email}`}
                      className="w-48"
                    >
                      <SelectValue placeholder="No role" />
                    </SelectTrigger>
                    <RoleOptions roles={roles} />
                  </Select>
                ) : (
                  <span className="text-secondary text-sm">
                    {roleName(m.role)}
                  </span>
                ),
            },
            {
              ...header(
                'status',
                'Status',
                facet('status', 'Status', (s) => s),
              ),
              render: (m) =>
                m.is_active ? (
                  <Badge variant="success">Active</Badge>
                ) : (
                  <Badge variant="neutral">Inactive</Badge>
                ),
            },
          ] satisfies AdminTableColumn<OrganizationMember>[]
        ).filter((c) => !hidden.includes(c.key))}
        emptyMessage={
          members.length === 0 ? 'No members yet.' : 'No members match.'
        }
        getDeleteDescription={(m) =>
          `${m.email} loses access to this organization.`
        }
        getDeleteLabel={(m) => m.email}
        getRowHref={(m) => `/users/${encodeURIComponent(m.email)}`}
        getRowKey={(m) => m.email}
        getRowLabel={(m) => m.display_name || m.email}
        isDeleting={remove.isPending}
        loading={isLoading}
        onDelete={canManage ? (m) => remove.mutate(m.email) : undefined}
        rows={sort.sorted}
      />
      {inviting && (
        <InviteDialog
          isSaving={invite.isPending}
          onClose={() => setInviting(false)}
          onInvite={(data) => invite.mutate(data)}
          roles={roles}
        />
      )}
    </AdminSection>
  )
}

const FACET_KEYS = ['role', 'status'] as const

// The columns the user can hide; Member always shows.
const OPTIONAL_COLUMNS: [string, string][] = [
  ['role', 'Role'],
  ['status', 'Status'],
]

const SORT_KEYS = {
  member: (m: OrganizationMember) => m.display_name || m.email,
  role: (m: OrganizationMember) => m.role ?? '',
  status: (m: OrganizationMember) => (m.is_active ? 'Active' : 'Inactive'),
}

function facetValues(
  m: OrganizationMember,
  key: (typeof FACET_KEYS)[number],
): string[] {
  if (key === 'role') return [m.role ?? '']
  return [m.is_active ? 'Active' : 'Inactive']
}

function InviteDialog({
  isSaving,
  onClose,
  onInvite,
  roles,
}: {
  isSaving: boolean
  onClose: () => void
  onInvite: (data: MemberInvite) => void
  roles: Role[]
}) {
  const [email, setEmail] = useState('')
  const [displayName, setDisplayName] = useState('')
  const [role, setRole] = useState('')
  const ready = email.trim() && displayName.trim() && role
  return (
    <Dialog onOpenChange={(open) => !open && onClose()} open>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Invite a member</DialogTitle>
          <DialogDescription>
            Imbi emails the user a link to set a password or to sign in. For a
            member, this changes the role.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-4 p-6">
          <FormField htmlFor="invite-email" label="Email" required>
            <Input
              id="invite-email"
              onChange={(e) => setEmail(e.target.value)}
              type="email"
              value={email}
            />
          </FormField>
          <FormField htmlFor="invite-name" label="Display name" required>
            <Input
              id="invite-name"
              onChange={(e) => setDisplayName(e.target.value)}
              value={displayName}
            />
          </FormField>
          <FormField label="Role" required>
            <Select onValueChange={setRole} value={role}>
              <SelectTrigger aria-label="Role">
                <SelectValue placeholder="Select a role" />
              </SelectTrigger>
              <RoleOptions roles={roles} />
            </Select>
          </FormField>
        </div>
        <DialogFooter>
          <Button onClick={onClose} variant="outline">
            Cancel
          </Button>
          <Button
            disabled={isSaving || !ready}
            onClick={() =>
              onInvite({
                display_name: displayName.trim(),
                email: email.trim(),
                role_slug: role,
              })
            }
          >
            Invite
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function RoleOptions({ roles }: { roles: Role[] }) {
  return (
    <SelectContent>
      {roles.map((role) => (
        <SelectItem key={role.slug} value={role.slug}>
          {role.name}
        </SelectItem>
      ))}
    </SelectContent>
  )
}
