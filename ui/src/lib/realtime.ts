/**
 * The realtime channel of the tab (ADR 0023). All features share one
 * WebSocket. A feature subscribes to a topic with `useTopic`; an event
 * names what changed, and the queries of it read again through REST.
 */
import type { QueryClient, QueryKey } from '@tanstack/react-query'
import { create } from 'zustand'

import { queryKeys } from '@/lib/queryKeys'

export interface PresenceMember {
  changed_at: string
  state: Record<string, unknown>
  user: string
}

interface TopicType {
  /** All the queries of a topic: the keys for each refetch. */
  all: (...params: string[]) => QueryKey[]
  resources: Record<string, (...params: string[]) => QueryKey[]>
}

const initiative = (org: string, key: string, ...rest: string[]) =>
  queryKeys.initiatives(org, key, ...rest)

/** The invalidation bridge: topic type, then resource. */
const BRIDGE: Record<string, TopicType> = {
  initiative: {
    all: (org, key) => [initiative(org, key)],
    resources: {
      messages: (org, key) => [initiative(org, key, 'pm-runs')],
      // An applied proposal changes the initiative and its tickets.
      proposals: (org, key) => [
        initiative(org, key),
        queryKeys.tickets(org),
        queryKeys.ticket(org),
      ],
    },
  },
}

export const useRealtimeStore = create<{
  /** The socket was down for more than a few seconds. */
  paused: boolean
  presence: Record<string, PresenceMember[]>
  /** A component on the page uses a topic. */
  watching: boolean
}>(() => ({ paused: false, presence: {}, watching: false }))

export const SILENT_MS = 60_000
export const PAUSED_AFTER_MS = 5_000
export const FALLBACK_MS = 30_000
const MAX_BACKOFF_MS = 30_000
const UNAUTHORIZED = 4401

/** How many components use each topic. */
const topics = new Map<string, number>()
/** The presence state that this tab sends on each topic. */
const states = new Map<string, unknown>()

let socket: null | WebSocket = null
let options: null | {
  queryClient: QueryClient
  refreshToken: () => Promise<unknown>
  url: string
} = null
let attempts = 0
let silent: number | undefined
let retry: number | undefined
let pause: number | undefined
let fallback: number | undefined

/** Read again the queries of `topic`, or those of one resource. */
function refetch(topic: string, resource?: string) {
  const [type, ...params] = topic.split(':')
  const entry = BRIDGE[type]
  const keys = resource ? entry?.resources[resource] : entry?.all
  for (const queryKey of keys?.(...params) ?? [])
    void options?.queryClient.invalidateQueries({ queryKey })
}

function send(message: object) {
  if (socket?.readyState === WebSocket.OPEN)
    socket.send(JSON.stringify(message))
}

const refetchAll = () => [...topics.keys()].forEach((t) => refetch(t))

export function setPresence(topic: string, state: unknown) {
  if (state === null) states.delete(topic)
  else states.set(topic, state)
  send({ state, topic, type: 'presence' })
}

export function subscribe(topic: string) {
  const count = topics.get(topic) ?? 0
  topics.set(topic, count + 1)
  if (!count) send({ topic, type: 'subscribe' })
  useRealtimeStore.setState({ watching: true })
  return () => {
    const left = (topics.get(topic) ?? 1) - 1
    if (left) return void topics.set(topic, left)
    topics.delete(topic)
    states.delete(topic)
    send({ topic, type: 'unsubscribe' })
    useRealtimeStore.setState((s) => {
      const { [topic]: _, ...presence } = s.presence
      return { presence, watching: topics.size > 0 }
    })
  }
}

function alive() {
  window.clearTimeout(silent)
  // A connection can die with no close event.
  silent = window.setTimeout(() => lost(0), SILENT_MS)
}

function dropSocket() {
  if (!socket) return
  socket.onclose = socket.onmessage = socket.onopen = null
  socket.close()
  socket = null
}

/** The socket is gone: show it, poll, and connect again. */
function lost(code: number) {
  if (!socket) return
  dropSocket()
  window.clearTimeout(silent)
  useRealtimeStore.setState({ presence: {} })
  pause ??= window.setTimeout(
    () => useRealtimeStore.setState({ paused: true }),
    PAUSED_AFTER_MS,
  )
  fallback ??= window.setInterval(refetchAll, FALLBACK_MS)
  // A random part, so that the tabs do not all come back at once.
  const backoff = Math.min(1000 * 2 ** attempts++, MAX_BACKOFF_MS)
  const again = () => {
    retry = window.setTimeout(open, backoff * (0.5 + Math.random()))
  }
  if (code === UNAUTHORIZED) void options?.refreshToken().then(again, again)
  else again()
}

function onMessage(data: string) {
  const message = JSON.parse(data) as {
    members?: PresenceMember[]
    resource?: string
    topic: string
    type: string
  }
  const { topic, type } = message
  if (type === 'invalidate') refetch(topic, message.resource)
  else if (type === 'presence' && topics.has(topic))
    useRealtimeStore.setState((s) => ({
      presence: { ...s.presence, [topic]: message.members ?? [] },
    }))
  else if (type === 'subscribed') {
    // A change can fall between the read and the subscription.
    refetch(topic)
    if (states.has(topic))
      send({ state: states.get(topic), topic, type: 'presence' })
  }
}

function open() {
  window.clearTimeout(retry)
  if (!options || socket) return
  const ws = new WebSocket(options.url)
  socket = ws
  alive()
  ws.onmessage = (event) => {
    // The first message shows that the server took the socket.
    attempts = 0
    stopFallback()
    useRealtimeStore.setState({ paused: false })
    alive()
    onMessage(event.data as string)
  }
  ws.onopen = () => {
    for (const topic of topics.keys()) send({ topic, type: 'subscribe' })
  }
  ws.onclose = (event) => lost(event.code)
}

function stopFallback() {
  window.clearTimeout(pause)
  window.clearInterval(fallback)
  pause = fallback = undefined
}

const onOffline = () => lost(0)
const onOnline = () => open()
const onVisible = () => {
  if (!document.hidden) refetchAll()
}

/** Open the socket of the tab. Return the function that closes it. */
export function connect(next: NonNullable<typeof options>) {
  options = next
  window.addEventListener('offline', onOffline)
  window.addEventListener('online', onOnline)
  document.addEventListener('visibilitychange', onVisible)
  open()
  return () => {
    window.removeEventListener('offline', onOffline)
    window.removeEventListener('online', onOnline)
    document.removeEventListener('visibilitychange', onVisible)
    options = null
    dropSocket()
    stopFallback()
    for (const timer of [silent, retry]) window.clearTimeout(timer)
    attempts = 0
    useRealtimeStore.setState({ paused: false, presence: {} })
  }
}
