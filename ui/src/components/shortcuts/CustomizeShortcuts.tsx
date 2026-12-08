import { type FormEvent, useState } from 'react'

import {
  closestCenter,
  DndContext,
  type DragEndEvent,
  KeyboardSensor,
  PointerSensor,
  useSensor,
  useSensors,
} from '@dnd-kit/core'
import {
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'
import { useQuery } from '@tanstack/react-query'
import { Check, ChevronUp, GripVertical, Plus, Search, X } from 'lucide-react'

import { getProjectsSlim } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { Switch } from '@/components/ui/switch'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useNavAccess } from '@/hooks/useNavAccess'
import { canSee, PAGES, ZONES } from '@/lib/nav'
import { projectPath } from '@/lib/project-path'
import { queryKeys } from '@/lib/queryKeys'
import {
  externalUrl,
  KIND_LABEL,
  MAX_SHORTCUTS,
  type Shortcut,
  type ShortcutKind,
} from '@/lib/shortcuts'
import { cn } from '@/lib/utils'

import { type Shortcuts, useShortcuts } from './ShortcutsContext'
import { ShortcutTile } from './ShortcutTile'

interface Candidate {
  context: string
  href: string
  kind: ShortcutKind
  label: string
}

type Tab = 'all' | 'link' | 'page' | 'project'

const RESULT_LIMIT = 8

/** The Customize dialog: show, display, add, reorder and remove. */
export function CustomizeShortcuts() {
  const shortcuts = useShortcuts()
  if (!shortcuts) return null
  return (
    <Dialog onOpenChange={shortcuts.customize} open={shortcuts.customizing}>
      <DialogContent className="max-h-[90vh] max-w-[940px] gap-0 overflow-y-auto p-0">
        <DialogHeader className="border-tertiary border-b px-6 py-5">
          <DialogTitle>Customize shortcut bar</DialogTitle>
          <DialogDescription>
            Pin pages, projects, saved views and links. Changes apply to the bar
            as you make them. Only you see your shortcuts, in this browser.
          </DialogDescription>
        </DialogHeader>
        <Controls shortcuts={shortcuts} />
        <div className="flex min-h-0">
          <AddShortcuts shortcuts={shortcuts} />
          <YourShortcuts shortcuts={shortcuts} />
        </div>
        <div className="border-tertiary flex items-center gap-2 border-t px-6 py-3.5">
          <Button onClick={shortcuts.reset} size="sm" variant="ghost">
            Reset to defaults
          </Button>
          <DialogClose asChild>
            <Button className="ml-auto" size="sm">
              Done
            </Button>
          </DialogClose>
        </div>
      </DialogContent>
    </Dialog>
  )
}

function AddLink({
  disabled,
  onAdd,
}: {
  disabled: boolean
  onAdd: Shortcuts['pin']
}) {
  const [name, setName] = useState('')
  const [url, setUrl] = useState('')
  const [error, setError] = useState('')
  const submit = (e: FormEvent) => {
    e.preventDefault()
    const href = externalUrl(url)
    if (!href) {
      setError('Enter a full http:// or https:// URL.')
      return
    }
    onAdd({ href, kind: 'link', label: name.trim() || new URL(href).host })
    setName('')
    setUrl('')
    setError('')
  }
  return (
    <form
      className="border-secondary flex flex-col gap-2 rounded-lg border border-dashed p-3"
      onSubmit={submit}
    >
      <span className="text-xs font-semibold">Add an external link</span>
      <div className="flex gap-2">
        <Input
          aria-label="Link name"
          className="h-8 w-32 text-[13px]"
          onChange={(e) => setName(e.target.value)}
          placeholder="Name"
          value={name}
        />
        <Input
          aria-invalid={!!error}
          aria-label="URL"
          className="h-8 min-w-0 flex-1 text-[13px]"
          onChange={(e) => {
            setUrl(e.target.value)
            setError('')
          }}
          placeholder="https://"
          value={url}
        />
        <Button
          className="h-8"
          disabled={disabled || !url.trim()}
          size="sm"
          type="submit"
          variant="outline"
        >
          Add
        </Button>
      </div>
      {error && (
        <p className="text-danger text-xs" role="alert">
          {error}
        </p>
      )}
    </form>
  )
}

// fallow-ignore-next-line complexity
function AddShortcuts({ shortcuts }: { shortcuts: Shortcuts }) {
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  const access = useNavAccess()
  const [search, setSearch] = useState('')
  const [tab, setTab] = useState<Tab>('all')
  const projects = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => getProjectsSlim(orgSlug, signal),
    queryKey: queryKeys.projectsSlim(orgSlug),
  })
  const zoneLabel = (id: string) => ZONES.find((z) => z.id === id)?.label
  const candidates: Candidate[] = [
    ...PAGES.filter((p) => canSee(p.gate, access)).map((p) => ({
      context: `${zoneLabel(p.zone)} › ${p.label}`,
      href: p.path,
      kind: 'page' as const,
      label: p.label,
    })),
    ...(projects.data ?? [])
      .filter((p) => !p.archived)
      .map((p) => ({
        context: `Project · ${p.team.name}`,
        href: projectPath(p),
        kind: 'project' as const,
        label: p.name,
      })),
    // Links have no catalog: the ones pinned are the ones to find.
    ...shortcuts.prefs.items
      .filter((s) => s.kind === 'link')
      .map((s) => ({
        context: s.href,
        href: s.href,
        kind: s.kind,
        label: s.label,
      })),
  ]
  const q = search.trim().toLowerCase()
  const results = candidates
    .filter(
      (c) =>
        (tab === 'all' || c.kind === tab) &&
        (!q || `${c.label} ${c.context}`.toLowerCase().includes(q)),
    )
    .slice(0, RESULT_LIMIT)
  const full = shortcuts.prefs.items.length >= MAX_SHORTCUTS
  return (
    <div className="border-tertiary flex min-w-0 flex-1 flex-col gap-3 border-r px-6 py-4">
      <Heading>Add shortcuts</Heading>
      <div className="relative">
        <Search className="text-tertiary absolute top-1/2 left-3 size-4 -translate-y-1/2" />
        <Input
          aria-label="Search pages, projects and links"
          className="pl-9"
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Search pages, projects and links"
          value={search}
        />
      </div>
      <Tabs onValueChange={(v) => setTab(v as Tab)} value={tab}>
        <TabsList>
          <TabsTrigger value="all">All</TabsTrigger>
          <TabsTrigger value="page">Pages</TabsTrigger>
          <TabsTrigger value="project">Projects</TabsTrigger>
          <TabsTrigger value="link">Links</TabsTrigger>
        </TabsList>
      </Tabs>
      <div className="flex flex-col">
        {results.length === 0 && (
          <p className="text-tertiary py-4 text-center text-xs">
            {projects.isLoading && tab !== 'page' ? 'Loading…' : 'No matches.'}
          </p>
        )}
        {results.map((c) => {
          const pinned = shortcuts.pinnedHref(c.href)
          return (
            <div
              className="border-tertiary flex h-10 items-center gap-2.5 border-b"
              key={`${c.kind}:${c.href}`}
            >
              <ShortcutTile className="size-[22px]" shortcut={c} />
              <span className="flex min-w-0 flex-1 flex-col">
                <span className="truncate text-[13px] font-medium">
                  {c.label}
                </span>
                <span className="text-tertiary truncate text-[11px]">
                  {c.context}
                </span>
              </span>
              <Button
                aria-label={pinned ? `Unpin ${c.label}` : `Pin ${c.label}`}
                aria-pressed={!!pinned}
                className={cn(
                  'h-[26px] gap-1 px-2.5 text-xs [&_svg]:size-3',
                  pinned && 'border-success bg-success text-success',
                )}
                disabled={!pinned && full}
                onClick={() =>
                  pinned
                    ? shortcuts.unpin(pinned.id)
                    : shortcuts.pin({
                        href: c.href,
                        kind: c.kind,
                        label: c.label,
                      })
                }
                size="sm"
                variant="outline"
              >
                {pinned ? <Check /> : <Plus />}
                {pinned ? 'Pinned' : 'Pin'}
              </Button>
            </div>
          )
        })}
      </div>
      <AddLink disabled={full} onAdd={shortcuts.pin} />
    </div>
  )
}

function Controls({ shortcuts }: { shortcuts: Shortcuts }) {
  return (
    <div className="border-tertiary bg-tertiary flex flex-wrap items-center gap-6 border-b px-6 py-3.5">
      <div className="flex items-center gap-2.5">
        <Switch
          checked={shortcuts.prefs.visible}
          id="shortcut-bar-visible"
          onCheckedChange={shortcuts.setVisible}
        />
        <Label className="text-[13px]" htmlFor="shortcut-bar-visible">
          Show shortcut bar
        </Label>
      </div>
      <div className="flex items-center gap-2.5">
        <span className="text-secondary text-[13px]">Display</span>
        <SegmentedControl
          ariaLabel="Display"
          onValueChange={(v) => shortcuts.setMode(v as 'icon' | 'label')}
          value={shortcuts.prefs.mode}
        >
          <SegmentedControlItem value="label">
            Icon + label
          </SegmentedControlItem>
          <SegmentedControlItem value="icon">Icon only</SegmentedControlItem>
        </SegmentedControl>
      </div>
    </div>
  )
}

function Heading({ children }: { children: React.ReactNode }) {
  return (
    <span className="text-tertiary text-[11px] font-semibold tracking-wide uppercase">
      {children}
    </span>
  )
}

function SortableRow({
  first,
  shortcut,
  shortcuts,
}: {
  first: boolean
  shortcut: Shortcut
  shortcuts: Shortcuts
}) {
  const { attributes, listeners, setNodeRef, transform, transition } =
    useSortable({ id: shortcut.id })
  return (
    <div
      className="border-tertiary bg-primary flex h-9 items-center gap-2.5 rounded-lg border pr-1.5 pl-1"
      ref={setNodeRef}
      role="listitem"
      style={{ transform: CSS.Transform.toString(transform), transition }}
    >
      <Button
        aria-label={`Drag ${shortcut.label} to reorder`}
        className="text-tertiary size-6 cursor-grab"
        size="icon"
        variant="ghost"
        {...attributes}
        {...listeners}
      >
        <GripVertical />
      </Button>
      <ShortcutTile shortcut={shortcut} />
      <span className="min-w-0 flex-1 truncate text-[13px] font-medium">
        {shortcut.label}
      </span>
      <span className="text-tertiary text-[11px]">
        {KIND_LABEL[shortcut.kind]}
      </span>
      <Button
        aria-label={`Move ${shortcut.label} up`}
        className="text-secondary size-[26px]"
        disabled={first}
        onClick={() => shortcuts.shift(shortcut.id, -1)}
        size="icon"
        variant="ghost"
      >
        <ChevronUp />
      </Button>
      <Button
        aria-label={`Remove ${shortcut.label}`}
        className="text-secondary size-[26px]"
        onClick={() => shortcuts.unpin(shortcut.id)}
        size="icon"
        variant="ghost"
      >
        <X />
      </Button>
    </div>
  )
}

function YourShortcuts({ shortcuts }: { shortcuts: Shortcuts }) {
  const { items } = shortcuts.prefs
  const sensors = useSensors(
    useSensor(PointerSensor),
    useSensor(KeyboardSensor, {
      coordinateGetter: sortableKeyboardCoordinates,
    }),
  )
  const onDragEnd = ({ active, over }: DragEndEvent) => {
    if (!over || active.id === over.id) return
    const from = items.findIndex((s) => s.id === active.id)
    const to = items.findIndex((s) => s.id === over.id)
    if (from >= 0 && to >= 0) shortcuts.reorder(from, to)
  }
  return (
    <div className="flex min-w-0 flex-1 flex-col gap-3 px-6 py-4">
      <div className="flex items-baseline gap-2">
        <Heading>Your shortcuts</Heading>
        <span className="text-tertiary text-xs">
          {items.length} of {MAX_SHORTCUTS} · drag to reorder
        </span>
      </div>
      {items.length === 0 ? (
        <p className="border-secondary text-secondary rounded-lg border border-dashed p-6 text-center text-[13px]">
          No shortcuts yet. Add some from the left, or use the pin button on any
          page.
        </p>
      ) : (
        <DndContext
          collisionDetection={closestCenter}
          onDragEnd={onDragEnd}
          sensors={sensors}
        >
          <SortableContext
            items={items.map((s) => s.id)}
            strategy={verticalListSortingStrategy}
          >
            <div
              aria-label="Your shortcuts"
              className="flex flex-col gap-1"
              role="list"
            >
              {items.map((s, i) => (
                <SortableRow
                  first={i === 0}
                  key={s.id}
                  shortcut={s}
                  shortcuts={shortcuts}
                />
              ))}
            </div>
          </SortableContext>
        </DndContext>
      )}
    </div>
  )
}
