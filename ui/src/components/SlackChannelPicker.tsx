import { useQuery } from '@tanstack/react-query'

import { listSlackChannels } from '@/api/endpoints'
import { ChipsPicker } from '@/components/ui/chips-picker'
import { Combobox, type ComboboxOption } from '@/components/ui/combobox'
import { queryKeys } from '@/lib/queryKeys'

// The list has only public channels, and it can fail to load (no Slack, no
// permission). So every picker also takes a typed channel name or ID.

/** The name of a stored channel, or the stored value when it is not listed. */
export function SlackChannelName({
  orgSlug,
  value,
}: {
  orgSlug: string
  value: string
}) {
  // A stored name reads well without the list, so only an ID loads it.
  const { idOf, options } = useSlackChannels(orgSlug, CHANNEL_ID.test(value))
  const id = idOf(value)
  return options.find((o) => o.value === id)?.label ?? value
}

/** Picks one channel. It gives the channel ID, or the typed text. */
export function SlackChannelPicker({
  disabled,
  extraOptions = [],
  id,
  onChange,
  orgSlug,
  placeholder = 'Choose or type a channel…',
  value,
}: {
  disabled?: boolean
  /** More values to offer, such as workflow references. */
  extraOptions?: ComboboxOption[]
  id?: string
  onChange: (value: string) => void
  orgSlug: string
  placeholder?: string
  value: string
}) {
  const { idOf, options } = useSlackChannels(orgSlug)
  const all = [...extraOptions, ...options]
  return (
    <Combobox
      creatable
      disabled={disabled}
      id={id}
      onChange={(next) => onChange(bare(next))}
      // The "None" option clears the field.
      options={value ? [{ label: 'None', value: '' }, ...all] : all}
      placeholder={placeholder}
      value={idOf(value)}
    />
  )
}

/** Picks several channels. It gives channel IDs, or the typed text. */
export function SlackChannelsPicker({
  id,
  onChange,
  orgSlug,
  value,
}: {
  id?: string
  onChange: (value: string[]) => void
  orgSlug: string
  value: string[]
}) {
  const { idOf, options } = useSlackChannels(orgSlug)
  return (
    <ChipsPicker
      creatable
      id={id}
      // "ops" and "#ops" are one channel, so drop the second after cleanup.
      onChange={(next) =>
        onChange([...new Set(next.map((v) => idOf(bare(v))))])
      }
      options={options}
      placeholder="Choose or type a channel…"
      value={value.map(idOf)}
    />
  )
}

const CHANNEL_ID = /^[CG][A-Z0-9]{8,}$/

/** A typed channel without spaces around it and without its `#`. */
const bare = (value: string) => value.trim().replace(/^#/, '')

// shortcut: the menu renders every channel; virtualize it if a workspace
// with thousands of channels makes it slow.
function useSlackChannels(orgSlug: string, enabled = true) {
  const { data } = useQuery({
    enabled: enabled && !!orgSlug,
    queryFn: ({ signal }) => listSlackChannels(orgSlug, signal),
    queryKey: queryKeys.slackChannels(orgSlug),
    retry: false,
    retryOnMount: false,
    staleTime: 5 * 60_000,
  })
  const channels = data?.channels ?? []
  return {
    /** The ID of a stored value that is a listed ID or name. */
    idOf: (value: string) =>
      channels.find((c) => c.id === value || c.name === value.replace(/^#/, ''))
        ?.id ?? value,
    options: channels.map((c) => ({ label: `#${c.name}`, value: c.id })),
  }
}
