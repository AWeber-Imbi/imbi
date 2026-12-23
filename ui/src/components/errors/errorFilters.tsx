import { useEffect, useState } from 'react'

import { useSearchParams } from 'react-router-dom'

import type { ErrorListParams } from '@/api/errors'
import { FilterSelect } from '@/components/admin/FilterSelect'
import { Input } from '@/components/ui/input'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { useUrlParam, useUrlSearch } from '@/hooks/useUrlParam'
import { useUrlPatch } from '@/hooks/useUrlPatch'

import {
  defaultEnvironment,
  providerName,
  RangeControl,
  STATUSES,
  useRange,
  useStatus,
} from './errorParts'

const PROVIDER_SORTS = ['events', 'first_seen', 'last_seen', 'users'] as const

/** The controls of an error list. `children` go after them. */
export function ErrorToolbar({
  children,
  environments,
  filters,
  onSource,
  source,
  sources,
}: {
  children?: React.ReactNode
  environments: { name: string; slug: string }[]
  filters: ReturnType<typeof useErrorFilters>
  onSource: (slug: string) => void
  source: string
  sources: { provider: string; slug: string }[]
}) {
  const { env, request, search, setEnv, setRange, setSearch, setStatus } =
    filters
  return (
    <div className="flex flex-wrap items-center gap-2">
      {sources.length > 1 && (
        <SegmentedControl
          aria-label="Source"
          onValueChange={onSource}
          value={source}
        >
          {sources.map((s) => (
            <SegmentedControlItem key={s.slug} value={s.slug}>
              {providerName(s.provider)}
            </SegmentedControlItem>
          ))}
        </SegmentedControl>
      )}
      <RangeControl onChange={setRange} value={request.range} />
      <FilterSelect
        any={false}
        label="Status"
        onChange={setStatus}
        options={STATUSES}
        value={request.status}
      />
      <FilterSelect
        any={false}
        label="Environment"
        onChange={setEnv}
        options={[
          ...environments.map((e) => [e.slug, e.name]),
          ['all', 'All environments'],
        ]}
        value={env}
      />
      <Input
        aria-label="Search errors"
        className="h-9 w-64"
        onChange={(e) => setSearch(e.target.value)}
        placeholder="Search title or location"
        type="search"
        value={search}
      />
      {children}
    </div>
  )
}

/**
 * The filters of an error list, from the URL. `request` is what the API
 * gets; a view adds its `source`.
 */
export function useErrorFilters(environments: { slug: string }[]) {
  const [range, setRange] = useRange()
  const [status, setStatus] = useStatus()
  const [env, setEnv] = useUrlParam(
    'env',
    defaultEnvironment(environments.map((e) => e.slug)),
  )
  const [search, setSearch] = useUrlSearch('q')
  const [params] = useSearchParams()
  const provider = providerSort(params)
  // A sort by a column that only the browser sorts keeps the sort of the
  // provider, so that it does not read the list again. The URL holds it in
  // ``apisort`` and ``apidir``, so that a reload reads the same list. The
  // ``p`` prefix belongs to the sort of the projects table.
  const local = params.has('sort') && !provider.sort
  const saved = providerSort(params, 'api')
  const [kept, setKept] = useState(provider)
  const sort = !local ? provider : saved.sort ? saved : kept
  if (kept.sort !== sort.sort || kept.direction !== sort.direction)
    setKept(sort)
  const apisort = local ? (sort.sort ?? null) : null
  const apidir = apisort ? (sort.direction ?? null) : null
  const [, patch] = useUrlPatch()
  useEffect(() => {
    if (params.get('apisort') !== apisort || params.get('apidir') !== apidir)
      patch({ apidir, apisort })
  }, [params, patch, apidir, apisort])
  const request: ErrorListParams = {
    environment: env === 'all' ? undefined : env,
    q: params.get('q') || undefined,
    range,
    status,
    ...sort,
  }
  return { env, request, search, setEnv, setRange, setSearch, setStatus }
}

/** The sort that the provider applies, from the `sort` and `dir` params. */
function providerSort(
  params: URLSearchParams,
  prefix = '',
): Pick<ErrorListParams, 'direction' | 'sort'> {
  const sort = PROVIDER_SORTS.find((s) => s === params.get(`${prefix}sort`))
  return sort
    ? {
        direction: params.get(`${prefix}dir`) === 'asc' ? 'asc' : 'desc',
        sort,
      }
    : {}
}
