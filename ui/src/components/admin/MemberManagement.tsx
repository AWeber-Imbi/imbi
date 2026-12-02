import { useState } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import {
  getRoles,
  inviteOrganizationMember,
  listOrganizationMembers,
  removeOrganizationMember,
  updateOrganizationMemberRole,
} from '@/api/endpoints'
import { AdminTable } from '@/components/ui/admin-table'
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
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { extractApiErrorDetail } from '@/lib/apiError'
import { buildReplacePatch } from '@/lib/json-patch'
import { queryKeys } from '@/lib/queryKeys'
import type { MemberInvite, Role } from '@/types'

import { AdminSection } from './AdminSection'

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
  const { data: roles = [] } = useQuery({
    enabled: canManage,
    queryFn: ({ signal }) => getRoles(signal),
    queryKey: ['roles'],
    select: (all: Role[]) => all.filter((r) => !SERVICE_ROLES.has(r.slug)),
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
      toast.success(
        result.created
          ? `Invited ${result.email}`
          : `Added ${result.email} to the organization`,
      )
    },
  })

  if (!orgSlug) {
    return (
      <div className="text-tertiary py-12 text-center">
        Select an organization to manage members.
      </div>
    )
  }

  const q = search.toLowerCase()
  const rows = members.filter(
    (m) =>
      m.email.toLowerCase().includes(q) ||
      (m.display_name ?? '').toLowerCase().includes(q),
  )

  return (
    <AdminSection
      createLabel="Invite"
      error={error}
      errorTitle="Failed to load members"
      onCreate={canManage ? () => setInviting(true) : undefined}
      onSearchChange={setSearch}
      search={search}
      searchPlaceholder="Search members..."
    >
      <AdminTable
        columns={[
          {
            header: 'Member',
            key: 'member',
            render: (m) => (
              <div>
                <div className="text-primary">{m.display_name || m.email}</div>
                <div className="text-tertiary text-sm">{m.email}</div>
              </div>
            ),
          },
          {
            header: 'Role',
            interactive: canManage,
            key: 'role',
            render: (m) =>
              canManage ? (
                <Select
                  disabled={updateRole.isPending}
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
                  <SelectContent>
                    {roles.map((role) => (
                      <SelectItem key={role.slug} value={role.slug}>
                        {role.name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              ) : (
                <span className="text-secondary">{m.role ?? 'No role'}</span>
              ),
          },
          {
            header: 'Status',
            key: 'status',
            render: (m) => (
              <span
                className={m.is_active ? 'text-secondary' : 'text-tertiary'}
              >
                {m.is_active ? 'Active' : 'Inactive'}
              </span>
            ),
          },
        ]}
        emptyMessage={search ? 'No members match.' : 'No members yet.'}
        getDeleteDescription={(m) =>
          `${m.email} loses access to this organization.`
        }
        getDeleteLabel={(m) => m.email}
        getRowKey={(m) => m.email}
        isDeleting={remove.isPending}
        loading={isLoading}
        onDelete={canManage ? (m) => remove.mutate(m.email) : undefined}
        rows={rows}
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
            A new user gets an account with no password. They sign in with SSO
            or set a password with a password reset. An existing user only gets
            the membership.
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
              <SelectContent>
                {roles.map((r) => (
                  <SelectItem key={r.slug} value={r.slug}>
                    {r.name}
                  </SelectItem>
                ))}
              </SelectContent>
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
