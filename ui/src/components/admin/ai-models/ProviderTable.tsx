import { Fragment, type ReactNode, useEffect, useState } from 'react'

import {
  ChevronDown,
  ChevronRight,
  KeyRound,
  Pencil,
  Plus,
  RefreshCw,
  Search,
} from 'lucide-react'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Sk } from '@/components/ui/skeleton'
import { SortButton, useSort } from '@/components/ui/sortable'
import { StatusBadge } from '@/components/ui/status-badge'
import { Switch } from '@/components/ui/switch'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { IconTooltip } from '@/components/ui/tooltip'
import { formatCount } from '@/lib/formatCount'
import { cn } from '@/lib/utils'
import type { AIModel, AIProvider, AIProviderDriver } from '@/types'

import { decimalToNumber } from './decimal'

/**
 * One line of the provider table. `provider` is null for a built-in
 * driver nobody has configured yet — those render as ghost rows with a
 * "Set up" action instead of credentials and models.
 */
export interface ProviderRow {
  driver: AIProviderDriver | undefined
  key: string
  models: AIModel[]
  provider: AIProvider | null
}

const FACET_KEYS = ['credentials', 'type'] as const

/** The credential state, as the Credentials badge words it. */
function credentialLabel(provider: AIProvider | null): string {
  if (!provider) return 'Not configured'
  if (provider.auth_kind === 'iam') return 'IAM role'
  if (provider.auth_kind === 'workload_identity') return 'Workload identity'
  return provider.has_credentials ? 'Key set' : 'No key'
}

function typeOf(row: ProviderRow): string {
  if (!row.provider) return 'Not set up'
  return row.provider.is_builtin_driver ? 'Built-in' : 'Custom'
}

const SORT = {
  credentials: (row: ProviderRow) => credentialLabel(row.provider),
  models: (row: ProviderRow) => row.provider?.enabled_model_count ?? null,
  provider: (row: ProviderRow) =>
    row.provider?.name ?? row.driver?.name ?? row.key,
  url: (row: ProviderRow) =>
    row.provider?.base_url ?? row.driver?.default_base_url ?? null,
}

interface CredentialsCellProps {
  provider: AIProvider | null
}

interface ModelRowProps {
  isTogglePending: boolean
  model: AIModel
  onEditModel: (modelId: string) => void
  onToggleModel: (model: AIModel, enabled: boolean) => void
}

interface ProviderTableProps {
  /** Row key to force open, e.g. after an import lands. */
  expandKey?: null | string
  /** Keys of the optional columns the user hid. */
  hidden: string[]
  loading: boolean
  onAddModel: (providerId: string) => void
  onClearFilters: () => void
  onCredentials: (providerId: string) => void
  onDiscover: (providerId: string) => void
  onEditModel: (modelId: string) => void
  onEditProvider: (providerId: string) => void
  onSetUpDriver: (driverSlug: string) => void
  onToggleModel: (model: AIModel, enabled: boolean) => void
  rows: ProviderRow[]
  /** Id of the model whose enabled toggle is in flight, if any. */
  togglePendingId: null | string
}

type SortKey = keyof typeof SORT

export function ProviderTable({
  expandKey,
  hidden,
  loading,
  onAddModel,
  onClearFilters,
  onCredentials,
  onDiscover,
  onEditModel,
  onEditProvider,
  onSetUpDriver,
  onToggleModel,
  rows,
  togglePendingId,
}: ProviderTableProps) {
  const [expanded, setExpanded] = useState<Set<string>>(new Set())
  const { clear, facet, matches } = useTableFacets(
    FACET_KEYS,
    (row: ProviderRow, key) =>
      key === 'type' ? [typeOf(row)] : [credentialLabel(row.provider)],
    rows,
    hidden,
  )
  const sort = useSort(rows.filter(matches), SORT)
  const shows = (key: string) => !hidden.includes(key)
  const colSpan = 3 + ['url', 'credentials', 'models'].filter(shows).length
  const head = (key: SortKey, label: string, control?: ReactNode) => (
    <TableHead
      aria-sort={sort.ariaSort(key)}
      className={key === 'models' ? 'text-right' : undefined}
    >
      {headerWithFilter(
        <SortButton column={key} sort={sort}>
          {label}
        </SortButton>,
        control,
      )}
    </TableHead>
  )

  useEffect(() => {
    if (!expandKey) return
    setExpanded((current) =>
      current.has(expandKey) ? current : new Set(current).add(expandKey),
    )
  }, [expandKey])

  const toggleExpanded = (key: string) => {
    setExpanded((current) => {
      const next = new Set(current)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  if (!loading && rows.length === 0) {
    return (
      <Card>
        <CardContent className="flex flex-col items-center py-16 text-center">
          <div className="bg-secondary text-tertiary mb-4 flex size-12 items-center justify-center rounded-xl">
            <Search className="size-6" />
          </div>
          <div className="text-primary text-base font-medium">
            No providers match
          </div>
          <Button
            className="mt-4"
            onClick={() => {
              clear()
              onClearFilters()
            }}
            variant="outline"
          >
            Clear filters
          </Button>
        </CardContent>
      </Card>
    )
  }

  return (
    <Card>
      <CardContent className="p-0">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead className="w-8" />
              {head('provider', 'Provider', facet('type', 'Type'))}
              {shows('url') && head('url', 'Base URL')}
              {shows('credentials') &&
                head(
                  'credentials',
                  'Credentials',
                  facet('credentials', 'Credentials'),
                )}
              {shows('models') && head('models', 'Models')}
              <TableHead className="text-right">Actions</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody aria-busy={loading || undefined}>
            {loading && rows.length === 0 ? (
              [0, 1, 2, 3].map((i) => (
                <TableRow key={i}>
                  <TableCell colSpan={colSpan}>
                    <Sk h={14} w="60%" />
                  </TableCell>
                </TableRow>
              ))
            ) : sort.sorted.length === 0 ? (
              <TableRow>
                <TableCell
                  className="text-tertiary py-8 text-center"
                  colSpan={colSpan}
                >
                  No providers match these filters.
                </TableCell>
              </TableRow>
            ) : (
              sort.sorted.map((row) => {
                const isOpen = expanded.has(row.key)
                const name = row.provider?.name ?? row.driver?.name ?? row.key
                const description =
                  row.provider?.description ?? row.driver?.description ?? null
                const customBaseUrl = row.provider?.base_url ?? null
                const baseUrl =
                  customBaseUrl ?? row.driver?.default_base_url ?? null
                // Discovery needs a configured provider, a credential
                // (a stored key, workload identity, or the IAM role of
                // a driver with ambient auth), and a driver whose
                // list-models API Imbi can call.
                const canDiscover =
                  !!row.provider &&
                  row.provider.auth_kind !== 'none' &&
                  (row.provider.auth_kind !== 'iam' ||
                    (row.driver?.ambient_auth ?? false)) &&
                  (row.driver?.supports_discovery ?? false)
                return (
                  <Fragment key={row.key}>
                    <TableRow
                      className={cn(
                        'cursor-pointer',
                        !row.provider && 'text-tertiary',
                      )}
                      onClick={() => toggleExpanded(row.key)}
                    >
                      <TableCell className="pr-0">
                        <Button
                          aria-expanded={isOpen}
                          aria-label={`${isOpen ? 'Collapse' : 'Expand'} ${name}`}
                          className="size-6 p-0"
                          onClick={(e) => {
                            e.stopPropagation()
                            toggleExpanded(row.key)
                          }}
                          size="icon"
                          variant="ghost"
                        >
                          {isOpen ? (
                            <ChevronDown className="size-4" />
                          ) : (
                            <ChevronRight className="size-4" />
                          )}
                        </Button>
                      </TableCell>
                      <TableCell>
                        <div className="text-primary font-medium">{name}</div>
                        {description && (
                          <div className="text-tertiary max-w-sm truncate text-sm">
                            {description}
                          </div>
                        )}
                      </TableCell>
                      {shows('url') && (
                        <TableCell>
                          <BaseUrl custom={!!customBaseUrl} url={baseUrl} />
                        </TableCell>
                      )}
                      {shows('credentials') && (
                        <TableCell>
                          <CredentialsCell provider={row.provider} />
                        </TableCell>
                      )}
                      {shows('models') && (
                        <TableCell className="text-right">
                          {row.provider ? (
                            <span className="text-secondary font-mono text-sm tabular-nums">
                              {row.provider.enabled_model_count} /{' '}
                              {formatCount(row.provider.model_count)}
                            </span>
                          ) : (
                            <span className="text-tertiary">—</span>
                          )}
                        </TableCell>
                      )}
                      <TableCell
                        className="text-right"
                        onClick={(e) => e.stopPropagation()}
                      >
                        {row.provider ? (
                          <div className="flex items-center justify-end gap-1">
                            <Button
                              aria-label={`Edit ${name}`}
                              onClick={() => onEditProvider(row.provider!.id)}
                              size="sm"
                              variant="ghost"
                            >
                              <Pencil className="size-4" />
                            </Button>
                            <Button
                              aria-label={`Credentials for ${name}`}
                              onClick={() => onCredentials(row.provider!.id)}
                              size="sm"
                              variant="ghost"
                            >
                              <KeyRound className="size-4" />
                            </Button>
                            {canDiscover && (
                              <Button
                                aria-label={`Discover models from ${name}`}
                                onClick={() => onDiscover(row.provider!.id)}
                                size="sm"
                                variant="ghost"
                              >
                                <RefreshCw className="size-4" />
                              </Button>
                            )}
                            <Button
                              aria-label={`Add model to ${name}`}
                              onClick={() => onAddModel(row.provider!.id)}
                              size="sm"
                              variant="ghost"
                            >
                              <Plus className="size-4" />
                            </Button>
                          </div>
                        ) : (
                          <Button
                            onClick={() => onSetUpDriver(row.key)}
                            size="sm"
                            variant="outline"
                          >
                            Set up
                          </Button>
                        )}
                      </TableCell>
                    </TableRow>
                    {isOpen && (
                      <TableRow>
                        <TableCell
                          className="bg-secondary p-0"
                          colSpan={colSpan}
                        >
                          {row.provider ? (
                            <div className="px-6 py-3">
                              {row.models.length === 0 ? (
                                <p className="text-tertiary py-2 text-sm">
                                  No models configured for this provider yet.
                                </p>
                              ) : (
                                <div className="divide-tertiary divide-y">
                                  {row.models.map((model) => (
                                    <ModelRow
                                      isTogglePending={
                                        togglePendingId === model.id
                                      }
                                      key={model.id}
                                      model={model}
                                      onEditModel={onEditModel}
                                      onToggleModel={onToggleModel}
                                    />
                                  ))}
                                </div>
                              )}
                              <div className="mt-2 flex items-center gap-1">
                                <Button
                                  onClick={() => onAddModel(row.provider!.id)}
                                  size="sm"
                                  variant="ghost"
                                >
                                  <Plus className="mr-1.5 size-3.5" />
                                  Add model to {name}
                                </Button>
                                {canDiscover && (
                                  <Button
                                    onClick={() => onDiscover(row.provider!.id)}
                                    size="sm"
                                    variant="ghost"
                                  >
                                    <RefreshCw className="mr-1.5 size-3.5" />
                                    Import from {name}
                                  </Button>
                                )}
                              </div>
                            </div>
                          ) : (
                            <p className="text-tertiary px-6 py-4 text-sm">
                              This provider is not configured yet. Set it up to
                              add models under it.
                            </p>
                          )}
                        </TableCell>
                      </TableRow>
                    )}
                  </Fragment>
                )
              })
            )}
          </TableBody>
        </Table>
      </CardContent>
    </Card>
  )
}

const currency = new Intl.NumberFormat('en-US', {
  currency: 'USD',
  maximumFractionDigits: 0,
  style: 'currency',
})

/** The base URL, with the full URL in a tooltip. */
function BaseUrl({ custom, url }: { custom: boolean; url: null | string }) {
  const text = (
    <span
      className={cn(
        'block max-w-[16rem] truncate font-mono text-xs',
        custom ? 'text-secondary' : 'text-tertiary',
      )}
    >
      {url ?? '—'}
      {url && !custom && ' (default)'}
    </span>
  )
  return url ? <IconTooltip label={url}>{text}</IconTooltip> : text
}

function CredentialsCell({ provider }: CredentialsCellProps) {
  if (!provider) {
    return <StatusBadge status="neutral">Not configured</StatusBadge>
  }
  if (provider.auth_kind === 'iam') {
    return <Badge variant="info">IAM role</Badge>
  }
  if (provider.auth_kind === 'workload_identity') {
    return <Badge variant="info">Workload identity</Badge>
  }
  if (provider.has_credentials) {
    return (
      <span className="flex items-center gap-2">
        <StatusBadge status="success">Key set</StatusBadge>
        {provider.credential_hint && (
          <span className="text-tertiary font-mono text-xs">
            ••••{provider.credential_hint}
          </span>
        )}
      </span>
    )
  }
  return <StatusBadge status="warning">No key</StatusBadge>
}

const cents = new Intl.NumberFormat('en-US', {
  currency: 'USD',
  style: 'currency',
})

function ModelRow({
  isTogglePending,
  model,
  onEditModel,
  onToggleModel,
}: ModelRowProps) {
  const spend = spendVsCap(model)
  return (
    <div
      className={cn(
        'flex items-center gap-4 py-2',
        !model.enabled && 'opacity-55',
      )}
    >
      <div className="min-w-0 flex-1">
        <div className="text-primary text-sm font-medium">{model.name}</div>
        <div className="text-tertiary truncate font-mono text-xs">
          {model.model_id}
        </div>
      </div>
      <div className="flex shrink-0 flex-wrap items-center gap-1">
        <Badge variant={model.model_type === 'decision' ? 'info' : 'neutral'}>
          {model.model_type === 'decision' ? 'Decision' : 'Generative'}
        </Badge>
        {teamChips(model).map((chip) => (
          <Badge key={chip} variant="neutral">
            {chip}
          </Badge>
        ))}
      </div>
      <div className="flex shrink-0 items-center gap-2">
        <Switch
          aria-label={`${model.enabled ? 'Disable' : 'Enable'} ${model.name}`}
          checked={model.enabled}
          disabled={isTogglePending}
          onCheckedChange={(enabled) => onToggleModel(model, enabled)}
        />
        <span className="text-tertiary w-14 text-xs">
          {model.enabled ? 'Enabled' : 'Disabled'}
        </span>
      </div>
      <IconTooltip label="Spend this month (UTC) / monthly spend cap">
        <span
          className={cn(
            'w-40 shrink-0 text-right font-mono text-xs tabular-nums',
            spend.atCap ? 'text-danger' : 'text-tertiary',
          )}
        >
          {spend.text}
        </span>
      </IconTooltip>
      <Button
        aria-label={`Edit ${model.name}`}
        onClick={() => onEditModel(model.id)}
        size="sm"
        variant="ghost"
      >
        <Pencil className="size-4" />
      </Button>
    </div>
  )
}

// The API renders Decimal as a JSON string, so coerce before formatting.
function spendVsCap(model: AIModel): { atCap: boolean; text: string } {
  const cap = decimalToNumber(model.monthly_spend_cap)
  const spend = decimalToNumber(model.month_to_date_spend) ?? 0
  const capText = cap === null ? 'no cap' : `${currency.format(cap)}/mo`
  return {
    atCap: cap !== null && spend >= cap,
    text: `${cents.format(spend)} / ${capText}`,
  }
}

function teamChips(model: AIModel): string[] {
  if (model.access_scope === 'organization') return ['All teams']
  const names = model.allowed_teams.map((team) => team.name)
  if (names.length <= 2) return names
  return [names[0], names[1], `+${names.length - 2}`]
}
