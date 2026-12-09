import { type FormEvent, useLayoutEffect, useRef, useState } from 'react'

import { Link } from 'react-router-dom'

import { ChevronsRight, SlidersHorizontal } from 'lucide-react'

import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { Input } from '@/components/ui/input'
import { Separator } from '@/components/ui/separator'
import { IconTooltip } from '@/components/ui/tooltip'
import { fitCount, type Shortcut } from '@/lib/shortcuts'
import { cn } from '@/lib/utils'

import { CustomizeShortcuts } from './CustomizeShortcuts'
import { type Shortcuts, useShortcuts } from './ShortcutsContext'
import { ShortcutTile } from './ShortcutTile'

/**
 * The personal shortcut bar under the top bar. Hidden, or with nothing
 * pinned, only the Customize button shows, below the top bar's right.
 */
export function ShortcutBar() {
  const shortcuts = useShortcuts()
  if (!shortcuts) return null
  const { prefs } = shortcuts
  return (
    <>
      {prefs.visible && prefs.items.length > 0 ? (
        <Bar shortcuts={shortcuts} />
      ) : (
        <div className="absolute top-[4.5rem] right-6 z-40">
          <CustomizeButton
            label="Set up shortcut bar"
            onClick={() => shortcuts.customize(true)}
          />
        </div>
      )}
      <CustomizeShortcuts />
    </>
  )
}

// fallow-ignore-next-line complexity
function Bar({ shortcuts }: { shortcuts: Shortcuts }) {
  const { prefs } = shortcuts
  const iconOnly = prefs.mode === 'icon'
  const rowRef = useRef<HTMLDivElement>(null)
  const measureRef = useRef<HTMLDivElement>(null)
  const [fit, setFit] = useState(prefs.items.length)
  const [menuFor, setMenuFor] = useState<null | string>(null)
  const [renaming, setRenaming] = useState<null | Shortcut>(null)

  // The page content starts under the bar while it shows.
  useLayoutEffect(() => {
    const root = document.documentElement.style
    root.setProperty('--app-top', 'calc(4rem + 2.5rem)')
    return () => {
      root.removeProperty('--app-top')
    }
  }, [])

  useLayoutEffect(() => {
    const row = rowRef.current
    const copy = measureRef.current
    if (!row || !copy) return
    let live = true
    const measure = () => {
      if (!live) return
      const widths = [
        ...copy.querySelectorAll<HTMLElement>('[data-measure]'),
      ].map((el) => el.offsetWidth)
      setFit(fitCount(widths, row.clientWidth))
    }
    measure()
    // The copy grows when the web font replaces the fallback font.
    const observer = new ResizeObserver(measure)
    observer.observe(row)
    observer.observe(copy)
    void document.fonts?.ready.then(measure)
    return () => {
      live = false
      observer.disconnect()
    }
  }, [prefs.items, iconOnly])

  const shown = prefs.items.slice(0, fit)
  const rest = prefs.items.slice(fit)

  return (
    <nav
      aria-label="Shortcuts"
      className="border-tertiary bg-primary fixed inset-x-0 top-16 z-40 flex h-10 items-center border-b pr-4 pl-3.5"
    >
      <div
        className="relative flex min-w-0 flex-1 items-center gap-0.5 overflow-hidden"
        ref={rowRef}
      >
        {/* An invisible copy of every shortcut, to measure what fits. */}
        <div
          aria-hidden
          className="pointer-events-none invisible absolute top-0 left-0 flex gap-0.5"
          inert
          ref={measureRef}
        >
          {prefs.items.map((s) => (
            <span
              className={cn(itemClass(iconOnly), 'inline-flex items-center')}
              data-measure
              key={s.id}
            >
              <ShortcutTile shortcut={s} />
              {!iconOnly && <span>{s.label}</span>}
            </span>
          ))}
        </div>
        {shown.map((s, i) => (
          <span
            className="relative"
            key={s.id}
            onContextMenu={(e) => {
              e.preventDefault()
              setMenuFor(s.id)
            }}
          >
            <ShortcutLink iconOnly={iconOnly} shortcut={s} />
            {menuFor === s.id && (
              <ItemMenu
                first={i === 0}
                last={i === prefs.items.length - 1}
                onClose={() => setMenuFor(null)}
                onRename={() => setRenaming(s)}
                shortcut={s}
                shortcuts={shortcuts}
              />
            )}
          </span>
        ))}
        {rest.length > 0 && (
          <DropdownMenu modal={false}>
            <DropdownMenuTrigger asChild>
              <Button
                aria-label={`${rest.length} more shortcuts`}
                className="text-secondary h-[30px] shrink-0 gap-1 px-2 text-[13px] [&_svg]:size-3.5"
                variant="ghost"
              >
                <ChevronsRight />
                {rest.length} more
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start" className="w-56">
              {rest.map((s) => (
                <DropdownMenuItem asChild key={s.id}>
                  <ShortcutAnchor className="gap-2" shortcut={s}>
                    <ShortcutTile shortcut={s} />
                    <span className="truncate">{s.label}</span>
                  </ShortcutAnchor>
                </DropdownMenuItem>
              ))}
            </DropdownMenuContent>
          </DropdownMenu>
        )}
      </div>
      <Separator className="ml-auto h-[18px]" orientation="vertical" />
      <span className="ml-1.5">
        <CustomizeButton
          label="Customize shortcut bar"
          onClick={() => shortcuts.customize(true)}
        />
      </span>
      <RenameDialog
        onClose={() => setRenaming(null)}
        onSave={(label) => renaming && shortcuts.rename(renaming.id, label)}
        shortcut={renaming}
      />
    </nav>
  )
}

function CustomizeButton({
  label,
  onClick,
}: {
  label: string
  onClick: () => void
}) {
  return (
    <IconTooltip label={label}>
      <Button
        aria-label={label}
        className="text-secondary size-[30px]"
        data-tour="customize"
        onClick={onClick}
        size="icon"
        variant="ghost"
      >
        <SlidersHorizontal />
      </Button>
    </IconTooltip>
  )
}

/**
 * The right-click menu of a shortcut. It anchors to an empty trigger
 * under the shortcut, so a left click still follows the link.
 */
function ItemMenu({
  first,
  last,
  onClose,
  onRename,
  shortcut,
  shortcuts,
}: {
  first: boolean
  last: boolean
  onClose: () => void
  onRename: () => void
  shortcut: Shortcut
  shortcuts: Shortcuts
}) {
  return (
    <DropdownMenu modal={false} onOpenChange={(o) => !o && onClose()} open>
      <DropdownMenuTrigger asChild>
        <span aria-hidden className="absolute bottom-0 left-0 size-0" />
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="start"
        aria-label={`${shortcut.label} shortcut`}
        className="w-56"
      >
        <DropdownMenuItem
          onSelect={() =>
            window.open(shortcut.href, '_blank', 'noopener,noreferrer')
          }
        >
          Open in new tab
        </DropdownMenuItem>
        <DropdownMenuItem onSelect={onRename}>Rename…</DropdownMenuItem>
        <DropdownMenuItem
          disabled={first}
          onSelect={() => shortcuts.shift(shortcut.id, -1)}
        >
          Move left
        </DropdownMenuItem>
        <DropdownMenuItem
          disabled={last}
          onSelect={() => shortcuts.shift(shortcut.id, 1)}
        >
          Move right
        </DropdownMenuItem>
        <DropdownMenuSeparator />
        <DropdownMenuItem
          className="text-danger"
          onSelect={() => shortcuts.unpin(shortcut.id)}
        >
          Unpin
        </DropdownMenuItem>
        <DropdownMenuItem onSelect={() => shortcuts.customize(true)}>
          Customize shortcut bar…
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

function RenameDialog({
  onClose,
  onSave,
  shortcut,
}: {
  onClose: () => void
  onSave: (label: string) => void
  shortcut: null | Shortcut
}) {
  return (
    <Dialog onOpenChange={(open) => !open && onClose()} open={!!shortcut}>
      <DialogContent className="max-w-sm">
        {shortcut && (
          <RenameForm
            key={shortcut.id}
            label={shortcut.label}
            onSave={(label) => {
              onSave(label)
              onClose()
            }}
          />
        )}
      </DialogContent>
    </Dialog>
  )
}

function RenameForm({
  label,
  onSave,
}: {
  label: string
  onSave: (label: string) => void
}) {
  const [value, setValue] = useState(label)
  const submit = (e: FormEvent) => {
    e.preventDefault()
    if (value.trim()) onSave(value.trim())
  }
  return (
    <form className="space-y-4" onSubmit={submit}>
      <DialogHeader>
        <DialogTitle>Rename shortcut</DialogTitle>
      </DialogHeader>
      <Input
        aria-label="Shortcut name"
        autoFocus
        onChange={(e) => setValue(e.target.value)}
        value={value}
      />
      <DialogFooter>
        <Button disabled={!value.trim()} type="submit">
          Save
        </Button>
      </DialogFooter>
    </form>
  )
}

/** The router link of a shortcut. */
function ShortcutAnchor({
  children,
  className,
  shortcut,
  ...props
}: React.HTMLAttributes<HTMLAnchorElement> & {
  children: React.ReactNode
  className?: string
  shortcut: Shortcut
}) {
  return (
    <Link className={className} to={shortcut.href} {...props}>
      {children}
    </Link>
  )
}

function ShortcutLink({
  iconOnly,
  shortcut,
}: {
  iconOnly: boolean
  shortcut: Shortcut
}) {
  const link = (
    <Button asChild className={itemClass(iconOnly)} variant="ghost">
      <ShortcutAnchor
        aria-label={iconOnly ? shortcut.label : undefined}
        shortcut={shortcut}
      >
        <ShortcutTile shortcut={shortcut} />
        {!iconOnly && <span className="truncate">{shortcut.label}</span>}
      </ShortcutAnchor>
    </Button>
  )
  return iconOnly ? (
    <IconTooltip label={shortcut.label}>{link}</IconTooltip>
  ) : (
    link
  )
}

const itemClass = (iconOnly: boolean) =>
  cn(
    'h-[30px] shrink-0 gap-[7px] rounded-md text-[13px] font-medium whitespace-nowrap text-primary',
    iconOnly ? 'w-8 px-0' : 'pr-2.5 pl-1.5',
  )
