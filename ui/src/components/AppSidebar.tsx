import { type ReactNode, useEffect, useRef } from 'react'

import { Link, useLocation } from 'react-router-dom'

import {
  ArrowLeft,
  ChevronDown,
  House,
  type LucideIcon,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  Settings,
  Sparkles,
  Sun,
  User,
  X,
} from 'lucide-react'

import logoDark from '@/assets/logo-dark.svg'
import logoLight from '@/assets/logo-light.svg'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useTheme } from '@/contexts/ThemeContext'
import { useAuth } from '@/hooks/useAuth'
import { useUiPreferences } from '@/hooks/useUiPreferences'
import { pageForPath } from '@/lib/nav'
import { session } from '@/lib/storage'
import { cn } from '@/lib/utils'
import { useAssistantStore } from '@/stores/assistantStore'

import { useWaitingTaskCount } from './agents/taskQueries'
import { TopBarSearch } from './search/TopBarSearch'
import { SettingsNav } from './settings/SettingsNav'
import {
  CreateMenuItems,
  OrgIcon,
  OrgMenuItems,
  useCreateActions,
  UserMenuItems,
} from './ShellParts'
import { useShortcuts } from './shortcuts/ShortcutsContext'
import { Button } from './ui/button'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from './ui/dropdown-menu'
import { IconTooltip } from './ui/tooltip'
import { UserIdentity } from './ui/user-identity'
import { PageItem, SoonItems, useVisibleZones } from './ZoneNav'

/** The sessionStorage key of the last page outside Settings. */
export const LAST_PAGE_KEY = 'imbi.lastPage'

const ITEM =
  'flex h-8 w-full items-center gap-2.5 rounded-md px-2.5 text-left text-sm transition-colors'
const IDLE = 'text-secondary hover:bg-secondary hover:text-primary'
const CURRENT = 'bg-amber-bg font-medium text-amber-text'
const RAIL_ITEM =
  'relative flex h-9 w-10 items-center justify-center rounded-lg transition-colors'

type Actions = ReturnType<typeof useCreateActions>['actions']

/**
 * The sidebar of the side navigation: 248px with the zones as groups,
 * or a 60px rail of icons whose zones open a flyout. On a Settings page
 * it holds the Settings nav instead. Below the md breakpoint it is a
 * modal drawer that `drawerOpen` shows; Escape closes it.
 */
export function AppSidebar({
  drawerOpen,
  onCloseDrawer,
  onOpenDrawer,
  onReplay,
  rail,
  settings,
}: {
  drawerOpen: boolean
  onCloseDrawer: () => void
  onOpenDrawer: () => void
  onReplay: () => void
  rail: boolean
  settings: boolean
}) {
  const { actions, dialogs } = useCreateActions()
  const ref = useRef<HTMLElement>(null)
  // Move focus into the drawer when it opens, unless it is there (the
  // search box that Cmd/Ctrl+K focuses).
  useEffect(() => {
    if (drawerOpen && !ref.current?.contains(document.activeElement))
      ref.current?.focus()
  }, [drawerOpen])
  return (
    <>
      {drawerOpen && (
        <div
          aria-hidden="true"
          className="fixed inset-0 z-40 bg-black/30 md:hidden"
          onClick={onCloseDrawer}
        />
      )}
      <aside
        aria-label="Main navigation"
        aria-modal={drawerOpen || undefined}
        className={cn(
          'border-tertiary bg-primary fixed inset-y-0 left-0 z-50 flex w-62 flex-col border-r transition-transform outline-none md:translate-x-0',
          // Closed, the drawer is out of the tab order too.
          drawerOpen ? 'translate-x-0' : '-translate-x-full max-md:invisible',
          rail
            ? 'items-center gap-1 px-0 py-3.5 md:w-15'
            : 'gap-3.5 px-3 py-3.5',
        )}
        onKeyDown={(e) => {
          if (drawerOpen && e.key === 'Escape') onCloseDrawer()
        }}
        ref={ref}
        role={drawerOpen ? 'dialog' : undefined}
        tabIndex={-1}
      >
        {settings ? (
          <SettingsSidebar
            actions={actions}
            onClose={onCloseDrawer}
            onOpen={onOpenDrawer}
            onReplay={onReplay}
          />
        ) : rail ? (
          <Rail actions={actions} onReplay={onReplay} />
        ) : (
          <Expanded
            actions={actions}
            onClose={onCloseDrawer}
            onOpen={onOpenDrawer}
            onReplay={onReplay}
          />
        )}
      </aside>
      {dialogs}
    </>
  )
}

function AssistantButton({ rail }: { rail?: boolean }) {
  const open = useAssistantStore((s) => s.isExpanded)
  const setOpen = useAssistantStore((s) => s.setExpanded)
  return (
    <RailTip label="Assistant" rail={rail}>
      <button
        aria-label={rail ? 'Assistant' : undefined}
        aria-pressed={open}
        className={cn(rail ? RAIL_ITEM : ITEM, open ? CURRENT : IDLE)}
        onClick={() => setOpen(!open)}
        type="button"
      >
        <Sparkles className="size-4" />
        {!rail && <span>Assistant</span>}
      </button>
    </RailTip>
  )
}

function Brand({ label, to }: { label: string; to: string }) {
  const { isDarkMode } = useTheme()
  return (
    <Link
      className="text-primary flex flex-1 items-center gap-2 px-1.5 text-base font-semibold"
      to={to}
    >
      <img alt="" className="size-6" src={isDarkMode ? logoDark : logoLight} />
      <span style={{ fontWeight: 800 }}>{label}</span>
    </Link>
  )
}

function CloseDrawer({ onClose }: { onClose: () => void }) {
  return (
    <Button
      aria-label="Close menu"
      className="text-secondary size-8 md:hidden"
      onClick={onClose}
      size="icon"
      variant="ghost"
    >
      <X className="size-4" />
    </Button>
  )
}

function CreateButton({ actions, rail }: { actions: Actions; rail?: boolean }) {
  return (
    <DropdownMenu modal={false}>
      <RailTip label="Create" rail={rail}>
        <DropdownMenuTrigger asChild>
          <Button
            aria-label="Create"
            className={cn(
              'shrink-0',
              rail ? 'text-secondary size-9' : 'border-tertiary size-8',
            )}
            size="icon"
            variant={rail ? 'ghost' : 'outline'}
          >
            <Plus className="size-4" />
          </Button>
        </DropdownMenuTrigger>
      </RailTip>
      <DropdownMenuContent
        align="start"
        className="w-56"
        side={rail ? 'right' : 'bottom'}
      >
        <CreateMenuItems actions={actions} />
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

function Expanded({
  actions,
  onClose,
  onOpen,
  onReplay,
}: {
  actions: Actions
  onClose: () => void
  onOpen: () => void
  onReplay: () => void
}) {
  const { set } = useUiPreferences()
  return (
    <>
      <div className="flex items-center gap-1">
        <Brand label="Imbi" to="/dashboard" />
        <IconTooltip label="Collapse sidebar">
          <Button
            aria-label="Collapse sidebar"
            className="text-secondary hidden size-8 md:inline-flex"
            onClick={() => set({ rail: true })}
            size="icon"
            variant="ghost"
          >
            <PanelLeftClose className="size-4" />
          </Button>
        </IconTooltip>
        <CloseDrawer onClose={onClose} />
      </div>
      <OrgPicker />
      <div className="flex gap-1.5">
        <TopBarSearch actions={actions} onOpen={onOpen} variant="sidebar" />
        <CreateButton actions={actions} />
      </div>
      <div className="-mx-1 flex min-h-0 flex-1 flex-col gap-3.5 overflow-y-auto px-1">
        <HomeItem />
        <Pinned />
        <ZoneGroups />
      </div>
      <div className="border-tertiary flex flex-col gap-px border-t pt-2.5">
        <AssistantButton />
        <SettingsItem />
        <UserRow onReplay={onReplay} />
      </div>
    </>
  )
}

function HomeItem({ rail }: { rail?: boolean }) {
  const { pathname } = useLocation()
  const { selectedOrganization } = useOrganization()
  const { data: waiting } = useWaitingTaskCount(selectedOrganization?.slug)
  const current = pageForPath(pathname)?.id === 'home'
  const badge = waiting ? (
    <span
      className={cn(
        'bg-amber-bg text-amber-text border-amber-border rounded-full border px-1.5 font-mono text-[10px] leading-4 tabular-nums',
        rail && 'absolute top-0.5 right-0.5 px-1',
      )}
    >
      {waiting}
    </span>
  ) : null
  return (
    <RailTip label="Home" rail={rail}>
      <Link
        aria-current={current ? 'page' : undefined}
        aria-label={waiting ? `Home, ${waiting} waiting on you` : 'Home'}
        className={cn(rail ? RAIL_ITEM : ITEM, current ? CURRENT : IDLE)}
        data-tour="home"
        to="/dashboard"
      >
        <House className="size-4 shrink-0" />
        {!rail && <span className="flex-1">Home</span>}
        {badge}
      </Link>
    </RailTip>
  )
}

function OrgPicker() {
  const { organizations, selectedOrganization } = useOrganization()
  if (organizations.length < 2 || !selectedOrganization) return null
  return (
    <DropdownMenu modal={false}>
      <DropdownMenuTrigger asChild>
        <Button
          className="border-tertiary text-primary h-8 w-full justify-start gap-2"
          size="sm"
          variant="outline"
        >
          <OrgIcon
            className="size-4 shrink-0 rounded object-cover"
            org={selectedOrganization}
          />
          <span className="flex-1 truncate text-left">
            {selectedOrganization.name}
          </span>
          <ChevronDown className="size-3 shrink-0" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="w-56">
        <OrgMenuItems />
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

/** The shortcuts, as a list. Edit opens the Customize dialog. */
function Pinned() {
  const shortcuts = useShortcuts()
  const { pathname, search } = useLocation()
  if (!shortcuts) return null
  const here = pathname + search
  return (
    <div className="flex flex-col gap-px">
      <div className="flex h-5 items-center pr-1.5 pl-2.5">
        <span className="text-tertiary flex-1 text-[11px] font-medium tracking-wider uppercase">
          Pinned
        </span>
        <button
          aria-label="Edit pinned pages"
          className="text-tertiary hover:text-primary px-1 text-xs"
          onClick={() => shortcuts.customize(true)}
          type="button"
        >
          Edit
        </button>
      </div>
      {shortcuts.prefs.items.map((s) => (
        <Link
          aria-current={s.href === here ? 'page' : undefined}
          className={cn(ITEM, s.href === here ? CURRENT : IDLE)}
          key={s.id}
          to={s.href}
        >
          <span className={cn('truncate', s.kind === 'project' && 'font-mono')}>
            {s.label}
          </span>
        </Link>
      ))}
    </div>
  )
}

function Rail({
  actions,
  onReplay,
}: {
  actions: Actions
  onReplay: () => void
}) {
  const { set } = useUiPreferences()
  const { isDarkMode } = useTheme()
  return (
    <>
      <IconTooltip label="Home" side="right">
        <Link aria-label="Imbi home" className={RAIL_ITEM} to="/dashboard">
          <img
            alt=""
            className="size-6"
            src={isDarkMode ? logoDark : logoLight}
          />
        </Link>
      </IconTooltip>
      <div className="relative">
        <TopBarSearch actions={actions} variant="rail" />
      </div>
      <CreateButton actions={actions} rail />
      <div className="border-tertiary my-1.5 w-7 border-t" />
      <HomeItem rail />
      <ZoneFlyouts />
      <div className="mt-auto flex flex-col items-center gap-1">
        <AssistantButton rail />
        <SettingsItem rail />
        <IconTooltip label="Expand sidebar" side="right">
          <button
            aria-label="Expand sidebar"
            className={cn(RAIL_ITEM, IDLE)}
            onClick={() => set({ rail: false })}
            type="button"
          >
            <PanelLeftOpen className="size-4" />
          </button>
        </IconTooltip>
        <UserMenu onReplay={onReplay} rail />
      </div>
    </>
  )
}

/** A tooltip to the right of a rail icon; nothing in the full sidebar. */
function RailTip({
  children,
  label,
  rail,
}: {
  children: React.ReactElement
  label: string
  rail?: boolean
}) {
  return rail ? (
    <IconTooltip label={label} side="right">
      {children}
    </IconTooltip>
  ) : (
    children
  )
}

function SettingsItem({ rail }: { rail?: boolean }) {
  return (
    <RailTip label="Settings" rail={rail}>
      <Link
        aria-label={rail ? 'Settings' : undefined}
        className={cn(rail ? RAIL_ITEM : ITEM, IDLE)}
        data-tour="settings"
        to="/settings"
      >
        <Settings className="size-4" />
        {!rail && <span>Settings</span>}
      </Link>
    </RailTip>
  )
}

/** Settings mode: the Settings nav in the place of the main nav. */
function SettingsSidebar({
  actions,
  onClose,
  onOpen,
  onReplay,
}: {
  actions: Actions
  onClose: () => void
  onOpen: () => void
  onReplay: () => void
}) {
  const back = session.getItem(LAST_PAGE_KEY) ?? '/dashboard'
  return (
    <>
      <div className="flex items-center gap-1">
        <Brand label="Settings" to="/settings" />
        <CloseDrawer onClose={onClose} />
      </div>
      {/* Search all of Imbi, so Cmd/Ctrl+K works here too. */}
      <div className="flex">
        <TopBarSearch actions={actions} onOpen={onOpen} variant="sidebar" />
      </div>
      <Link className={cn(ITEM, IDLE, 'text-primary')} to={back}>
        <ArrowLeft className="size-4" />
        <span>Back to Imbi</span>
      </Link>
      <div className="-mx-1 min-h-0 flex-1 overflow-y-auto px-1">
        <SettingsNav />
      </div>
      <div className="border-tertiary border-t pt-2.5">
        <UserRow onReplay={onReplay} />
      </div>
    </>
  )
}

function ThemeButton() {
  const { isDarkMode, toggleTheme } = useTheme()
  const label = isDarkMode ? 'Light mode' : 'Dark mode'
  return (
    <IconTooltip label={label}>
      <Button
        aria-label={label}
        className="text-secondary size-8"
        onClick={toggleTheme}
        size="icon"
        variant="ghost"
      >
        {isDarkMode ? <Sun className="size-4" /> : <Moon className="size-4" />}
      </Button>
    </IconTooltip>
  )
}

/** The user menu; in the full sidebar its trigger shows the name. */
function UserMenu({
  onReplay,
  rail,
}: {
  onReplay: () => void
  rail?: boolean
}) {
  const { user } = useAuth()
  const name = user ? user.display_name || user.username : ''
  return (
    <DropdownMenu modal={false}>
      <DropdownMenuTrigger asChild>
        <button
          aria-label="User menu"
          className={cn(
            'hover:bg-secondary flex items-center gap-2 rounded-md',
            rail ? 'mt-1 p-1' : 'min-w-0 flex-1 px-1.5 py-1 text-left',
          )}
          type="button"
        >
          {user?.email ? (
            <UserIdentity
              displayName={name}
              email={user.email}
              hideName
              linkToProfile={false}
              size="small"
            />
          ) : (
            <User className="size-4" />
          )}
          {!rail && (
            <span className="text-primary truncate text-sm">{name}</span>
          )}
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align={rail ? 'end' : 'start'}
        className="w-56"
        side={rail ? 'right' : 'top'}
      >
        <UserMenuItems onReplay={onReplay} />
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

function UserRow({ onReplay }: { onReplay: () => void }) {
  return (
    <div className="flex items-center gap-1 pt-1">
      <UserMenu onReplay={onReplay} />
      <ThemeButton />
    </div>
  )
}

/** The rail: an icon per zone; a zone with a menu opens a flyout. */
function ZoneFlyouts() {
  const zones = useVisibleZones()
  const { pathname } = useLocation()
  const active = pageForPath(pathname)?.zone
  return (
    <div className="flex flex-col items-center gap-1" data-tour="zones">
      {zones
        .filter(({ zone }) => zone.id !== 'home')
        .map(({ pages, zone }) => {
          const className = cn(RAIL_ITEM, zone.id === active ? CURRENT : IDLE)
          const Icon = zone.icon
          if (!zone.menu) {
            return (
              <IconTooltip key={zone.id} label={zone.label} side="right">
                <Link
                  aria-label={zone.label}
                  className={className}
                  data-tour={`zone-${zone.id}`}
                  to={pages[0].path}
                >
                  <Icon className="size-4" />
                </Link>
              </IconTooltip>
            )
          }
          return (
            <DropdownMenu key={zone.id} modal={false}>
              <IconTooltip label={zone.label} side="right">
                <DropdownMenuTrigger asChild>
                  <button
                    aria-label={zone.label}
                    className={className}
                    data-tour={`zone-${zone.id}`}
                    type="button"
                  >
                    <Icon className="size-4" />
                  </button>
                </DropdownMenuTrigger>
              </IconTooltip>
              <DropdownMenuContent align="start" className="w-72" side="right">
                <div className="text-tertiary px-2.5 pt-1.5 pb-1 text-[11px] font-medium tracking-wider uppercase">
                  {zone.label}
                </div>
                {pages.map((page) => (
                  <PageItem key={page.id} page={page} />
                ))}
                <SoonItems zone={zone.id} />
              </DropdownMenuContent>
            </DropdownMenu>
          )
        })}
    </div>
  )
}

function ZoneGroup({
  children,
  icon: Icon,
  label,
  onToggle,
  open,
  tour,
}: {
  children: ReactNode
  icon: LucideIcon
  label: string
  onToggle: () => void
  open: boolean
  tour: string
}) {
  return (
    <div className="flex flex-col gap-px">
      <button
        aria-expanded={open}
        className={cn(ITEM, 'text-primary hover:bg-secondary font-medium')}
        data-tour={tour}
        onClick={onToggle}
        type="button"
      >
        <Icon className="size-4" />
        <span className="flex-1">{label}</span>
        <ChevronDown
          className={cn(
            'text-tertiary size-3 transition-transform',
            !open && '-rotate-90',
          )}
        />
      </button>
      {open && (
        <div className="border-tertiary ml-4 flex flex-col gap-px border-l pl-2">
          {children}
        </div>
      )}
    </div>
  )
}

/** The full sidebar: each zone a group that opens in place. */
function ZoneGroups() {
  const zones = useVisibleZones()
  const { pathname } = useLocation()
  const { prefs, toggle } = useUiPreferences()
  const page = pageForPath(pathname)
  return (
    <div className="flex flex-col gap-1.5" data-tour="zones">
      {zones
        .filter(({ zone }) => zone.id !== 'home')
        .map(({ pages, zone }) => {
          const Icon: LucideIcon = zone.icon
          if (!zone.menu) {
            const current = page?.zone === zone.id
            return (
              <Link
                aria-current={current ? 'page' : undefined}
                className={cn(ITEM, current ? CURRENT : IDLE)}
                data-tour={`zone-${zone.id}`}
                key={zone.id}
                to={pages[0].path}
              >
                <Icon className="size-4" />
                <span>{zone.label}</span>
              </Link>
            )
          }
          const open = !prefs.closed_groups.includes(zone.id)
          return (
            <ZoneGroup
              icon={Icon}
              key={zone.id}
              label={zone.label}
              onToggle={() => toggle('closed_groups', zone.id, open)}
              open={open}
              tour={`zone-${zone.id}`}
            >
              {pages.map((p) => (
                <Link
                  aria-current={p.id === page?.id ? 'page' : undefined}
                  className={cn(
                    ITEM,
                    'h-7',
                    p.id === page?.id ? CURRENT : IDLE,
                  )}
                  key={p.id}
                  to={p.path}
                >
                  <span className="truncate">{p.label}</span>
                </Link>
              ))}
            </ZoneGroup>
          )
        })}
    </div>
  )
}
