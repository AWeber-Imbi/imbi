import { useMemo, useState } from 'react'

import { Users } from 'lucide-react'

import { createTeam, deleteTeam, listTeams, updateTeam } from '@/api/endpoints'
import {
  AdminTable,
  type AdminTableColumn,
  type CanDeleteResult,
} from '@/components/ui/admin-table'
import { Card, CardContent, CardDescription } from '@/components/ui/card'
import { EntityIcon } from '@/components/ui/entity-icon'
import { SortButton, useSort } from '@/components/ui/sortable'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useAdminCrud } from '@/hooks/useAdminCrud'
import { useAdminNav } from '@/hooks/useAdminNav'
import { formatRelativeDate } from '@/lib/formatDate'
import { buildDiffPatch } from '@/lib/json-patch'
import type { PatchOperation, Team, TeamCreate } from '@/types'

import { AdminSection } from './AdminSection'
import { ColumnPicker, useHiddenColumns } from './ColumnPicker'
import { TeamDetail } from './teams/TeamDetail'
import { TeamForm } from './teams/TeamForm'

const projectCount = (t: Team) => t.relationships?.projects?.count ?? 0
const memberCount = (t: Team) => t.relationships?.members?.count ?? 0

const SORT = {
  members: memberCount,
  name: (t: Team) => t.name,
  projects: projectCount,
  slug: (t: Team) => t.slug,
  updated: (t: Team) => Date.parse(t.updated_at ?? t.created_at ?? ''),
}

type SortKey = keyof typeof SORT

const OPTIONAL_COLUMNS: [string, string][] = [
  ['slug', 'Slug'],
  ['projects', 'Projects'],
  ['members', 'Members'],
  ['updated', 'Last updated'],
]

export function TeamManagement() {
  const { selectedOrganization } = useOrganization()
  const {
    detailPath,
    goToCreate,
    goToEdit,
    goToList,
    slug: selectedTeamSlug,
    viewMode,
  } = useAdminNav()
  const [searchQuery, setSearchQuery] = useState('')
  const [hidden, setHidden] = useHiddenColumns('teams')

  const orgSlug = selectedOrganization?.slug

  const {
    createMutation,
    deleteMutation,
    error,
    isLoading,
    items: teams,
    updateMutation,
  } = useAdminCrud<
    Team,
    { orgSlug: string; team: TeamCreate },
    { operations: PatchOperation[]; orgSlug: string; slug: string },
    { orgSlug: string; slug: string }
  >({
    createFn: ({ orgSlug, team }) => createTeam(orgSlug, team),
    deleteErrorLabel: 'team',
    deleteFn: ({ orgSlug, slug }) => deleteTeam(orgSlug, slug),
    listFn: orgSlug ? (signal) => listTeams(orgSlug, signal) : null,
    onMutationSuccess: goToList,
    queryKey: ['teams', orgSlug],
    updateFn: ({ operations, orgSlug, slug }) =>
      updateTeam(orgSlug, slug, operations),
  })

  const filteredTeams = teams.filter((team) => {
    if (searchQuery) {
      const query = searchQuery.toLowerCase()
      return (
        team.name.toLowerCase().includes(query) ||
        team.slug.toLowerCase().includes(query) ||
        (team.description?.toLowerCase().includes(query) ?? false)
      )
    }
    return true
  })

  const sort = useSort(filteredTeams, SORT)
  const header = (key: SortKey, label: string) => ({
    ariaSort: sort.ariaSort(key),
    header: (
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>
    ),
    key,
  })

  const selectedTeam = useMemo(
    () => teams.find((t) => t.slug === selectedTeamSlug) || null,
    [teams, selectedTeamSlug],
  )

  const handleDelete = (team: Team) => {
    deleteMutation.mutate({ orgSlug: team.organization.slug, slug: team.slug })
  }

  const canDeleteTeam = (team: Team): CanDeleteResult => {
    const projects = projectCount(team)
    const members = memberCount(team)
    if (projects === 0 && members === 0) return { allowed: true }
    const blockedBy = [
      ...(projects > 0
        ? [{ count: projects, href: '/projects', label: 'project' }]
        : []),
      ...(members > 0 ? [{ count: members, label: 'member' }] : []),
    ]
    return { allowed: false, blockedBy }
  }

  const handleSave = (formOrgSlug: string, teamData: TeamCreate) => {
    if (viewMode === 'create') {
      createMutation.mutate({ orgSlug: formOrgSlug, team: teamData })
    } else if (selectedTeamSlug && selectedTeam) {
      const operations = buildDiffPatch(
        selectedTeam as unknown as Record<string, unknown>,
        teamData as unknown as Record<string, unknown>,
        { fields: Object.keys(teamData) },
      )
      if (operations.length === 0) {
        goToList()
        return
      }
      updateMutation.mutate({
        operations,
        orgSlug: selectedTeam.organization.slug || formOrgSlug,
        slug: selectedTeamSlug,
      })
    }
  }

  const handleCancel = () => {
    goToList()
  }

  if (!orgSlug && !isLoading && !error) {
    return (
      <div className="text-tertiary py-12 text-center">
        Select an organization to manage teams.
      </div>
    )
  }

  if (viewMode === 'create' || viewMode === 'edit') {
    return (
      <TeamForm
        error={createMutation.error || updateMutation.error}
        isLoading={createMutation.isPending || updateMutation.isPending}
        onCancel={handleCancel}
        onSave={handleSave}
        team={selectedTeam}
      />
    )
  }

  if (viewMode === 'detail' && selectedTeam) {
    return (
      <TeamDetail
        onBack={handleCancel}
        onEdit={() => goToEdit(selectedTeam.slug)}
        team={selectedTeam}
      />
    )
  }

  return (
    <AdminSection
      createLabel="New Team"
      error={error}
      errorTitle="Failed to load teams"
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      onCreate={goToCreate}
      onSearchChange={setSearchQuery}
      search={searchQuery}
      searchPlaceholder="Search teams..."
    >
      {/* Stats */}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        <Card>
          <CardContent className="p-4">
            <CardDescription className="text-secondary">
              Total Teams
            </CardDescription>
            <div className="text-primary mt-1 text-2xl">
              {filteredTeams.length}
            </div>
          </CardContent>
        </Card>
        <Card>
          <CardContent className="p-4">
            <CardDescription className="text-secondary">
              Total Projects
            </CardDescription>
            <div className="text-primary mt-1 text-2xl">
              {filteredTeams.reduce((sum, t) => sum + projectCount(t), 0)}
            </div>
          </CardContent>
        </Card>
        <Card>
          <CardContent className="p-4">
            <CardDescription className="text-secondary">
              Total Members
            </CardDescription>
            <div className="text-primary mt-1 text-2xl">
              {filteredTeams.reduce((sum, t) => sum + memberCount(t), 0)}
            </div>
          </CardContent>
        </Card>
      </div>

      <AdminTable
        canDelete={canDeleteTeam}
        columns={(
          [
            {
              ...header('name', 'Team'),
              render: (team) => (
                <div className="flex items-center gap-3">
                  <div className="bg-info flex size-8 shrink-0 items-center justify-center rounded-lg">
                    {team.icon ? (
                      <EntityIcon
                        className="size-5 rounded object-cover"
                        icon={team.icon}
                      />
                    ) : (
                      <Users className="text-info size-4" />
                    )}
                  </div>
                  <div>
                    <div className="text-primary font-medium">{team.name}</div>
                    {team.description && (
                      <div className="text-tertiary text-sm">
                        {team.description}
                      </div>
                    )}
                  </div>
                </div>
              ),
            },
            {
              ...header('slug', 'Slug'),
              render: (team) => (
                <span className="text-tertiary font-mono text-xs">
                  {team.slug}
                </span>
              ),
            },
            {
              ...header('projects', 'Projects'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (team) => <Count value={projectCount(team)} />,
            },
            {
              ...header('members', 'Members'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (team) => <Count value={memberCount(team)} />,
            },
            {
              ...header('updated', 'Last updated'),
              render: (team) =>
                formatRelativeDate(team.updated_at ?? team.created_at),
            },
          ] satisfies AdminTableColumn<Team>[]
        ).filter((c) => !hidden.includes(c.key))}
        emptyMessage={
          searchQuery
            ? 'No teams found matching your search.'
            : selectedOrganization
              ? `No teams in ${selectedOrganization.name} yet.`
              : 'No teams created yet.'
        }
        getDeleteLabel={(team) => team.name}
        getRowHref={(team) => detailPath(team.slug)}
        getRowKey={(team) => team.slug}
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
