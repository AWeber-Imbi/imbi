import {
  type ComponentProps,
  createContext,
  type KeyboardEvent,
  type ReactNode,
  use,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react'

import {
  defaultRangeExtractor,
  observeElementRect,
  useVirtualizer,
  type VirtualItem,
} from '@tanstack/react-virtual'
import { ImageIcon, Loader2, Pencil, X } from 'lucide-react'

import { apiUrl } from '@/api/client'
import { getUploadUrl, uploadPath } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command'
import { EntityIcon } from '@/components/ui/entity-icon'
import {
  ImageUpload,
  type ImageUploadProps,
} from '@/components/ui/image-upload'
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover'
import { Separator } from '@/components/ui/separator'
import { useOptionalOrganization } from '@/contexts/OrganizationContext'
import type { IconEntry, IconSetMeta } from '@/lib/icon-registry'
import {
  getIcon,
  iconRegistry,
  isUploadPath,
  useIconRegistryVersion,
} from '@/lib/icons'
import { cn } from '@/lib/utils'

const COLUMNS = 8
const ROW_HEIGHT = 48
const HEADER_HEIGHT = 32
const VIEW_HEIGHT = 288

interface Group {
  count: number
  end: number
  header: number
  set: string
}

interface IconPickerActions {
  change: (value: string) => void
  /** Changes the value and closes the popover. */
  choose: (value: string) => void
  setError: (message: string) => void
  setOpen: (open: boolean) => void
  setUploading: (uploading: boolean) => void
}

interface IconPickerContextValue {
  actions: IconPickerActions
  meta: IconPickerMeta
  state: IconPickerState
}

interface IconPickerMeta {
  maxSizeKB: number
}

interface IconPickerProviderProps extends PickerProps {
  /** The parent is saving the value. */
  busy?: boolean
  children: ReactNode
}

interface IconPickerState {
  error: string
  open: boolean
  pending: boolean
  value: string
}

interface Option {
  icon: IconEntry
  name: string
  set: string
}

interface PickerProps {
  maxSizeKB?: number
  onChange: (value: string) => void
  value?: string
}

type Row =
  | { group: number; kind: 'header' }
  | { group: number; kind: 'icons'; options: Option[]; start: number }

const IconPickerContext = createContext<IconPickerContextValue | null>(null)

/** A round preview tile that uploads an image; it never offers icons. */
export function AvatarPicker({
  busy,
  fallback,
  maxSizeKB = 256,
  ...props
}: PickerProps & { busy?: boolean; fallback?: ReactNode }) {
  return (
    <IconPickerProvider busy={busy} maxSizeKB={maxSizeKB} {...props}>
      <IconPickerUpload asChild toValue={getUploadUrl}>
        <IconPickerTile
          action="Upload an avatar"
          className="rounded-full"
          fallback={fallback}
          label="Avatar"
        />
      </IconPickerUpload>
      <IconPickerCaption
        empty="No avatar"
        hint={`PNG, JPG or SVG, up to ${maxSizeKB} KB`}
      />
      <IconPickerRemove label="Remove avatar" />
    </IconPickerProvider>
  )
}

export function IconPicker({
  fallback,
  ...props
}: PickerProps & { fallback?: ReactNode }) {
  return (
    <IconPickerProvider {...props}>
      <IconPickerPopover>
        <IconPickerTile
          action="Choose an icon"
          fallback={fallback}
          label="Icon"
        />
      </IconPickerPopover>
      <IconPickerCaption empty="No icon" />
      <IconPickerRemove />
    </IconPickerProvider>
  )
}

export function IconPickerCaption({
  empty,
  hint,
}: {
  empty: string
  hint?: string
}) {
  const { state } = useIconPicker()
  const selected = useSelected()
  return (
    <div className="ml-3 flex min-w-0 flex-col">
      <span
        className={cn(
          'truncate text-sm',
          selected ? 'text-primary' : 'text-tertiary',
        )}
      >
        {selected ? selected.name : empty}
      </span>
      {state.error && !state.open ? (
        <span className="text-danger text-xs" role="alert">
          {state.error}
        </span>
      ) : (
        <span className="text-tertiary truncate text-xs">
          {hint ??
            (selected
              ? selected.set
              : 'Click the preview to choose an icon or upload an image')}
        </span>
      )}
    </div>
  )
}

export function IconPickerPopover({ children }: { children: ReactNode }) {
  const { actions, state } = useIconPicker()
  return (
    <Popover onOpenChange={actions.setOpen} open={state.open}>
      <PopoverTrigger asChild>{children}</PopoverTrigger>
      <PopoverContent align="start" className="w-[26rem] p-0">
        <IconBrowser />
      </PopoverContent>
    </Popover>
  )
}

export function IconPickerProvider({
  busy = false,
  children,
  maxSizeKB = 500,
  onChange,
  value = '',
}: IconPickerProviderProps) {
  const [open, setOpen] = useState(false)
  const [error, setError] = useState('')
  const [uploading, setUploading] = useState(false)

  const context: IconPickerContextValue = {
    actions: {
      change: onChange,
      choose: (next) => {
        onChange(next)
        setOpen(false)
      },
      setError,
      setOpen: (next) => {
        setOpen(next)
        setError('')
      },
      setUploading,
    },
    meta: { maxSizeKB },
    state: { error, open, pending: uploading || busy, value },
  }

  return (
    <IconPickerContext value={context}>
      <div className="flex min-w-0 flex-1 items-center gap-1">{children}</div>
    </IconPickerContext>
  )
}

export function IconPickerRemove({ label }: { label?: string }) {
  const { actions, state } = useIconPicker()
  if (!state.value) return null
  return (
    <Button
      aria-label={
        label ?? (isUpload(state.value) ? 'Remove image' : 'Remove icon')
      }
      disabled={state.pending}
      onClick={() => actions.change('')}
      size="icon"
      type="button"
      variant="ghost"
    >
      <X />
    </Button>
  )
}

export function IconPickerTile({
  action,
  className,
  fallback,
  label,
  ...props
}: ComponentProps<'button'> & {
  /** What clicking an empty tile does, such as "Choose an icon". */
  action: string
  fallback?: ReactNode
  /** What the tile holds, such as "Icon" or "Avatar". */
  label: string
}) {
  const { state } = useIconPicker()
  const selected = useSelected()
  return (
    <button
      aria-label={
        selected
          ? `${label} preview: ${selected.name}. Change ${label.toLowerCase()}`
          : `${label} preview: none. ${action}`
      }
      className={cn(
        'group border-border bg-secondary text-primary hover:border-ring focus-visible:ring-ring relative flex size-16 shrink-0 items-center justify-center overflow-hidden rounded-xl border transition-colors focus-visible:ring-2 focus-visible:outline-none disabled:cursor-wait',
        className,
      )}
      type="button"
      {...props}
      disabled={state.pending || props.disabled}
    >
      {state.value && isUpload(state.value) ? (
        <img
          alt=""
          className="size-full object-cover"
          src={isUploadPath(state.value) ? apiUrl(state.value) : state.value}
        />
      ) : state.value ? (
        <EntityIcon className="size-8" icon={state.value} />
      ) : (
        <span className="text-tertiary flex items-center justify-center text-sm font-medium [&_svg]:size-8">
          {fallback ?? <ImageIcon />}
        </span>
      )}
      {state.pending ? (
        <span className="bg-background/70 absolute inset-0 flex items-center justify-center">
          <Loader2 className="size-5 animate-spin" />
        </span>
      ) : (
        <span className="bg-background/80 text-primary absolute inset-x-0 bottom-0 flex h-5 items-center justify-center opacity-0 transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100">
          <Pencil className="size-3" />
        </span>
      )}
    </button>
  )
}

export function IconPickerUpload({
  toValue = uploadPath,
  ...props
}: Omit<
  ImageUploadProps,
  'maxSizeKB' | 'onError' | 'onPendingChange' | 'onUpload'
> & {
  toValue?: (orgSlug: string, id: string) => string
}) {
  const { actions, meta } = useIconPicker()
  const orgSlug = useOptionalOrganization()?.selectedOrganization?.slug ?? ''
  return (
    <ImageUpload
      maxSizeKB={meta.maxSizeKB}
      onError={actions.setError}
      onPendingChange={actions.setUploading}
      onUpload={(id) => actions.choose(toValue(orgSlug, id))}
      {...props}
    />
  )
}

export function useIconPicker(): IconPickerContextValue {
  const context = use(IconPickerContext)
  if (!context) {
    throw new Error('IconPicker parts must be inside IconPickerProvider')
  }
  return context
}

function IconBrowser() {
  const {
    actions,
    state: { error, value },
  } = useIconPicker()
  const [query, setQuery] = useState('')
  const [cursor, setCursor] = useState(0)
  const [scrollRequest, setScrollRequest] = useState(0)
  const scroller = useRef<HTMLDivElement>(null)
  const centered = useRef(false)

  const version = useIconRegistryVersion()
  const metas = useMemo(
    () => ordered(iconRegistry.getSetMetas()),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [version],
  )
  const sets = useMemo(
    () =>
      metas.flatMap((meta) => {
        const options = (
          iconRegistry.getLoadedSet(meta.id)?.icons ?? []
        ).flatMap((icon) =>
          iconRegistry.resolve(icon.value)
            ? [{ icon, name: readable(icon.label), set: meta.label }]
            : [],
        )
        return options.length ? [{ options, set: meta.label }] : []
      }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [metas, version],
  )
  const [failed, setFailed] = useState<ReadonlySet<string>>(new Set())
  const unloaded = metas.filter((meta) => !iconRegistry.isLoaded(meta.id))
  const loading = unloaded.some((meta) => !failed.has(meta.id))
  const failures = unloaded.filter((meta) => failed.has(meta.id)).length

  useEffect(() => {
    for (const meta of metas) {
      if (!iconRegistry.isLoaded(meta.id)) {
        iconRegistry
          .loadSet(meta.id)
          .catch(() => setFailed((prev) => new Set(prev).add(meta.id)))
      }
    }
  }, [metas])

  const { groups, indexOf, matches, rowOf, rows, starts } = useMemo(
    () => layout(sets, query.trim().toLowerCase()),
    [sets, query],
  )

  const cursorRow = rowOf[cursor] ?? -1
  const getItemKey = useCallback(
    (index: number) => {
      const row = rows[index]
      return row.kind === 'header' ? `set:${row.group}` : row.start
    },
    [rows],
  )
  const virtualizer = useVirtualizer({
    count: rows.length,
    estimateSize: (index) =>
      rows[index].kind === 'header' ? HEADER_HEIGHT : ROW_HEIGHT,
    getItemKey,
    getScrollElement: () => scroller.current,
    initialRect: { height: VIEW_HEIGHT, width: 0 },
    observeElementRect: (instance, cb) =>
      observeElementRect(instance, (rect) =>
        cb(rect.height ? rect : { ...rect, height: VIEW_HEIGHT }),
      ),
    overscan: 4,
    rangeExtractor: (range) => {
      const shown = new Set(defaultRangeExtractor(range))
      if (cursorRow >= 0 && cursorRow < range.count) shown.add(cursorRow)
      return [...shown].sort((a, b) => a - b)
    },
    scrollPaddingStart: HEADER_HEIGHT,
  })

  useEffect(() => {
    if (centered.current || !value) return
    const at = indexOf.get(value)
    if (at === undefined) return
    centered.current = true
    setCursor(at)
    virtualizer.scrollToIndex(rowOf[at], { align: 'center' })
  }, [indexOf, rowOf, value, virtualizer])

  useEffect(() => {
    if (scrollRequest && rowOf[cursor] !== undefined) {
      virtualizer.scrollToIndex(rowOf[cursor], { align: 'auto' })
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scrollRequest])

  const moveTo = (index: number) => {
    setCursor(Math.min(Math.max(index, 0), matches.length - 1))
    setScrollRequest((n) => n + 1)
  }

  const moveRows = (delta: number) => {
    const from = rowOf[cursor]
    const row = rows[from]
    if (row?.kind !== 'icons') return
    const step = Math.sign(delta)
    let target = row
    let left = Math.abs(delta)
    for (
      let i = from + step;
      left > 0 && i >= 0 && i < rows.length;
      i += step
    ) {
      const next = rows[i]
      if (next.kind === 'icons') {
        target = next
        left--
      }
    }
    moveTo(
      target.start + Math.min(cursor - row.start, target.options.length - 1),
    )
  }

  const onGridKey = (e: KeyboardEvent<HTMLDivElement>) => {
    if (!matches.length) return
    if (e.key === 'Home') moveTo(0)
    else if (e.key === 'End') moveTo(matches.length - 1)
    else if (e.key === 'ArrowLeft') moveTo(cursor - 1)
    else if (e.key === 'ArrowRight') moveTo(cursor + 1)
    else if (e.key === 'ArrowDown') moveRows(1)
    else if (e.key === 'ArrowUp') moveRows(-1)
    else if (e.key === 'PageDown') moveRows(5)
    else if (e.key === 'PageUp') moveRows(-5)
    else return
    e.preventDefault()
  }

  const current = matches[cursor]

  const shownGroups = new Map<number, VirtualItem[]>()
  for (const item of virtualizer.getVirtualItems()) {
    const row = rows[item.index]
    const list = shownGroups.get(row.group) ?? []
    if (row.kind === 'icons') list.push(item)
    shownGroups.set(row.group, list)
  }

  return (
    <Command
      label="Search icons"
      onKeyDown={onGridKey}
      onValueChange={(next) => {
        const at = indexOf.get(next)
        if (at !== undefined) setCursor(at)
      }}
      shouldFilter={false}
      value={current?.icon.value ?? ''}
    >
      <div className="flex h-11 items-center gap-1 border-b pr-1.5 [&_[cmdk-input-wrapper]]:min-w-0 [&_[cmdk-input-wrapper]]:flex-1 [&_[cmdk-input-wrapper]]:border-0 [&_[cmdk-input]]:h-11">
        <CommandInput
          onKeyDown={(e) => {
            if (query && (e.key === 'Home' || e.key === 'End')) {
              e.stopPropagation()
            }
          }}
          onValueChange={(next) => {
            setQuery(next)
            setCursor(0)
            virtualizer.scrollToOffset(0)
          }}
          placeholder="Search every icon set"
          value={query}
        />
        <Separator className="h-5" orientation="vertical" />
        <IconPickerUpload
          className="text-secondary hover:text-primary"
          size="sm"
          variant="ghost"
        />
      </div>
      {error && (
        <p className="text-danger px-3 pt-2 text-xs" role="alert">
          {error}
        </p>
      )}
      <CommandList
        aria-label="Icons"
        className="h-72 max-h-none overscroll-contain px-2 pb-2"
        ref={scroller}
      >
        <CommandEmpty>
          {loading
            ? 'Loading icons…'
            : sets.length
              ? `No icons match “${query.trim()}”.`
              : 'The icons did not load. Reopen the picker to try again.'}
        </CommandEmpty>
        <div
          className="relative"
          style={{ height: virtualizer.getTotalSize() }}
        >
          {[...shownGroups].map(([index, items]) => {
            const group = groups[index]
            const top = starts[group.header]
            return (
              <CommandGroup
                className="[&_[cmdk-group-heading]]:bg-popover absolute inset-x-0 overflow-visible p-0 [&_[cmdk-group-heading]]:sticky [&_[cmdk-group-heading]]:top-0 [&_[cmdk-group-heading]]:z-10 [&_[cmdk-group-heading]]:flex [&_[cmdk-group-heading]]:h-8 [&_[cmdk-group-heading]]:items-center [&_[cmdk-group-heading]]:justify-between [&_[cmdk-group-heading]]:px-1 [&_[cmdk-group-heading]]:py-0"
                heading={
                  <>
                    <span>{group.set}</span>
                    <span className="font-mono font-normal tabular-nums">
                      {group.count.toLocaleString()}
                    </span>
                  </>
                }
                key={group.set}
                style={{ height: starts[group.end] + ROW_HEIGHT - top, top }}
              >
                {items.map((item) => {
                  const row = rows[item.index]
                  if (row.kind !== 'icons') return null
                  return (
                    <div
                      className="absolute inset-x-0 grid grid-cols-8 gap-1"
                      key={item.key}
                      style={{ height: ROW_HEIGHT, top: item.start - top }}
                    >
                      {row.options.map((option, column) => {
                        const Icon = getIcon(option.icon.value, null)
                        const label = `${option.name} (${option.set})`
                        return (
                          <CommandItem
                            aria-label={label}
                            className={cn(
                              'text-secondary h-11 justify-center rounded-md p-0 [&_svg]:size-5',
                              value === option.icon.value &&
                                'bg-amber-bg text-amber-text ring-action ring-1',
                            )}
                            data-icon-index={row.start + column}
                            key={option.icon.value}
                            onSelect={() => actions.choose(option.icon.value)}
                            title={label}
                            value={option.icon.value}
                          >
                            {Icon && <Icon />}
                          </CommandItem>
                        )
                      })}
                    </div>
                  )
                })}
              </CommandGroup>
            )
          })}
        </div>
      </CommandList>
      <div className="text-tertiary flex h-9 items-center gap-3 border-t px-3 text-xs">
        <span className="text-primary min-w-0 flex-1 truncate font-medium">
          {current?.name}
        </span>
        <span className="shrink-0 font-mono tabular-nums">
          {matches.length.toLocaleString()} icons
          {loading && sets.length > 0 ? ', loading more' : ''}
          {failures > 0
            ? `, ${failures} ${failures === 1 ? 'set' : 'sets'} did not load`
            : ''}
        </span>
      </div>
    </Command>
  )
}

function isUpload(value: string): boolean {
  return /^(\/|https?:)/.test(value)
}

function labelOf(value: string): { name: string; set: string } {
  if (isUpload(value)) return { name: 'Uploaded image', set: '' }
  for (const meta of iconRegistry.getSetMetas()) {
    const entry = iconRegistry
      .getLoadedSet(meta.id)
      ?.icons.find((i) => i.value === value)
    if (entry) return { name: readable(entry.label), set: meta.label }
  }
  return { name: readable(value), set: '' }
}

/**
 * The rows of the grid: a heading per icon set, then its matching icons
 * eight to a row, best match first. `rowOf` maps each icon to its row and
 * `starts` gives each row's offset from the top.
 */
function layout(sets: { options: Option[]; set: string }[], q: string) {
  const rows: Row[] = []
  const groups: Group[] = []
  const matches: Option[] = []
  const rowOf: number[] = []
  const starts: number[] = []
  let offset = 0
  const push = (row: Row, size: number) => {
    starts.push(offset)
    offset += size
    rows.push(row)
  }
  for (const set of sets) {
    const found = q
      ? set.options
          .map((option) => ({ option, rank: rank(option, q) }))
          .filter((m) => m.rank < 4)
          .sort((a, b) => a.rank - b.rank)
          .map((m) => m.option)
      : set.options
    if (!found.length) continue
    const group = groups.length
    const header = rows.length
    push({ group, kind: 'header' }, HEADER_HEIGHT)
    for (let i = 0; i < found.length; i += COLUMNS) {
      const options = found.slice(i, i + COLUMNS)
      for (let n = 0; n < options.length; n++) rowOf.push(rows.length)
      push({ group, kind: 'icons', options, start: matches.length }, ROW_HEIGHT)
      matches.push(...options)
    }
    groups.push({
      count: found.length,
      end: rows.length - 1,
      header,
      set: set.set,
    })
  }
  const indexOf = new Map(matches.map((m, i) => [m.icon.value, i]))
  return { groups, indexOf, matches, rowOf, rows, starts }
}

function ordered(metas: IconSetMeta[]): IconSetMeta[] {
  return [...metas].sort(
    (a, b) => Number(b.id === 'lucide') - Number(a.id === 'lucide'),
  )
}

/**
 * How well an icon matches a search: 0 for the whole name, 1 for the
 * start of the name, 2 for the start of a word, 3 for anywhere, and 4
 * for no match.
 */
function rank(option: Option, q: string): number {
  const name = option.name.toLowerCase()
  if (name === q) return 0
  const words = [...name.split(' '), ...(option.icon.keywords ?? [])].map((w) =>
    w.toLowerCase(),
  )
  if (name.startsWith(q) || words.includes(q)) return 1
  if (words.some((w) => w.startsWith(q))) return 2
  if (name.includes(q) || option.icon.value.includes(q.replace(/\s+/g, '-')))
    return 3
  return 4
}

/** `BotMessageSquare` and `bot-message-square` read "Bot message square". */
function readable(label: string): string {
  const words = label
    .replace(/([a-z0-9])([A-Z])/g, '$1 $2')
    .replace(/[-_]+/g, ' ')
    .trim()
    .toLowerCase()
  return words.charAt(0).toUpperCase() + words.slice(1)
}

function useSelected(): null | { name: string; set: string } {
  const { state } = useIconPicker()
  useIconRegistryVersion()
  useEffect(() => {
    if (state.value && !isUpload(state.value)) {
      iconRegistry.loadSetFor(state.value).catch(() => undefined)
    }
  }, [state.value])
  return state.value ? labelOf(state.value) : null
}
