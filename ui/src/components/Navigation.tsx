import { useState } from 'react'

import { Link, useLocation, useNavigate } from 'react-router-dom'

import {
  Activity,
  Building2,
  ChevronDown,
  Compass,
  FolderKanban,
  Inbox,
  LogOut,
  Moon,
  Plus,
  Settings,
  Sparkles,
  Sun,
  User,
  UserCircle,
} from 'lucide-react'

import logoDark from '@/assets/logo-dark.svg'
import logoLight from '@/assets/logo-light.svg'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useTheme } from '@/contexts/ThemeContext'
import { useAuth } from '@/hooks/useAuth'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useIcon } from '@/lib/icons'
import { cn } from '@/lib/utils'
import { useAssistantStore } from '@/stores/assistantStore'
import type { Organization } from '@/types'

import { NewTaskDialog } from './agents/NewTaskDialog'
import { useWaitingTaskCount } from './agents/taskQueries'
import { AssistantPanel } from './assistant/AssistantPanel'
import { NewOpsLogDialog } from './NewOpsLogDialog'
import { NewProjectDialog } from './NewProjectDialog'
import { TopBarSearch } from './search/TopBarSearch'
import { FirstLook } from './tour/FirstLook'
import { Button } from './ui/button'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from './ui/dropdown-menu'
import { IconTooltip } from './ui/tooltip'
import { UserIdentity } from './ui/user-identity'
import { ZoneNav } from './ZoneNav'

export function Navigation() {
  const { isDarkMode, toggleTheme } = useTheme()
  const { logout, user } = useAuth()
  const { organizations, selectedOrganization, setSelectedOrganization } =
    useOrganization()
  const navigate = useNavigate()
  const { pathname } = useLocation()
  const [newProjectOpen, setNewProjectOpen] = useState(false)
  const [newOpsEntryOpen, setNewOpsEntryOpen] = useState(false)
  const [newTaskOpen, setNewTaskOpen] = useState(false)
  // Each increment starts the First Look tour again.
  const [replay, setReplay] = useState(0)
  const assistantOpen = useAssistantStore((s) => s.isExpanded)
  const setAssistantOpen = useAssistantStore((s) => s.setExpanded)

  // Check if user is admin (safely cast to UserResponse to access is_admin)
  // One Settings area replaces both in plan slice E2.
  const { data: waiting } = useWaitingTaskCount(selectedOrganization?.slug)
  // The dialog lists agents, so it needs agent:read too.
  const canCreateTicket = useHasPermission(
    'ticket:create',
    selectedOrganization?.slug,
  )
  const canReadAgents = useHasPermission(
    'agent:read',
    selectedOrganization?.slug,
  )
  const canCreateTask = canCreateTicket && canReadAgents

  return (
    <>
      <nav className="border-tertiary bg-primary fixed top-0 right-0 left-0 z-50 border-b transition-colors">
        <div className="flex h-16 items-center justify-between px-6">
          {/* Logo and Brand */}
          <div className="flex items-center gap-8">
            <IconTooltip label="Home">
              <Button
                asChild
                className="hover:bg-secondary h-auto shrink-0 rounded-lg px-2 py-1.5 transition-all"
                variant="ghost"
              >
                {/* The logo is the Home link; its badge counts what waits on you. */}
                <Link
                  aria-current={pathname === '/dashboard' ? 'page' : undefined}
                  aria-label={
                    waiting ? `Home, ${waiting} waiting on you` : 'Home'
                  }
                  data-tour="home"
                  to="/dashboard"
                >
                  <span className="relative">
                    <img
                      alt=""
                      className="size-8"
                      src={isDarkMode ? logoDark : logoLight}
                    />
                    {waiting ? (
                      <span className="border-amber-border bg-amber-bg text-amber-text absolute -top-1 -right-1.5 min-w-4 rounded-full border px-1 text-center font-mono text-[10px] leading-4 tabular-nums">
                        {waiting}
                      </span>
                    ) : null}
                  </span>
                  <span className="text-primary" style={{ fontWeight: 800 }}>
                    Imbi
                  </span>
                </Link>
              </Button>
            </IconTooltip>

            <ZoneNav />
          </div>

          {/* Right Side Actions */}
          <div className="flex items-center gap-3">
            <TopBarSearch
              actions={[
                {
                  icon: FolderKanban,
                  label: 'New project',
                  run: () => setNewProjectOpen(true),
                },
                {
                  icon: Activity,
                  label: 'New ops log entry',
                  run: () => setNewOpsEntryOpen(true),
                },
                ...(canCreateTask
                  ? [
                      {
                        icon: Inbox,
                        label: 'New ticket',
                        run: () => setNewTaskOpen(true),
                      },
                    ]
                  : []),
              ]}
            />
            {/* Organization Selector */}
            {organizations.length > 1 && selectedOrganization && (
              <DropdownMenu modal={false}>
                <DropdownMenuTrigger asChild>
                  <Button
                    className="border-tertiary bg-primary text-primary hover:bg-secondary max-w-50 gap-2"
                    size="sm"
                    variant="outline"
                  >
                    <OrgIcon
                      className="size-4 shrink-0 rounded object-cover"
                      org={selectedOrganization}
                    />
                    <span className="truncate">
                      {selectedOrganization.name}
                    </span>
                    <ChevronDown className="size-3 shrink-0" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end" className="w-56">
                  {organizations.map((org) => (
                    <DropdownMenuItem
                      className={
                        selectedOrganization.slug === org.slug
                          ? 'font-medium'
                          : ''
                      }
                      key={org.slug}
                      onClick={() => setSelectedOrganization(org)}
                    >
                      <div className="flex items-center gap-2">
                        <OrgIcon
                          className="size-4 shrink-0 rounded object-cover"
                          org={org}
                        />
                        <div className="flex flex-col">
                          <span>{org.name}</span>
                          <span className="text-muted-foreground text-xs">
                            {org.slug}
                          </span>
                        </div>
                      </div>
                    </DropdownMenuItem>
                  ))}
                </DropdownMenuContent>
              </DropdownMenu>
            )}

            {/* Quick Actions Dropdown */}
            <DropdownMenu modal={false}>
              <DropdownMenuTrigger asChild>
                <Button
                  className="border-tertiary bg-primary text-primary hover:bg-secondary gap-2"
                  size="sm"
                  variant="outline"
                >
                  <Plus className="size-4" />
                  <ChevronDown className="size-3" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end" className="w-56">
                <DropdownMenuItem onClick={() => setNewOpsEntryOpen(true)}>
                  <Activity className="mr-2 size-4" />
                  <span>New Ops Log Entry</span>
                </DropdownMenuItem>
                <DropdownMenuItem onClick={() => setNewProjectOpen(true)}>
                  <FolderKanban className="mr-2 size-4" />
                  <span>New Project</span>
                </DropdownMenuItem>
                {canCreateTask && (
                  <DropdownMenuItem onClick={() => setNewTaskOpen(true)}>
                    <Inbox className="mr-2 size-4" />
                    <span>New Ticket</span>
                  </DropdownMenuItem>
                )}
              </DropdownMenuContent>
            </DropdownMenu>

            <IconTooltip label="Assistant">
              <Button
                aria-label="Assistant"
                aria-pressed={assistantOpen}
                className={cn(
                  'rounded-full',
                  assistantOpen
                    ? 'bg-amber-bg text-amber-text hover:bg-amber-bg hover:text-amber-text'
                    : 'text-secondary hover:bg-secondary',
                )}
                onClick={() => setAssistantOpen(!assistantOpen)}
                size="icon"
                variant="ghost"
              >
                <Sparkles className="size-4" />
              </Button>
            </IconTooltip>

            {/* Theme Toggle */}
            <IconTooltip label={isDarkMode ? 'Light mode' : 'Dark mode'}>
              <Button
                aria-label={isDarkMode ? 'Light mode' : 'Dark mode'}
                className="text-secondary hover:bg-secondary rounded-full"
                onClick={toggleTheme}
                size="icon"
                variant="ghost"
              >
                {isDarkMode ? (
                  <Sun className="size-4" />
                ) : (
                  <Moon className="size-4" />
                )}
              </Button>
            </IconTooltip>

            <IconTooltip label="Settings">
              <Button
                asChild
                className="text-secondary hover:bg-secondary rounded-full"
                size="icon"
                variant="ghost"
              >
                <Link aria-label="Settings" data-tour="settings" to="/settings">
                  <Settings className="size-4" />
                </Link>
              </Button>
            </IconTooltip>

            {/* User Profile Dropdown */}
            <DropdownMenu modal={false}>
              <DropdownMenuTrigger asChild>
                <Button
                  className="hover:bg-secondary rounded-full p-0"
                  size="icon"
                  variant="ghost"
                >
                  {user?.email ? (
                    <UserIdentity
                      displayName={user.display_name || user.username}
                      email={user.email}
                      hideName
                      linkToProfile={false}
                      size="small"
                    />
                  ) : (
                    <User className="size-4" />
                  )}
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end" className="w-56">
                {user && (
                  <div className="px-2 py-1.5 text-sm font-semibold">
                    {user.display_name || user.username}
                  </div>
                )}
                <DropdownMenuSeparator />
                <DropdownMenuItem
                  disabled={!user?.email}
                  onClick={() =>
                    user?.email &&
                    navigate(`/users/${encodeURIComponent(user.email)}`)
                  }
                >
                  <UserCircle className="mr-2 size-4" />
                  <span>Profile</span>
                </DropdownMenuItem>
                <DropdownMenuItem onClick={() => navigate('/settings')}>
                  <Settings className="mr-2 size-4" />
                  <span>Settings</span>
                </DropdownMenuItem>
                {selectedOrganization && (
                  <DropdownMenuItem
                    onClick={() => {
                      navigate('/dashboard')
                      setReplay((n) => n + 1)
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
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
        </div>
      </nav>
      <AssistantPanel />
      {selectedOrganization && (
        <FirstLook
          // A new organization has its own tour state.
          key={selectedOrganization.slug}
          orgSlug={selectedOrganization.slug}
          replay={replay}
        />
      )}
      <NewProjectDialog
        isOpen={newProjectOpen}
        onClose={() => setNewProjectOpen(false)}
        onProjectCreated={(id) => navigate(`/projects/${id}`)}
      />
      <NewOpsLogDialog
        isOpen={newOpsEntryOpen}
        onClose={() => setNewOpsEntryOpen(false)}
      />
      <NewTaskDialog
        isOpen={newTaskOpen}
        onClose={() => setNewTaskOpen(false)}
      />
    </>
  )
}

function OrgIcon({ className, org }: { className: string; org: Organization }) {
  const Icon = useIcon(org.icon ?? null, Building2)
  return <Icon className={className} />
}
