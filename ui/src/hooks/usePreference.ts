import { useCallback, useMemo } from 'react'

import { useQuery, useQueryClient } from '@tanstack/react-query'

import { apiClient, ApiError } from '@/api/client'
import { isRecord } from '@/lib/json'
import { treatNotFoundAsNull } from '@/lib/queryHelpers'
import { queryKeys } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'
import { useAuthStore } from '@/stores/authStore'

/** The preference namespaces of the web UI (see imbi-api `preferences`). */
export type PreferenceNamespace = 'availability' | 'shortcuts' | 'ui'

interface Stored {
  value: unknown
  /** The stored version; 0 when the server has no value yet. */
  version: number
}

// Writes of one namespace go one at a time, so each sends the version
// that the one before it got back.
const queues = new Map<PreferenceNamespace, Promise<unknown>>()

// The last value the server sent or confirmed. A save applies its change
// to it, and reads the server again only on a conflict (409).
const confirmed = new Map<PreferenceNamespace, Stored>()

// The count of changes made here. A read that started before a change
// does not replace it.
const edits = new Map<PreferenceNamespace, number>()

// A change made here: `prior` is the value shown before it.
interface Change {
  apply: (raw: unknown) => unknown
  prior: unknown
}

// The changes made here that are not saved yet, oldest first. When a save
// finishes before the next one, the value shown is these changes applied
// to the saved value, so changes from elsewhere in it are kept.
const unsaved = new Map<PreferenceNamespace, Change[]>()

const path = (namespace: PreferenceNamespace) =>
  `/users/me/preferences/${namespace}`

// The keys in this browser are per user, so a different user who signs
// in here never gets (or saves) the values of the one before.
function userKey(namespace: PreferenceNamespace) {
  const user = useAuthStore.getState().getUsername()
  return user ? `preferences.${user}.${namespace}` : `preferences.${namespace}`
}

// The value in this browser: the last one saved or changed here. The
// next page load renders with it before the GET returns.
const cacheKey = userKey

// Set while a change made here is not saved on the server yet; it holds
// the server value that the change started from. A page load then saves
// the change made here on the server's value, so a reload right after a
// click keeps the click and keeps changes from other browsers.
const pendingKey = (namespace: PreferenceNamespace) =>
  `${userKey(namespace)}.pending`

/**
 * `local` (a change of `base`) applied to `server`: what `local` did not
 * change comes from `server`. Objects merge key by key; other values
 * that `local` changed replace the server's.
 */
export function rebase(
  base: unknown,
  local: unknown,
  server: unknown,
): unknown {
  if (JSON.stringify(local) === JSON.stringify(base)) return server
  if (!isRecord(base) || !isRecord(local) || !isRecord(server)) return local
  const merged: Record<string, unknown> = { ...server }
  for (const key of new Set([...Object.keys(base), ...Object.keys(local)])) {
    if (key in local) merged[key] = rebase(base[key], local[key], server[key])
    else delete merged[key]
  }
  return merged
}

/**
 * A preference of the signed-in user, kept by imbi-api so it is the same
 * in every browser. `parse` turns the stored value into `T` (defaults
 * for missing or bad fields). `update` shows the change at once and then
 * saves it; when another browser saved first, it reads the new value and
 * applies the change to it again.
 */
export function usePreference<T>(
  namespace: PreferenceNamespace,
  parse: (raw: unknown) => T,
): {
  isLoaded: boolean
  update: (apply: (current: T) => T) => Promise<void>
  value: T
} {
  const client = useQueryClient()
  const { data, isPlaceholderData } = useQuery({
    placeholderData: () => cached(namespace),
    queryFn: () => load(namespace),
    queryKey: queryKeys.preferences(namespace),
    staleTime: 60_000,
  })
  const update = useCallback(
    (apply: (current: T) => T) => {
      const key = queryKeys.preferences(namespace)
      // Show the change now, and keep it in this browser at once, so a
      // reload before the save below finishes still shows it. The save
      // confirms or replaces both.
      const old = client.getQueryData<Stored>(key) ?? cached(namespace)
      const prior = parse(old?.value ?? {})
      const next = apply(prior)
      client.setQueryData<Stored>(key, {
        value: next,
        version: old?.version ?? 0,
      })
      storage.setItem(cacheKey(namespace), JSON.stringify(next))
      edits.set(namespace, (edits.get(namespace) ?? 0) + 1)
      // Before the first read there is no base: a reload then reads the
      // server value, and does not write over changes from elsewhere.
      // The base gets the same shape (defaults) as the change, so the
      // defaults do not look like changes to `rebase`.
      const base = confirmed.get(namespace)
      if (base && storage.getItem(pendingKey(namespace)) === null)
        storage.setItem(
          pendingKey(namespace),
          JSON.stringify(parse(base.value)),
        )
      const change: Change = { apply: (raw) => apply(parse(raw)), prior }
      unsaved.set(namespace, [...(unsaved.get(namespace) ?? []), change])
      const done = () =>
        unsaved.set(
          namespace,
          (unsaved.get(namespace) ?? []).filter((c) => c !== change),
        )
      const run: Promise<void> = (queues.get(namespace) ?? Promise.resolve())
        .catch(() => undefined)
        .then(() => save(namespace, change.apply))
        .then(
          (body) => {
            done()
            // A newer change is queued: its save shows the final value.
            // Until then it stays pending on the value saved now, and the
            // value shown is the newer changes applied to the saved value.
            // A queued recovery save alone has nothing left to save.
            const queued = unsaved.get(namespace) ?? []
            if (queued.length > 0) {
              let shown: unknown = parse(body.value)
              for (const c of queued) {
                c.prior = shown
                shown = c.apply(shown)
              }
              client.setQueryData<Stored>(key, {
                value: shown,
                version: body.version,
              })
              storage.setItem(cacheKey(namespace), JSON.stringify(shown))
              storage.setItem(
                pendingKey(namespace),
                JSON.stringify(parse(body.value)),
              )
              return
            }
            keep(namespace, body)
            client.setQueryData<Stored>(key, body)
          },
          (error: unknown) => {
            done()
            // The server refused it: show the server's value again. A
            // request cut off (a reload) stays pending for the next load.
            // A newer change is queued: it keeps its value and pending
            // marker, and its save shows the final value.
            if (!(error instanceof ApiError)) throw error
            if (queues.get(namespace) === run) {
              storage.removeItem(pendingKey(namespace))
              // Do not wait: the read can queue a recovery save, which
              // must not wait for this save in turn.
              void client.invalidateQueries({ queryKey: key })
            }
            throw error
          },
        )
      queues.set(namespace, run)
      return run
    },
    [client, namespace, parse],
  )
  const value = useMemo(() => parse(data?.value ?? {}), [data, parse])
  // Loaded: a server value was read (a failed refetch keeps it), or a
  // change was made here. Not after a failed first read, which leaves
  // only the defaults.
  return { isLoaded: data !== undefined && !isPlaceholderData, update, value }
}

function cached(namespace: PreferenceNamespace): Stored | undefined {
  const raw = storage.getItem(cacheKey(namespace))
  if (raw === null) return undefined
  try {
    return { value: JSON.parse(raw), version: 0 }
  } catch {
    return undefined
  }
}

async function fetchStored(namespace: PreferenceNamespace): Promise<Stored> {
  const body = await treatNotFoundAsNull(() =>
    apiClient.get<Stored>(path(namespace)),
  )
  const stored = body
    ? { value: body.value, version: body.version }
    : { value: {}, version: 0 }
  confirmed.set(namespace, stored)
  return stored
}

/** Keep the saved `body` in this browser; nothing is pending now. */
function keep(namespace: PreferenceNamespace, body: Stored) {
  storage.setItem(cacheKey(namespace), JSON.stringify(body.value))
  storage.removeItem(pendingKey(namespace))
}

/** Read the value; first save one that this browser has not saved yet. */
async function load(namespace: PreferenceNamespace): Promise<Stored> {
  const edit = edits.get(namespace) ?? 0
  let body: Stored | undefined
  if (storage.getItem(pendingKey(namespace)) !== null) {
    try {
      // In the queue: a change made during this save goes after it.
      // Read the value and its base when the save starts, because the
      // saves before it can change both (or save the change already).
      const run = (queues.get(namespace) ?? Promise.resolve())
        .catch(() => undefined)
        .then(() => {
          // The value before the changes queued after this save: they
          // save themselves, and must not be saved twice.
          const local =
            unsaved.get(namespace)?.[0]?.prior ?? cached(namespace)?.value
          const pending = storage.getItem(pendingKey(namespace))
          const base = pending === null ? null : parseJson(pending)
          if (local === undefined || base === null) return undefined
          if (JSON.stringify(local) === JSON.stringify(base)) return undefined
          // Only the change made here: the server's value may have other
          // changes since `base`, for example from another browser.
          return save(namespace, (server) => rebase(base, local, server))
        })
      queues.set(namespace, run)
      body = await run
    } catch (error) {
      // The server refused the value: read its own instead.
      if (!(error instanceof ApiError)) throw error
    }
  }
  body ??= await fetchStored(namespace)
  // A change made during the read: its save shows the final value.
  if ((edits.get(namespace) ?? 0) !== edit)
    return {
      value: cached(namespace)?.value ?? body.value,
      version: body.version,
    }
  keep(namespace, body)
  return body
}

function parseJson(raw: string): unknown {
  try {
    return JSON.parse(raw)
  } catch {
    return null
  }
}

/** Apply `apply` to the stored value and save it; return the saved one. */
async function save(
  namespace: PreferenceNamespace,
  apply: (current: unknown) => unknown,
): Promise<Stored> {
  // Apply the change to the stored value, never to the shown one: that
  // already holds this change and maybe others not saved yet.
  let current = confirmed.get(namespace) ?? (await fetchStored(namespace))
  for (let attempt = 0; ; attempt++) {
    try {
      const body = await apiClient.put<Stored>(path(namespace), {
        value: apply(current.value),
        version: current.version,
      })
      const saved = { value: body.value, version: body.version }
      confirmed.set(namespace, saved)
      return saved
    } catch (error) {
      // 409: another browser or tab wrote first. Read and apply again.
      if (attempt >= 2 || !(error instanceof ApiError && error.status === 409))
        throw error
      current = await fetchStored(namespace)
    }
  }
}
