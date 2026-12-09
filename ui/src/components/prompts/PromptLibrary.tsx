import { type ReactNode, useMemo, useState } from 'react'

import {
  Link,
  useLocation,
  useNavigate,
  useSearchParams,
} from 'react-router-dom'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ArrowLeft } from 'lucide-react'
import { toast } from 'sonner'

import { createPrompt, listPrompts } from '@/api/endpoints'
import { AdminSection } from '@/components/admin/AdminSection'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { SettingsCreateButton } from '@/components/settings/SettingsCreateButton'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { RelativeTime } from '@/components/ui/RelativeTime'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { SortButton, useSort } from '@/components/ui/sortable'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { PageTabs } from '@/components/ZonePage'
import { extractApiErrorDetail } from '@/lib/apiError'
import { queryKeys } from '@/lib/queryKeys'
import type { Prompt, PromptCreate } from '@/types'

import { NewPromptDialog } from './NewPromptDialog'
import { PromptEditor, type PromptSection } from './PromptEditor'
import { usePromptOrg, usePromptPermission } from './promptOrg'

type Filter = 'all' | 'custom' | 'decision'

const FILTERS: [Filter, string][] = [
  ['all', 'All'],
  ['decision', 'Decision'],
  ['custom', 'Customized'],
]

const MATCHES: Record<Filter, (p: Prompt) => boolean> = {
  all: () => true,
  custom: (p) => p.scope === 'override',
  decision: (p) => p.kind === 'decision',
}

const SORT = {
  latest: (p: Prompt) => p.latest_version,
  namespace: (p: Prompt) => p.namespace,
  prompt: (p: Prompt) => p.ref,
  updated: (p: Prompt) => (p.updated_at ? Date.parse(p.updated_at) : null),
}
type SortKey = keyof typeof SORT

const FACET_KEYS = ['kind', 'labels', 'namespace'] as const

// What the badges of the Prompt column show.
const KIND_LABELS: Record<string, string> = {
  custom: 'Customized',
  decision: 'Decision',
  default: 'Default',
}

/**
 * Every prompt in the organization (or one namespace) as a table. A row
 * opens the prompt: `?prompt=namespace/slug`, with `&tab=versions` for
 * its versions. The selection is in the search params, so the library
 * works on any route (Automate › Prompts and Settings › Default
 * prompts) and the old `?prompt=` links still open the prompt.
 *
 * A page that shows its own New prompt button and prompt title (a
 * ZonePage) gives `creating` and `onCreatingChange`; the library then
 * leaves both out.
 */
export function PromptLibrary({
  creating,
  namespace,
  onCreatingChange,
}: {
  creating?: boolean
  namespace?: string
  onCreatingChange?: (open: boolean) => void
}) {
  const [searchParams] = useSearchParams()
  const ref = searchParams.get('prompt')
  if (ref) {
    const tab = searchParams.get('tab') === 'versions' ? 'versions' : 'overview'
    return (
      <PromptDetail
        key={ref}
        promptRef={ref}
        section={tab}
        showTitle={!onCreatingChange}
      />
    )
  }
  return (
    <PromptList
      creating={creating}
      namespace={namespace}
      onCreatingChange={onCreatingChange}
    />
  )
}

function facetValues(p: Prompt, key: (typeof FACET_KEYS)[number]): string[] {
  if (key === 'namespace') return [p.namespace]
  if (key === 'labels') return p.labels.map((l) => l.name)
  return [
    ...(p.kind === 'decision' ? ['decision'] : []),
    p.scope === 'override' ? 'custom' : 'default',
  ]
}

function PromptDetail({
  promptRef,
  section,
  showTitle,
}: {
  promptRef: string
  section: PromptSection
  showTitle: boolean
}) {
  const navigate = useNavigate()
  const pathFor = usePromptPath()
  const cut = promptRef.lastIndexOf('/')
  const back = pathFor(null)
  return (
    <div>
      <Link
        className="text-secondary hover:text-primary mb-4 inline-flex items-center gap-1.5 text-sm"
        to={back}
      >
        <ArrowLeft className="size-3.5" />
        Prompts
      </Link>
      <PromptEditor
        emptyState={
          <p className="text-tertiary py-12 text-center text-sm">
            No prompt {promptRef}.
          </p>
        }
        namespace={promptRef.slice(0, cut)}
        onDeleted={() => navigate(back)}
        section={section}
        showTitle={showTitle}
        slug={promptRef.slice(cut + 1)}
        tabs={
          <PageTabs
            active={section}
            tabs={[
              {
                id: 'overview',
                label: 'Overview',
                path: pathFor(promptRef),
              },
              {
                id: 'versions',
                label: 'Versions',
                path: pathFor(promptRef, 'versions'),
              },
            ]}
          />
        }
      />
    </div>
  )
}

function PromptList({
  creating: controlledCreating,
  namespace,
  onCreatingChange,
}: {
  creating?: boolean
  namespace?: string
  onCreatingChange?: (open: boolean) => void
}) {
  const navigate = useNavigate()
  const pathFor = usePromptPath()
  const queryClient = useQueryClient()
  const orgSlug = usePromptOrg()
  const canCreate = usePromptPermission('prompt:create')
  const [ownCreating, setOwnCreating] = useState(false)
  const creating = controlledCreating ?? ownCreating
  const setCreating = onCreatingChange ?? setOwnCreating
  const [filter, setFilter] = useState<Filter>('all')
  const [search, setSearch] = useState('')
  // Settings › Default prompts (no organization) keeps its own columns.
  const [hidden, setHidden] = useHiddenColumns(
    orgSlug === null ? 'settings-default-prompts' : 'prompts',
  )

  const promptsQuery = useQuery({
    queryFn: ({ signal }) => listPrompts(signal, orgSlug),
    queryKey: queryKeys.prompts(orgSlug),
  })
  const prompts = useMemo(
    () =>
      (promptsQuery.data ?? []).filter(
        (p) => namespace === undefined || p.namespace === namespace,
      ),
    [namespace, promptsQuery.data],
  )
  const namespaces = [...new Set(prompts.map((p) => p.namespace))].sort()
  const { facet, matches } = useTableFacets(FACET_KEYS, facetValues, prompts)
  const needle = search.trim().toLowerCase()
  const rows = prompts.filter(
    (p) =>
      MATCHES[filter](p) &&
      matches(p) &&
      `${p.ref} ${p.name}`.toLowerCase().includes(needle),
  )
  const sort = useSort<Prompt, SortKey>(rows, SORT, {
    dir: 'asc',
    key: 'prompt',
  })
  const header = (key: SortKey, label: string, filter?: ReactNode) => ({
    ariaSort: sort.ariaSort(key),
    header: headerWithFilter(
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>,
      filter,
    ),
    key,
  })

  const create = useMutation({
    mutationFn: (body: PromptCreate) => createPrompt(body, orgSlug),
    onError: (err) => toast.error(extractApiErrorDetail(err)),
    onSuccess: async (created) => {
      setCreating(false)
      await queryClient.invalidateQueries({
        queryKey: queryKeys.prompts(),
      })
      navigate(pathFor(created.ref))
    },
  })

  return (
    <AdminSection
      error={promptsQuery.error}
      errorTitle="Failed to load prompts"
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      headerExtras={
        <SegmentedControl
          ariaLabel="Filter"
          onValueChange={(v) => setFilter(v as Filter)}
          value={filter}
        >
          {FILTERS.map(([key, label]) => (
            <SegmentedControlItem key={key} value={key}>
              {label}
              <span className="font-medium">
                {prompts.filter(MATCHES[key]).length}
              </span>
            </SegmentedControlItem>
          ))}
        </SegmentedControl>
      }
      onSearchChange={setSearch}
      search={search}
      searchPlaceholder="Search prompts"
    >
      <SettingsCreateButton
        label="New prompt"
        onClick={
          canCreate && !onCreatingChange ? () => setCreating(true) : undefined
        }
      />
      <AdminTable
        columns={(
          [
            {
              ...header(
                'prompt',
                'Prompt',
                facet('kind', 'Kind', (k) => KIND_LABELS[k] ?? k),
              ),
              render: (p) => (
                <div>
                  <div className="text-primary flex items-center gap-2 font-medium">
                    {p.name}
                    {p.kind === 'decision' && (
                      <Badge variant="info">decision</Badge>
                    )}
                    {p.scope === 'override' && (
                      <Badge variant="warning">custom</Badge>
                    )}
                  </div>
                  <div className="text-tertiary font-mono text-xs">{p.ref}</div>
                </div>
              ),
            },
            {
              ...header(
                'namespace',
                'Namespace',
                facet('namespace', 'Namespace', (n) => n),
              ),
              render: (p) => (
                <span className="font-mono text-xs">{p.namespace}</span>
              ),
            },
            {
              header: headerWithFilter(
                'Labels',
                facet('labels', 'Labels', (l) => l),
              ),
              key: 'labels',
              render: (p) =>
                p.labels.length ? (
                  <span className="font-mono text-xs">
                    {p.labels.map((l) => `${l.name} v${l.version}`).join(', ')}
                  </span>
                ) : (
                  <span className="text-tertiary">—</span>
                ),
            },
            {
              cellAlign: 'right',
              ...header('latest', 'Latest'),
              headerAlign: 'right',
              render: (p) => (
                <span className="font-mono text-xs">v{p.latest_version}</span>
              ),
            },
            {
              ...header('updated', 'Updated'),
              render: (p) =>
                p.updated_at ? <RelativeTime value={p.updated_at} /> : '—',
            },
          ] satisfies AdminTableColumn<Prompt>[]
        ).filter((c) => !hidden.includes(c.key))}
        emptyMessage={
          prompts.length ? 'No prompts match this filter.' : 'No prompts yet.'
        }
        getRowHref={(p) => pathFor(p.ref)}
        getRowKey={(p) => p.id}
        getRowLabel={(p) => p.ref}
        loading={promptsQuery.isLoading}
        rows={sort.sorted}
      />
      {creating && (
        <NewPromptDialog
          defaults={namespace ? { namespace } : undefined}
          namespaces={namespaces}
          onClose={() => setCreating(false)}
          onSubmit={(body) => create.mutate(body)}
          open
          pending={create.isPending}
        />
      )}
    </AdminSection>
  )
}

// The columns the user can hide; Prompt always shows.
const OPTIONAL_COLUMNS: [string, string][] = [
  ['namespace', 'Namespace'],
  ['labels', 'Labels'],
  ['latest', 'Latest'],
  ['updated', 'Updated'],
]

/** The URL of the list (no `ref`), or of one prompt and section. */
function usePromptPath() {
  const { pathname } = useLocation()
  return (ref: null | string, tab: PromptSection = 'overview') => {
    if (!ref) return pathname
    const params = new URLSearchParams({ prompt: ref })
    if (tab !== 'overview') params.set('tab', tab)
    return `${pathname}?${params}`
  }
}
