import { useCallback, useMemo } from 'react'

import { useQuery, useQueryClient } from '@tanstack/react-query'

import { apiClient, ApiError } from '@/api/client'
import { treatNotFoundAsNull } from '@/lib/queryHelpers'
import { queryKeys } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'

/** The preference namespaces of the web UI (see imbi-api `preferences`). */
export type PreferenceNamespace = 'shortcuts' | 'ui'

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

const path = (namespace: PreferenceNamespace) =>
  `/users/me/preferences/${namespace}`

// The value in this browser: the last one saved or changed here. The
// next page load renders with it before the GET returns.
const cacheKey = (namespace: PreferenceNamespace) => `preferences.${namespace}`

// Set while a change made here is not saved on the server yet. A page
// load then saves the value of this browser instead of reading the
// server's older one, so a reload right after a click keeps the click.
const pendingKey = (namespace: PreferenceNamespace) =>
  `preferences.${namespace}.pending`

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
  const { data, isFetched } = useQuery({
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
      const next = apply(parse(old?.value ?? {}))
      client.setQueryData<Stored>(key, {
        value: next,
        version: old?.version ?? 0,
      })
      storage.setItem(cacheKey(namespace), JSON.stringify(next))
      storage.setItem(pendingKey(namespace), '1')
      const run: Promise<void> = (queues.get(namespace) ?? Promise.resolve())
        .catch(() => undefined)
        .then(() => save(namespace, (raw) => apply(parse(raw))))
        .then(
          (body) => {
            // A newer change is queued: its save shows the final value.
            if (queues.get(namespace) !== run) return
            keep(namespace, body)
            client.setQueryData<Stored>(key, body)
          },
          async (error: unknown) => {
            // The server refused it: show the server's value again. A
            // request cut off (a reload) stays pending for the next load.
            if (!(error instanceof ApiError)) throw error
            storage.removeItem(pendingKey(namespace))
            await client.invalidateQueries({ queryKey: key })
            throw error
          },
        )
      queues.set(namespace, run)
      return run
    },
    [client, namespace, parse],
  )
  const value = useMemo(() => parse(data?.value ?? {}), [data, parse])
  return { isLoaded: isFetched, update, value }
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
  const local = cached(namespace)
  let body: Stored | undefined
  if (local && storage.getItem(pendingKey(namespace)) !== null) {
    try {
      body = await save(namespace, () => local.value)
    } catch (error) {
      // The server refused the value: read its own instead.
      if (!(error instanceof ApiError)) throw error
    }
  }
  body ??= await fetchStored(namespace)
  keep(namespace, body)
  return body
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
