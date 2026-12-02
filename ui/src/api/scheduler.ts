import { ApiClient } from '@/api/client'
import type { PatchOperation } from '@/types'
import type {
  DryRun,
  ScheduledRun,
  ScheduledTask,
  ScheduledTaskCreate,
} from '@/types/scheduler'

// imbi-scheduler is on the same origin as the UI: Caddy strips /scheduler
// and the scheduler mounts its routes under /api. It takes the same bearer
// token as imbi-api.
// ponytail: fixed same-origin path like api/assistant.ts; inject it next to
// IMBI_API_URL if the UI ever runs cross-origin from the scheduler.
const client = new ApiClient('/scheduler/api')

// A task slug is unique only in each organization, so every call that names
// a task also names the selected organization. The scheduler falls back to
// the system job (no organization) with the slug.
const task = (slug: string, organization: string, action = '') =>
  `/tasks/${encodeURIComponent(slug)}${action}?organization=${encodeURIComponent(organization)}`

export const listScheduledTasks = (
  filter: { include_unscoped?: boolean; organization: string },
  signal?: AbortSignal,
) => client.get<ScheduledTask[]>('/tasks', filter, signal)

export const getScheduledTask = (
  slug: string,
  organization: string,
  signal?: AbortSignal,
) => client.get<ScheduledTask>(task(slug, organization), undefined, signal)

export const createScheduledTask = (body: ScheduledTaskCreate) =>
  client.post<ScheduledTask>('/tasks', body)

export const patchScheduledTask = (
  slug: string,
  organization: string,
  body: PatchOperation[],
) => client.patch<ScheduledTask>(task(slug, organization), body)

export const deleteScheduledTask = (slug: string, organization: string) =>
  client.delete<void>(task(slug, organization))

export const pauseScheduledTask = (slug: string, organization: string) =>
  client.post<ScheduledTask>(task(slug, organization, '/pause'))

export const resumeScheduledTask = (slug: string, organization: string) =>
  client.post<ScheduledTask>(task(slug, organization, '/resume'))

export const runScheduledTask = (slug: string, organization: string) =>
  client.post<ScheduledRun>(task(slug, organization, '/run'))

export const dryRunScheduledTask = (
  slug: string,
  organization: string,
  signal?: AbortSignal,
) =>
  client.post<DryRun>(task(slug, organization, '/dry-run'), undefined, signal)

export const listScheduledTaskRuns = (
  slug: string,
  organization: string,
  limit: number,
  signal?: AbortSignal,
) =>
  client.get<ScheduledRun[]>(
    `/tasks/${encodeURIComponent(slug)}/runs`,
    { limit, organization },
    signal,
  )
