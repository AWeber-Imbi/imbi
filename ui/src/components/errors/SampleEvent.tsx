import { useSearchParams } from 'react-router-dom'

import { Link2, Lock, Play } from 'lucide-react'

import type { ErrorBreadcrumb, ErrorEvent } from '@/api/errors'
import { AdminTable } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { sortHeader, useSort } from '@/components/ui/sortable'
import { useTableFacets } from '@/components/ui/table-controls'
import { useClipboard } from '@/hooks/useClipboard'
import { useUrlSearch } from '@/hooks/useUrlParam'
import { clockTime } from '@/lib/formatDate'

const CRUMB_SORT = {
  category: (c: ErrorBreadcrumb) => c.category,
  data: (c: ErrorBreadcrumb) => c.data,
  level: (c: ErrorBreadcrumb) => c.level,
  message: (c: ErrorBreadcrumb) => c.message,
  time: (c: ErrorBreadcrumb) => (c.time ? Date.parse(c.time) : null),
}

const CRUMB_FACETS = ['category', 'level'] as const

function Breadcrumbs({ crumbs }: { crumbs: ErrorBreadcrumb[] }) {
  const [search, setSearch] = useUrlSearch('bcq')
  const [params] = useSearchParams()
  const needle = (params.get('bcq') ?? '').toLowerCase()
  const facets = useTableFacets(
    CRUMB_FACETS,
    (c: ErrorBreadcrumb, key) => [c[key] || 'None'],
    crumbs,
    [],
    'bc',
  )
  const sort = useSort(
    crumbs.filter(
      (c) =>
        facets.matches(c) &&
        `${c.category} ${c.message} ${c.data}`.toLowerCase().includes(needle),
    ),
    CRUMB_SORT,
    undefined,
    'bc',
  )
  const header = (
    key: keyof typeof CRUMB_SORT,
    label: string,
    filter?: (typeof CRUMB_FACETS)[number],
  ) => sortHeader(sort, key, label, filter && facets.facet(filter, label))
  return (
    <div className="space-y-2">
      <div className="flex items-center justify-between gap-3">
        <h3 className="text-primary text-sm font-medium">Breadcrumbs</h3>
        <Input
          aria-label="Search breadcrumbs"
          className="h-8 w-56"
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Search"
          type="search"
          value={search}
        />
      </div>
      <AdminTable
        columns={[
          {
            ...header('time', 'Time'),
            render: (c) => (
              <span className="font-mono text-xs">
                {c.time ? clockTime(c.time, true) : '—'}
              </span>
            ),
          },
          {
            ...header('category', 'Category', 'category'),
            render: (c) => c.category ?? '—',
          },
          {
            ...header('level', 'Level', 'level'),
            render: (c) => c.level ?? '—',
          },
          {
            ...header('message', 'Message'),
            render: (c) => <span className="break-all">{c.message}</span>,
          },
          {
            ...header('data', 'Data'),
            render: (c) => (
              <span className="text-secondary text-xs break-all">{c.data}</span>
            ),
          },
        ]}
        emptyMessage="No breadcrumbs match."
        getRowKey={(c) => String(crumbs.indexOf(c))}
        rows={sort.sorted}
      />
    </div>
  )
}

function Fields({
  fields,
  title,
}: {
  fields: { name: string; value: string }[]
  title: string
}) {
  return (
    <div>
      <h3 className="text-primary mb-1 text-sm font-medium">{title}</h3>
      <dl className="grid grid-cols-[120px_minmax(0,1fr)] gap-x-3 gap-y-1 text-sm">
        {fields.map((f) => (
          <div className="contents" key={f.name}>
            <dt className="text-secondary truncate">{f.name}</dt>
            <dd className="wrap-break-word whitespace-pre-wrap">{f.value}</dd>
          </div>
        ))}
      </dl>
    </div>
  )
}

const HIDDEN = ['User', 'Request', 'Breadcrumbs', 'Variable values']

/** The context blocks of one event. */
export function SampleEvent({ event }: { event: ErrorEvent }) {
  const { copied, copy } = useClipboard()
  return (
    <div className="space-y-5">
      <div className="text-secondary flex flex-wrap items-center gap-3 text-xs">
        <span className="font-mono break-all">{event.id}</span>
        {event.time && <span>{new Date(event.time).toLocaleString()}</span>}
        <Button
          onClick={() => {
            const url = new URL(window.location.href)
            url.searchParams.set('eventId', event.id)
            void copy(url.toString())
          }}
          size="sm"
          variant="ghost"
        >
          <Link2 className="size-4" />
          {copied ? 'Copied' : 'Copy link to this event'}
        </Button>
      </div>
      {event.redacted && (
        <div className="space-y-2">
          <p className="text-secondary text-sm">
            You do not have permission to see the private data of this event.
            Ask an organization admin for{' '}
            <code className="font-mono">error:sensitive:read</code>.
          </p>
          <ul className="divide-tertiary border-tertiary divide-y rounded-md border text-sm">
            {HIDDEN.map((name) => (
              <li className="flex items-center gap-2 px-3 py-2" key={name}>
                <Lock aria-hidden className="text-tertiary size-3.5" />
                <span className="flex-1">{name}</span>
                <span className="text-secondary">Hidden</span>
              </li>
            ))}
          </ul>
        </div>
      )}
      {!!event.breadcrumbs?.length && (
        <Breadcrumbs crumbs={event.breadcrumbs} />
      )}
      <div className="grid gap-5 md:grid-cols-2">
        {event.sections?.map((s) => (
          <Fields fields={s.fields} key={s.title} title={s.title} />
        ))}
      </div>
      {!!event.tags?.length && (
        <div>
          <h3 className="text-primary mb-1 text-sm font-medium">Tags</h3>
          <div className="flex flex-wrap gap-1.5">
            {event.tags.map((t) => (
              <Badge key={`${t.name}:${t.value}`} variant="neutral">
                {t.name} {t.value}
              </Badge>
            ))}
          </div>
        </div>
      )}
      {!!event.replays?.length && (
        <div>
          <h3 className="text-primary mb-1 text-sm font-medium">
            Session replay
          </h3>
          <ul className="space-y-1 text-sm">
            {event.replays.map((r) => (
              <li key={r.id}>
                <a
                  className="text-info inline-flex items-center gap-1.5 hover:underline"
                  href={r.url}
                  rel="noreferrer"
                  target="_blank"
                >
                  <Play className="size-3.5" />
                  Open recording {r.id}
                </a>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  )
}
