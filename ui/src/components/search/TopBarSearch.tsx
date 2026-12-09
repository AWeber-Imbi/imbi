import { useEffect, useMemo, useRef, useState } from 'react'

import { useNavigate } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'
import {
  CornerDownLeft,
  FileText,
  FolderKanban,
  type LucideIcon,
  Search,
  Settings,
  Sparkles,
} from 'lucide-react'

import { getConfidenceLabel, searchOrg, type SearchResult } from '@/api/search'
import { Button } from '@/components/ui/button'
import { Keystroke } from '@/components/ui/keystroke'
import { ScoreBadge } from '@/components/ui/score-badge'
import { useOrganization } from '@/contexts/OrganizationContext'
import {
  newAssistantConversation,
  useAssistantChat,
} from '@/hooks/useAssistantChat'
import { useDebouncedValue } from '@/hooks/useDebouncedValue'
import { useNavAccess } from '@/hooks/useNavAccess'
import {
  type EnrichedInfo,
  useSearchEnrichment,
} from '@/hooks/useSearchEnrichment'
import { canSee, type NavAccess, PAGES, SETTINGS_PAGES, ZONES } from '@/lib/nav'
import { cn } from '@/lib/utils'
import { useAssistantStore } from '@/stores/assistantStore'

import { getResultPath } from './getResultPath'

const PER_GROUP = 5

const GROUP_TITLES: Record<string, string> = {
  Document: 'Documents',
  DocumentTemplate: 'Document templates',
  LinkDefinition: 'Link definitions',
  Project: 'Projects',
  ProjectType: 'Project types',
}

/** A create action that the top bar offers, for example New project. */
export interface SearchAction {
  icon: LucideIcon
  label: string
  run: () => void
}

interface Destination {
  icon: LucideIcon
  label: string
  path: string
  /** Where the page is, for example "Catalog" or "Settings › Personal". */
  where: string
}

interface Hit {
  path: string
  result: SearchResult
}

/** One selectable row of the panel. */
type Row =
  | { action: SearchAction; kind: 'action' }
  | { hit: Hit; kind: 'hit' }
  | { kind: 'link'; link: Destination }

const ASK_KEY = 'ask'

/**
 * The search box in the top bar. Cmd/Ctrl+K focuses it from anywhere.
 * Results drop down: the pages that match ("Go to"), search hits
 * grouped by type, then the create actions. Tab hands the query to the
 * assistant; Cmd/Ctrl+Enter opens a page in a new tab.
 */
// fallow-ignore-next-line complexity
export function TopBarSearch({
  actions = [],
  onOpen,
  variant = 'bar',
}: {
  actions?: SearchAction[]
  /** Show the box first, for example the closed mobile drawer. */
  onOpen?: () => void
  /**
   * `bar`: the box in the top bar. `sidebar`: the box fills the
   * sidebar width. `rail`: an icon; the box opens beside it.
   */
  variant?: 'bar' | 'rail' | 'sidebar'
}) {
  const access = useNavAccess()
  const navigate = useNavigate()
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? null
  const { send } = useAssistantChat()
  const setPanelOpen = useAssistantStore((s) => s.setExpanded)
  const inputRef = useRef<HTMLInputElement>(null)
  const [input, setInput] = useState('')
  const [open, setOpen] = useState(false)
  // The rail shows the box only while it is in use.
  const [railOpen, setRailOpen] = useState(false)
  // The key of the selected row, so a row that arrives later does not
  // move the selection; `null` selects the first row.
  const [selected, setSelected] = useState<null | string>(null)
  const query = useDebouncedValue(input.trim(), 200)

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.key === 'k' && !e.shiftKey && (e.metaKey || e.ctrlKey)) {
        e.preventDefault()
        onOpen?.()
        // A box that was hidden takes focus when the effect below runs.
        setRailOpen(true)
        inputRef.current?.focus()
        inputRef.current?.select()
      }
    }
    document.addEventListener('keydown', handler)
    return () => document.removeEventListener('keydown', handler)
  }, [onOpen])

  // The rail box mounts on open; focus it then.
  useEffect(() => {
    if (railOpen) inputRef.current?.focus()
  }, [railOpen])

  const {
    data: results = [],
    isError,
    isFetching,
  } = useQuery({
    enabled: !!query && !!orgSlug,
    queryFn: ({ signal }) =>
      searchOrg(orgSlug!, query, { limit: 20, threshold: 0.75 }, signal),
    queryKey: ['search', orgSlug, query],
    staleTime: 30_000,
  })
  // Results belong to the debounced query; while the input differs,
  // show and select none, so Enter never opens a hit for older text.
  const current = query === input.trim()
  const shown = useMemo(() => (current ? results : []), [current, results])
  const enrichment = useSearchEnrichment(shown, orgSlug)
  const groups = useMemo(() => groupHits(shown), [shown])
  const hits = groups.flatMap(([, items]) => items)
  const text = input.trim().toLowerCase()
  const sections: [string, Row[]][] = [
    [
      'Go to',
      matchDestinations(text, access).map((link) => ({ kind: 'link', link })),
    ],
    ...groups.map(([label, items]): [string, Row[]] => [
      GROUP_TITLES[label] ?? `${label}s`,
      items.map((hit) => ({ hit, kind: 'hit' })),
    ]),
    [
      'Actions',
      actions
        .filter((a) => a.label.toLowerCase().includes(text))
        .map((action) => ({ action, kind: 'action' })),
    ],
  ].filter(([, rows]) => rows.length > 0) as [string, Row[]][]
  const rows = sections.flatMap(([, items]) => items)
  // The last row, after every other row, is "Ask Imbi".
  const askIndex = rows.length
  const keys = [...rows.map(rowKey), ASK_KEY]
  const active = Math.max(0, keys.indexOf(selected ?? ''))
  const setActive = (i: number) => setSelected(keys[i])

  // Reset on typing, not on the debounced query: the "Go to" rows show
  // at once, and a pick made before the debounce ends must stay.
  useEffect(() => setSelected(null), [input, orgSlug])

  const close = () => {
    setOpen(false)
    inputRef.current?.blur()
  }

  const go = (row: Row, newTab = false) => {
    if (row.kind === 'action') {
      row.action.run()
    } else {
      const path = row.kind === 'hit' ? row.hit.path : row.link.path
      if (newTab) window.open(path, '_blank', 'noopener')
      else navigate(path)
    }
    setInput('')
    close()
  }

  const ask = () => {
    const text = input.trim()
    if (!text) return
    // The visible hits: confident, navigable, one per node.
    const top3 = hits.slice(0, 3).map((h) => h.result)
    if (orgSlug) newAssistantConversation(orgSlug)
    setPanelOpen(true)
    void send(buildSearchContext(text, top3), text)
    setInput('')
    close()
  }

  const showPanel = open && !!input.trim()

  // fallow-ignore-next-line complexity
  const onKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter' && !showPanel) {
      // The list was dismissed; Enter shows it again.
      e.preventDefault()
      setOpen(true)
    } else if (e.key === 'Escape') {
      close()
    } else if (e.key === 'ArrowDown') {
      e.preventDefault()
      setActive(Math.min(active + 1, askIndex))
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      setActive(Math.max(active - 1, 0))
    } else if (e.key === 'Tab' && !e.shiftKey && showPanel) {
      e.preventDefault()
      ask()
    } else if (e.key === 'Enter') {
      e.preventDefault()
      if (active < rows.length) go(rows[active], e.metaKey || e.ctrlKey)
      else ask()
    }
  }

  let index = -1

  const rail = variant === 'rail'
  if (rail && !railOpen) {
    return (
      <Button
        aria-label="Search Imbi"
        className="text-secondary hover:bg-secondary size-9"
        onClick={() => setRailOpen(true)}
        size="icon"
        variant="ghost"
      >
        <Search className="size-4" />
      </Button>
    )
  }
  return (
    <div
      className={cn(
        rail ? 'absolute top-0 left-full z-50 ml-2' : 'relative',
        variant === 'sidebar' && 'min-w-0 flex-1',
      )}
    >
      <div
        className={cn(
          'border-tertiary bg-primary focus-within:border-action flex h-9 items-center gap-2 rounded-lg border px-3',
          variant === 'bar' && 'w-48 lg:w-72 xl:w-80',
          variant === 'sidebar' && 'h-8 w-full',
          rail && 'w-80 shadow-lg',
        )}
      >
        <Search className="text-tertiary size-4 shrink-0" />
        <input
          aria-activedescendant={showPanel ? optionId(active) : undefined}
          aria-controls="top-bar-search-results"
          aria-expanded={showPanel}
          aria-label="Search Imbi"
          className="text-primary placeholder:text-tertiary min-w-0 flex-1 bg-transparent text-sm outline-none"
          onBlur={() => {
            setOpen(false)
            setRailOpen(false)
          }}
          onChange={(e) => {
            setInput(e.target.value)
            setOpen(true)
          }}
          onFocus={() => setOpen(true)}
          onKeyDown={onKeyDown}
          placeholder="Search Imbi"
          ref={inputRef}
          role="combobox"
          value={input}
        />
        <Keystroke value="Ctrl+K" />
      </div>
      {showPanel && (
        <div
          className={cn(
            'border-tertiary bg-primary absolute top-full z-50 mt-2 w-xl max-w-[calc(100vw-2rem)] overflow-hidden rounded-xl border shadow-lg',
            variant === 'bar' ? 'right-0' : 'left-0',
          )}
          id="top-bar-search-results"
          // Keep focus in the input so blur does not close the list
          // before a click lands.
          onMouseDown={(e) => e.preventDefault()}
          role="listbox"
        >
          <div className="max-h-[60vh] overflow-y-auto p-2">
            {sections.length === 0 && (
              <p className="text-tertiary px-3 py-4 text-sm">
                {isFetching || !current
                  ? 'Searching…'
                  : isError
                    ? 'Search failed. Try again.'
                    : 'No results.'}
              </p>
            )}
            {sections.map(([title, items]) => (
              <div className="mb-1" key={title}>
                <div className="text-tertiary px-3 pt-2 pb-1 text-xs font-medium tracking-wide uppercase">
                  {title}
                </div>
                {items.map((row) => {
                  index += 1
                  const i = index
                  const props = {
                    active: active === i,
                    id: optionId(i),
                    onHover: () => setActive(i),
                    onSelect: () => go(row),
                  }
                  if (row.kind === 'hit') {
                    return (
                      <HitRow
                        {...props}
                        enriched={enrichment.get(row.hit.result.node_id)}
                        hit={row.hit}
                        key={row.hit.result.node_id}
                      />
                    )
                  }
                  return row.kind === 'link' ? (
                    <PlainRow
                      {...props}
                      icon={row.link.icon}
                      key={row.link.path}
                      label={row.link.label}
                      note={row.link.where}
                    />
                  ) : (
                    <PlainRow
                      {...props}
                      icon={row.action.icon}
                      key={row.action.label}
                      label={row.action.label}
                      note="Create"
                    />
                  )
                })}
              </div>
            ))}
          </div>
          <button
            aria-selected={active === askIndex}
            className={cn(
              'flex w-full items-center gap-3 border-t border-tertiary px-5 py-3 text-left text-sm text-primary',
              active === askIndex ? 'bg-secondary' : 'bg-tertiary',
            )}
            id={optionId(askIndex)}
            onClick={ask}
            onMouseEnter={() => setActive(askIndex)}
            role="option"
            type="button"
          >
            <Sparkles className="text-amber-text size-4" />
            <span className="flex-1 truncate">
              Ask Imbi about “{input.trim()}”
            </span>
            <Keystroke value="Tab" />
          </button>
          <div className="border-tertiary text-tertiary flex items-center gap-4 border-t px-5 py-2 text-xs">
            <span className="flex items-center gap-1">
              <Keystroke value="ArrowUp" />
              <Keystroke value="ArrowDown" /> Navigate
            </span>
            <span className="flex items-center gap-1">
              <Keystroke value="Enter" /> Open
            </span>
            <span className="flex items-center gap-1">
              <Keystroke value="Ctrl+Enter" /> New tab
            </span>
            <span className="flex items-center gap-1">
              <Keystroke value="Tab" /> Ask Imbi
            </span>
            <span className="flex items-center gap-1">
              <Keystroke value="Esc" /> Close
            </span>
          </div>
        </div>
      )}
    </div>
  )
}

function buildSearchContext(query: string, results: SearchResult[]): string {
  if (results.length === 0) return query
  const lines = results.map((r, i) => {
    const label = getConfidenceLabel(r.distance) ?? 'Related'
    const snippet =
      r.chunk_text.length > 200
        ? r.chunk_text.slice(0, 200).trimEnd() + '…'
        : r.chunk_text
    return `${i + 1}. [${label}] ${r.node_label}: "${snippet}"`
  })
  return (
    `<search_context>\n` +
    `User searched for: "${query}"\n\n` +
    `Top results:\n${lines.join('\n')}\n` +
    `</search_context>\n\n` +
    query
  )
}

/** The pages (reports too) and Settings pages whose name contains `text`. */
function matchDestinations(text: string, access: NavAccess): Destination[] {
  if (!text) return []
  const zoneLabel = Object.fromEntries(ZONES.map((z) => [z.id, z.label]))
  const all: (Destination & { gate?: (typeof PAGES)[number]['gate'] })[] = [
    ...PAGES.map((p) => ({ ...p, where: zoneLabel[p.zone] })),
    ...SETTINGS_PAGES.map((p) => ({
      ...p,
      icon: Settings,
      where: ['Settings', SCOPE_LABELS[p.scope], p.group]
        .filter(Boolean)
        .join(' › '),
    })),
  ]
  return all
    .filter((d) => d.label.toLowerCase().includes(text))
    .filter((d) => canSee(d.gate, access))
    .slice(0, PER_GROUP)
    .map(({ icon, label, path, where }) => ({ icon, label, path, where }))
}

const SCOPE_LABELS = {
  organization: 'Organization',
  personal: 'Personal',
  platform: 'Platform',
}

function groupHits(results: SearchResult[]): [string, Hit[]][] {
  const seen = new Set<string>()
  // Projects first, then documents, then the rest as they come.
  const groups = new Map<string, Hit[]>()
  groups.set('Project', [])
  groups.set('Document', [])
  for (const result of results) {
    if (seen.has(result.node_id)) continue
    if (getConfidenceLabel(result.distance) === null) continue
    const path = getResultPath(result)
    if (!path) continue
    seen.add(result.node_id)
    const items = groups.get(result.node_label) ?? []
    if (items.length < PER_GROUP) items.push({ path, result })
    groups.set(result.node_label, items)
  }
  return [...groups.entries()].filter(([, items]) => items.length > 0)
}

function HitRow({
  active,
  enriched,
  hit,
  id,
  onHover,
  onSelect,
}: {
  active: boolean
  enriched?: EnrichedInfo
  hit: Hit
  id: string
  onHover: () => void
  onSelect: () => void
}) {
  const { result } = hit
  const Icon = result.node_label === 'Document' ? FileText : FolderKanban
  const name = enriched?.name ?? result.name ?? result.chunk_text.slice(0, 72)
  const isProject = result.node_label === 'Project'
  return (
    <button
      aria-selected={active}
      className={cn(
        'flex w-full items-center gap-3 rounded-lg px-3 py-2 text-left',
        active && 'bg-secondary',
      )}
      id={id}
      onClick={onSelect}
      onMouseEnter={onHover}
      role="option"
      type="button"
    >
      <Icon className="text-tertiary size-4 shrink-0" />
      <span className="min-w-0 flex-1">
        <span className="text-primary block truncate text-sm font-medium">
          {name}
        </span>
        {enriched?.breadcrumb && (
          <span className="text-tertiary block truncate text-xs">
            {enriched.breadcrumb}
          </span>
        )}
      </span>
      {isProject && enriched && <ScoreBadge score={enriched.score} />}
      <CornerDownLeft
        className={cn('text-tertiary size-4', !active && 'invisible')}
      />
    </button>
  )
}

function optionId(index: number) {
  return `top-bar-search-option-${index}`
}

function PlainRow({
  active,
  icon: Icon,
  id,
  label,
  note,
  onHover,
  onSelect,
}: {
  active: boolean
  icon: LucideIcon
  id: string
  label: string
  note: string
  onHover: () => void
  onSelect: () => void
}) {
  return (
    <button
      aria-selected={active}
      className={cn(
        'flex w-full items-center gap-3 rounded-lg px-3 py-2 text-left',
        active && 'bg-secondary',
      )}
      id={id}
      onClick={onSelect}
      onMouseEnter={onHover}
      role="option"
      type="button"
    >
      <Icon className="text-tertiary size-4 shrink-0" />
      <span className="text-primary min-w-0 flex-1 truncate text-sm font-medium">
        {label}
      </span>
      <span className="text-tertiary shrink-0 text-xs">{note}</span>
      <CornerDownLeft
        className={cn('size-4 text-tertiary', !active && 'invisible')}
      />
    </button>
  )
}

/** The identity of a row, stable while other rows come and go. */
function rowKey(row: Row): string {
  if (row.kind === 'hit') return `hit:${row.hit.result.node_id}`
  return row.kind === 'link'
    ? `link:${row.link.path}`
    : `action:${row.action.label}`
}
