import { useState } from 'react'

import { useNavigate } from 'react-router-dom'

import {
  Activity,
  Building2,
  Compass,
  FolderKanban,
  Inbox,
  LogOut,
  PanelLeft,
  PanelTop,
  Settings,
  UserCircle,
} from 'lucide-react'

import { useOrganization } from '@/contexts/OrganizationContext'
import { useAuth } from '@/hooks/useAuth'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useUiPreferences } from '@/hooks/useUiPreferences'
import { useIcon } from '@/lib/icons'
import type { Organization } from '@/types'

import { NewTaskDialog } from './agents/NewTaskDialog'
import { NewOpsLogDialog } from './NewOpsLogDialog'
import { NewProjectDialog } from './NewProjectDialog'
import type { SearchAction } from './search/TopBarSearch'
import { DropdownMenuItem, DropdownMenuSeparator } from './ui/dropdown-menu'

// The parts that the top bar and the sidebar share.

/** The items of a Create menu. */
export function CreateMenuItems({ actions }: { actions: SearchAction[] }) {
  return actions.map(({ icon: Icon, label, run }) => (
    <DropdownMenuItem key={label} onClick={run}>
      <Icon className="mr-2 size-4" />
      <span>{label}</span>
    </DropdownMenuItem>
  ))
}

export function OrgIcon({
  className,
  org,
}: {
  className: string
  org: Organization
}) {
  const Icon = useIcon(org.icon ?? null, Building2)
  return <Icon className={className} />
}

/** The items of the organization picker. */
export function OrgMenuItems() {
  const { organizations, selectedOrganization, setSelectedOrganization } =
    useOrganization()
  return organizations.map((org) => (
    <DropdownMenuItem
      className={selectedOrganization?.slug === org.slug ? 'font-medium' : ''}
      key={org.slug}
      onClick={() => setSelectedOrganization(org)}
    >
      <div className="flex items-center gap-2">
        <OrgIcon className="size-4 shrink-0 rounded object-cover" org={org} />
        <div className="flex flex-col">
          <span>{org.name}</span>
          <span className="text-muted-foreground text-xs">{org.slug}</span>
        </div>
      </div>
    </DropdownMenuItem>
  ))
}

/**
 * The create actions (New ticket, New project, New ops log entry) and
 * the dialogs they open. Render `dialogs` once.
 */
export function useCreateActions() {
  const navigate = useNavigate()
  const { selectedOrganization } = useOrganization()
  const [open, setOpen] = useState<'opsLog' | 'project' | 'ticket' | null>(null)
  // The ticket dialog lists agents, so it needs agent:read too.
  const canCreateTicket = useHasPermission(
    'ticket:create',
    selectedOrganization?.slug,
  )
  const canReadAgents = useHasPermission(
    'agent:read',
    selectedOrganization?.slug,
  )
  const close = () => setOpen(null)
  const actions: SearchAction[] = [
    ...(canCreateTicket && canReadAgents
      ? [{ icon: Inbox, label: 'New ticket', run: () => setOpen('ticket') }]
      : []),
    {
      icon: FolderKanban,
      label: 'New project',
      run: () => setOpen('project'),
    },
    {
      icon: Activity,
      label: 'New ops log entry',
      run: () => setOpen('opsLog'),
    },
  ]
  const dialogs = (
    <>
      <NewProjectDialog
        isOpen={open === 'project'}
        onClose={close}
        onProjectCreated={(id) => navigate(`/projects/${id}`)}
      />
      <NewOpsLogDialog isOpen={open === 'opsLog'} onClose={close} />
      <NewTaskDialog isOpen={open === 'ticket'} onClose={close} />
    </>
  )
  return { actions, dialogs }
}

/**
 * The items of the user menu: profile, Settings, the navigation layout,
 * the tour, and sign out.
 */
export function UserMenuItems({ onReplay }: { onReplay: () => void }) {
  const { logout, user } = useAuth()
  const { selectedOrganization } = useOrganization()
  const navigate = useNavigate()
  const { prefs, set } = useUiPreferences()
  const side = prefs.nav === 'side'
  return (
    <>
      {user && (
        <div className="px-2 py-1.5 text-sm font-semibold">
          {user.display_name || user.username}
        </div>
      )}
      <DropdownMenuSeparator />
      <DropdownMenuItem
        disabled={!user?.email}
        onClick={() =>
          user?.email && navigate(`/users/${encodeURIComponent(user.email)}`)
        }
      >
        <UserCircle className="mr-2 size-4" />
        <span>Profile</span>
      </DropdownMenuItem>
      <DropdownMenuItem onClick={() => navigate('/settings')}>
        <Settings className="mr-2 size-4" />
        <span>Settings</span>
      </DropdownMenuItem>
      <DropdownMenuItem onClick={() => set({ nav: side ? 'top' : 'side' })}>
        {side ? (
          <PanelTop className="mr-2 size-4" />
        ) : (
          <PanelLeft className="mr-2 size-4" />
        )}
        <span>{side ? 'Use the top bar' : 'Use the sidebar'}</span>
      </DropdownMenuItem>
      {selectedOrganization && (
        <DropdownMenuItem
          onClick={() => {
            navigate('/dashboard')
            onReplay()
          }}
        >
          <Compass className="mr-2 size-4" />
          <span>Replay the tour</span>
        </DropdownMenuItem>
      )}
      <DropdownMenuSeparator />
      <DropdownMenuItem onClick={logout}>
        <LogOut className="mr-2 size-4" />
        <span>Sign Out</span>
      </DropdownMenuItem>
    </>
  )
}
