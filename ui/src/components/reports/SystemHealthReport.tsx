// Reports › System Health: the datastores and services of this Imbi,
// and the Iggy topics. Platform administrators only
// (`admin:dashboard:read`).

import { useQuery } from '@tanstack/react-query'
import {
  ArrowLeftRight,
  Box,
  CalendarClock,
  Database,
  GitFork,
  Hash,
  type LucideIcon,
  Plug,
  Sparkles,
  Waypoints,
  Webhook,
  Workflow,
  Zap,
} from 'lucide-react'

import { getDashboardStatus } from '@/api/endpoints'
import { IggyTopicsCard } from '@/components/admin/IggyTopicsCard'
import { Card } from '@/components/ui/card'
import { Sk } from '@/components/ui/skeleton'
import type { DatastoreStatus, ServiceStatus } from '@/types'

// Icons keyed by the name the dashboard status endpoint returns.
const DATASTORE_ICONS: Record<string, LucideIcon> = {
  ClickHouse: Database,
  Iggy: Waypoints,
  PostgreSQL: GitFork,
  Valkey: Zap,
}

const SERVICE_ICONS: Record<string, LucideIcon> = {
  API: Webhook,
  Assistant: Sparkles,
  Gateway: ArrowLeftRight,
  MCP: Plug,
  Scheduler: CalendarClock,
  Slackbot: Hash,
  Workflows: Workflow,
}

// fallow-ignore-next-line complexity
export function SystemHealthReport() {
  const { data, isError, isLoading } = useQuery({
    queryFn: ({ signal }) => getDashboardStatus(signal),
    queryKey: ['system-health', 'status'],
    refetchInterval: 15_000,
    staleTime: 10_000,
  })
  const loading = isLoading && !data
  const note = loading
    ? 'checking…'
    : isError || !data
      ? 'unavailable'
      : `checked ${relativeTime(data.checked_at)}`

  return (
    <div className="flex flex-col gap-6">
      <div className="grid grid-cols-1 items-start gap-6 lg:grid-cols-2">
        <Card className="overflow-hidden p-0">
          <CardHeader note={note} title="Datastores" />
          <div className="flex flex-col gap-2 p-3">
            {loading
              ? [0, 1, 2].map((i) => <RowSkeleton key={i} />)
              : (data?.datastores ?? []).map((ds) => (
                  <DatastoreRow ds={ds} key={ds.name} />
                ))}
          </div>
        </Card>
        <Card className="overflow-hidden p-0">
          <CardHeader note={note} title="Services" />
          <div className="divide-tertiary divide-y">
            {loading
              ? [0, 1, 2, 3].map((i) => <RowSkeleton key={i} />)
              : (data?.services ?? []).map((s) => (
                  <ServiceRow key={s.name} service={s} />
                ))}
          </div>
        </Card>
      </div>
      <IggyTopicsCard />
    </div>
  )
}

function CardHeader({ note, title }: { note: string; title: string }) {
  return (
    <div className="border-tertiary flex items-center gap-2.5 border-b px-4 py-3">
      <span className="flex-1 text-[15px] font-semibold">{title}</span>
      <span className="text-tertiary text-xs">{note}</span>
    </div>
  )
}

// fallow-ignore-next-line complexity
function DatastoreRow({ ds }: { ds: DatastoreStatus }) {
  const Icon = DATASTORE_ICONS[ds.name] ?? Box
  const ok = ds.status === 'ok'
  return (
    <div className="bg-secondary flex items-center gap-3 rounded-md px-2.5 py-2.5">
      <span
        className={`${ok ? 'bg-success text-success' : 'bg-danger text-danger'} flex size-7.5 shrink-0 items-center justify-center rounded-md`}
      >
        <Icon className="size-3.75" />
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <span className="text-[13px] font-semibold">{ds.name}</span>
          <StatusDot ok={ok} size={7} />
        </div>
        <span className="text-tertiary font-mono text-[11px]">{ds.role}</span>
      </div>
      <div className="text-right">
        <div className="font-mono text-xs font-semibold">
          {ok && ds.latency_ms != null ? `${ds.latency_ms} ms` : '—'}
        </div>
        {ok && ds.size_bytes != null && (
          <div className="text-tertiary font-mono text-[11px]">
            {ds.total_bytes != null
              ? `${formatBytes(ds.size_bytes)} of ${formatBytes(ds.total_bytes)}`
              : formatBytes(ds.size_bytes)}
          </div>
        )}
      </div>
    </div>
  )
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  const units = ['KiB', 'MiB', 'GiB', 'TiB']
  let value = bytes / 1024
  let i = 0
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024
    i++
  }
  return `${value.toFixed(1)} ${units[i]}`
}

function relativeTime(iso: string): string {
  const secs = Math.max(
    0,
    Math.round((Date.now() - new Date(iso).getTime()) / 1000),
  )
  if (secs < 60) return `${secs}s ago`
  const mins = Math.round(secs / 60)
  if (mins < 60) return `${mins}m ago`
  return `${Math.round(mins / 60)}h ago`
}

function RowSkeleton() {
  return (
    <div aria-busy className="flex items-center gap-3 px-3 py-2.5">
      <Sk h={24} r={6} w={24} />
      <Sk className="flex-1" h={11} />
      <Sk h={11} w={48} />
    </div>
  )
}

// fallow-ignore-next-line complexity
function ServiceRow({ service }: { service: ServiceStatus }) {
  const Icon = SERVICE_ICONS[service.name] ?? Box
  const up = service.status === 'up'
  return (
    <div className="flex items-center gap-2.5 px-4 py-2.5">
      <Icon className="text-tertiary size-3.75" />
      <span className="flex-1 text-[13.5px]">{service.name}</span>
      {service.version && (
        <span className="text-tertiary font-mono text-[11px]">
          v{service.version}
        </span>
      )}
      <StatusDot ok={up} />
      <span
        className={`${up ? 'text-success' : 'text-danger'} text-xs font-medium`}
      >
        {up ? 'Up' : 'Down'}
      </span>
    </div>
  )
}

function StatusDot({ ok = true, size = 8 }: { ok?: boolean; size?: number }) {
  return (
    <span
      className={`${ok ? 'bg-success' : 'bg-danger'} inline-block shrink-0 rounded-full`}
      style={{
        boxShadow: `0 0 0 3px ${ok ? 'var(--ds-bg-success)' : 'var(--ds-bg-danger)'}`,
        height: size,
        width: size,
      }}
    />
  )
}
