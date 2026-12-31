import { useState } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertCircle, ArrowLeft, Edit2, UserPlus, Users, X } from 'lucide-react'
import { toast } from 'sonner'

import {
  addTeamMember,
  getTeamMembers,
  getTeamSchema,
  removeTeamMember,
} from '@/api/endpoints'
import { DefaultModelSelect } from '@/components/admin/ai-models/DefaultModelSelect'
import { PersonPicker, usePeople } from '@/components/agents/ticketAttributes'
import { SlackChannelName } from '@/components/SlackChannelPicker'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { DynamicDetailFields } from '@/components/ui/dynamic-fields'
import { EntityIcon } from '@/components/ui/entity-icon'
import { Sk } from '@/components/ui/skeleton'
import { StatusBadge } from '@/components/ui/status-badge'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from '@/components/ui/tooltip'
import { UserIdentity } from '@/components/ui/user-identity'
import { extractApiErrorDetail } from '@/lib/apiError'
import { TEAM_BASE_FIELDS_SET } from '@/lib/constants'
import { extractDynamicFields } from '@/lib/utils'
import type { Team } from '@/types'

import { TeamKeyField } from './TeamKeyField'
import { TeamReviewLimitField } from './TeamReviewLimitField'

interface TeamDetailProps {
  onBack: () => void
  onEdit: () => void
  team: Team
}

export function TeamDetail({ onBack, onEdit, team }: TeamDetailProps) {
  const queryClient = useQueryClient()
  const [showAddMember, setShowAddMember] = useState(false)
  const [newMemberEmail, setNewMemberEmail] = useState('')
  const { isError: peopleError, people } = usePeople(team.organization.slug)
  const [confirm, setConfirm] = useState<null | {
    action: 'remove'
    email: string
  }>(null)

  const {
    data: members = [],
    error: membersError,
    isLoading: membersLoading,
  } = useQuery({
    queryFn: ({ signal }) =>
      getTeamMembers(team.organization.slug, team.slug, signal),
    queryKey: ['teamMembers', team.organization.slug, team.slug],
  })

  const { data: teamSchema, isLoading: schemaLoading } = useQuery({
    queryFn: ({ signal }) => getTeamSchema(signal),
    queryKey: ['teamSchema'],
    staleTime: 5 * 60 * 1000,
  })

  const addMemberMutation = useMutation({
    mutationFn: (email: string) =>
      addTeamMember(team.organization.slug, team.slug, email),
    onError: (error: unknown) => {
      toast.error(`Failed to add member: ${extractApiErrorDetail(error)}`)
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ['teamMembers', team.organization.slug, team.slug],
      })
      setNewMemberEmail('')
      setShowAddMember(false)
    },
  })

  const removeMemberMutation = useMutation({
    mutationFn: (email: string) =>
      removeTeamMember(team.organization.slug, team.slug, email),
    onError: (error: unknown) => {
      toast.error(`Failed to remove member: ${extractApiErrorDetail(error)}`)
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ['teamMembers', team.organization.slug, team.slug],
      })
    },
  })

  const handleRemoveMember = (email: string) => {
    setConfirm({ action: 'remove', email })
  }

  return (
    <div className="space-y-6">
      {/* Back button */}
      <div>
        <Button onClick={onBack} variant="outline">
          <ArrowLeft className="mr-2 size-4" />
          Back
        </Button>
      </div>

      {/* Team info card */}
      <Card>
        <CardHeader className="flex flex-row items-start justify-between space-y-0 border-b px-6 py-5">
          <div>
            <div className="flex items-center gap-3">
              {team.icon && (
                <EntityIcon
                  className="size-8 rounded object-cover"
                  icon={team.icon}
                />
              )}
              <CardTitle>{team.name}</CardTitle>
            </div>
            {team.description && (
              <p className="text-secondary mt-1 text-sm">{team.description}</p>
            )}
          </div>
          <Button
            className="bg-action text-action-foreground hover:bg-action-hover"
            onClick={onEdit}
          >
            <Edit2 className="mr-2 size-4" />
            Edit Team
          </Button>
        </CardHeader>

        <CardContent className="p-6">
          <div className="grid grid-cols-2 gap-6">
            <div>
              <div className="text-secondary text-sm">Slug</div>
              <div className="text-primary mt-1">
                <code className="bg-secondary text-primary rounded px-2 py-1 text-sm">
                  {team.slug}
                </code>
              </div>
            </div>
            <div>
              <div className="text-secondary text-sm">Organization</div>
              <div className="text-primary mt-1">{team.organization.name}</div>
            </div>
            <div>
              <div className="text-secondary text-sm">Slack channel</div>
              <div className="text-primary mt-1">
                {team.slack_channel ? (
                  <SlackChannelName
                    orgSlug={team.organization.slug}
                    value={team.slack_channel}
                  />
                ) : (
                  `#${team.slug}`
                )}
              </div>
            </div>
            <div>
              <div className="text-secondary text-sm">Default model</div>
              <div className="mt-1">
                <DefaultModelSelect
                  className="w-64"
                  orgSlug={team.organization.slug}
                  teamSlug={team.slug}
                />
              </div>
            </div>
            <div>
              <div className="text-secondary text-sm">Ticket key</div>
              <div className="mt-1">
                <TeamKeyField
                  key={`${team.organization.slug}/${team.slug}`}
                  orgSlug={team.organization.slug}
                  teamSlug={team.slug}
                />
              </div>
            </div>
            <div>
              <div className="text-secondary text-sm">Review limit</div>
              <div className="mt-1">
                <TeamReviewLimitField
                  key={`${team.organization.slug}/${team.slug}`}
                  orgSlug={team.organization.slug}
                  teamSlug={team.slug}
                />
              </div>
            </div>
            {schemaLoading && <DynamicFieldsSkeleton />}
            {teamSchema && (
              <DynamicDetailFields
                data={extractDynamicFields(team, TEAM_BASE_FIELDS_SET)}
                schema={teamSchema}
              />
            )}
          </div>
        </CardContent>
      </Card>

      {/* Team Members */}
      <Card>
        <CardHeader className="space-y-0 border-b px-6 py-5">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Users className="text-secondary size-5" />
              <CardTitle>Team Members</CardTitle>
              <span className="bg-secondary text-primary ml-2 rounded px-2 py-1 text-sm">
                {members.length}
              </span>
            </div>
            <Button
              onClick={() => setShowAddMember(!showAddMember)}
              variant="outline"
            >
              <UserPlus className="mr-2 size-4" />
              Add Member
            </Button>
          </div>

          {/* Add Member Panel */}
          {showAddMember && (
            <div className="border-input bg-secondary mt-4 rounded-lg border p-4">
              <div className="flex items-center gap-3">
                <PersonPicker
                  ariaLabel="New member"
                  className="flex-1"
                  loadError={peopleError}
                  onChange={setNewMemberEmail}
                  people={people.filter(
                    (p) => !members.some((m) => m.email === p.email),
                  )}
                  value={newMemberEmail}
                />
                <Button
                  className="bg-action text-action-foreground hover:bg-action-hover"
                  disabled={!newMemberEmail || addMemberMutation.isPending}
                  onClick={() => addMemberMutation.mutate(newMemberEmail)}
                >
                  {addMemberMutation.isPending ? 'Adding...' : 'Add'}
                </Button>
              </div>
              {!!addMemberMutation.error && (
                <div className="text-danger mt-2 flex items-center gap-2 text-xs">
                  <AlertCircle className="size-3" />
                  {extractApiErrorDetail(
                    addMemberMutation.error,
                    'Failed to add member',
                  )}
                </div>
              )}
            </div>
          )}
        </CardHeader>

        {/* Members List */}
        <CardContent className="p-0">
          {membersLoading ? (
            <TeamMembersSkeleton />
          ) : membersError ? (
            <div className="text-danger p-8 text-center text-sm">
              {extractApiErrorDetail(
                membersError,
                'Failed to load team members',
              )}
            </div>
          ) : members.length === 0 ? (
            <div className="text-tertiary py-12 text-center">
              No members in this team yet. Click "Add Member" to get started.
            </div>
          ) : (
            <Table>
              <TableHeader className="border-tertiary bg-secondary border-b">
                <TableRow>
                  <TableHead className="text-tertiary px-6 py-3 text-left text-xs font-medium tracking-wider uppercase">
                    Member
                  </TableHead>
                  <TableHead className="text-tertiary px-6 py-3 text-left text-xs font-medium tracking-wider uppercase">
                    Email
                  </TableHead>
                  <TableHead className="text-tertiary px-6 py-3 text-left text-xs font-medium tracking-wider uppercase">
                    Status
                  </TableHead>
                  <TableHead className="text-tertiary px-6 py-3 text-right text-xs font-medium tracking-wider uppercase">
                    Actions
                  </TableHead>
                </TableRow>
              </TableHeader>
              <TableBody className="divide-tertiary divide-y">
                {members.map((member) => (
                  <TableRow className="hover:bg-secondary" key={member.email}>
                    <TableCell className="px-6 py-4">
                      <UserIdentity
                        displayName={member.display_name}
                        email={member.email}
                        size="small"
                      />
                    </TableCell>
                    <TableCell className="text-secondary px-6 py-4 text-sm">
                      {member.email}
                    </TableCell>
                    <TableCell className="px-6 py-4">
                      <StatusBadge
                        status={member.is_active ? 'success' : 'neutral'}
                      >
                        {member.is_active ? 'Active' : 'Inactive'}
                      </StatusBadge>
                    </TableCell>
                    <TableCell className="px-6 py-4 text-right">
                      <TooltipProvider delayDuration={200}>
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <Button
                              aria-label={`Remove ${member.display_name} from team`}
                              className="text-danger hover:bg-danger size-7"
                              disabled={removeMemberMutation.isPending}
                              onClick={() => handleRemoveMember(member.email)}
                              size="icon"
                              type="button"
                              variant="ghost"
                            >
                              <X className="size-4" />
                            </Button>
                          </TooltipTrigger>
                          <TooltipContent>
                            <p>Remove from team</p>
                          </TooltipContent>
                        </Tooltip>
                      </TooltipProvider>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>
      <ConfirmDialog
        confirmLabel="Remove"
        description="Remove this member from the team?"
        onCancel={() => setConfirm(null)}
        onConfirm={() => {
          if (confirm?.action === 'remove') {
            removeMemberMutation.mutate(confirm.email)
          }
          setConfirm(null)
        }}
        open={confirm?.action === 'remove'}
        title="Remove team member"
      />
    </div>
  )
}

function DynamicFieldsSkeleton() {
  return (
    <>
      {[0, 1].map((i) => (
        <div className="flex flex-col gap-1.5" key={i}>
          <Sk h={12} w={96} />
          <Sk h={14} w="60%" />
        </div>
      ))}
    </>
  )
}

function TeamMembersSkeleton() {
  return (
    <div className="divide-tertiary divide-y">
      {[0, 1, 2].map((i) => (
        <div className="flex items-center gap-3 px-6 py-4" key={i}>
          <Sk circle h={32} w={32} />
          <div className="flex flex-1 flex-col gap-1.5">
            <Sk h={13} w="35%" />
            <Sk h={11} w="50%" />
          </div>
          <Sk h={20} r={6} w={64} />
        </div>
      ))}
    </div>
  )
}
