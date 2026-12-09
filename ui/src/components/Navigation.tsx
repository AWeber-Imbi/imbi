import { Link, useLocation } from 'react-router-dom'

import {
  ChevronDown,
  Moon,
  Plus,
  Settings,
  Sparkles,
  Sun,
  User,
} from 'lucide-react'

import logoDark from '@/assets/logo-dark.svg'
import logoLight from '@/assets/logo-light.svg'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useTheme } from '@/contexts/ThemeContext'
import { useAuth } from '@/hooks/useAuth'
import { cn } from '@/lib/utils'
import { useAssistantStore } from '@/stores/assistantStore'

import { useWaitingTaskCount } from './agents/taskQueries'
import { TopBarSearch } from './search/TopBarSearch'
import {
  CreateMenuItems,
  OrgIcon,
  OrgMenuItems,
  useCreateActions,
  UserMenuItems,
} from './ShellParts'
import { Button } from './ui/button'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from './ui/dropdown-menu'
import { IconTooltip } from './ui/tooltip'
import { UserIdentity } from './ui/user-identity'
import { ZoneNav } from './ZoneNav'

/** The top bar: the zones, search, create, and the user controls. */
export function Navigation({ onReplay }: { onReplay: () => void }) {
  const { isDarkMode, toggleTheme } = useTheme()
  const { user } = useAuth()
  const { organizations, selectedOrganization } = useOrganization()
  const { pathname } = useLocation()
  const { actions, dialogs } = useCreateActions()
  const assistantOpen = useAssistantStore((s) => s.isExpanded)
  const setAssistantOpen = useAssistantStore((s) => s.setExpanded)
  const { data: waiting } = useWaitingTaskCount(selectedOrganization?.slug)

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
            <TopBarSearch actions={actions} />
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
                  <OrgMenuItems />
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
                <CreateMenuItems actions={actions} />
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
                <UserMenuItems onReplay={onReplay} />
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
        </div>
      </nav>
      {dialogs}
    </>
  )
}
