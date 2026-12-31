import { useEffect, useMemo } from 'react'

import {
  type PresenceMember,
  setPresence,
  subscribe,
  useRealtimeStore,
} from '@/lib/realtime'
import { useAuthStore } from '@/stores/authStore'

/** Subscribe to `topic` while the component is mounted. */
export function useTopic(topic: false | string) {
  useEffect(() => (topic ? subscribe(topic) : undefined), [topic])
}

const isEmpty = (m: PresenceMember) => !Object.values(m.state).some(Boolean)

/**
 * Send `state` as the presence of this tab on `topic`, and return the
 * other people there, each once. While the socket is down, nobody.
 */
export function usePresence<T extends object>(topic: false | string, state: T) {
  useTopic(topic)
  const sent = JSON.stringify(state)
  useEffect(() => {
    if (topic) setPresence(topic, JSON.parse(sent))
  }, [topic, sent])
  useEffect(
    () => () => {
      if (topic) setPresence(topic, null)
    },
    [topic],
  )
  const members = useRealtimeStore((s) => (topic ? s.presence[topic] : null))
  const me = useAuthStore((s) => s.getUsername())
  return useMemo(() => {
    const people = new Map<string, PresenceMember>()
    for (const member of members ?? []) {
      if (member.user === me) continue
      const found = people.get(member.user)
      // A state with content wins; else the latest.
      const wins =
        !found ||
        (isEmpty(found) !== isEmpty(member)
          ? isEmpty(found)
          : member.changed_at > found.changed_at)
      if (wins) people.set(member.user, member)
    }
    return [...people.values()]
  }, [members, me])
}
