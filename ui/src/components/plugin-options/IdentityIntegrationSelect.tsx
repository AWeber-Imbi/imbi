import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import type { Integration } from '@/types'

interface IdentityIntegrationSelectProps {
  disabled?: boolean
  /** The serving Integration; "Same Integration" already covers it. */
  excludeSlug?: string
  id?: string
  integrations: Integration[]
  label: string
  onChange: (slug: null | string) => void
  value: null | string | undefined
}

// Radix Select does not allow an empty item value.
const DEFAULT_VALUE = '__default__'

// Picks the Integration whose per-user identity powers a capability call.
// Lists the org's Integrations with an enabled `identity` capability. No
// value means the API fallback: the serving Integration, when it has
// `identity` enabled.
export function IdentityIntegrationSelect({
  disabled = false,
  excludeSlug,
  id,
  integrations,
  label,
  onChange,
  value,
}: IdentityIntegrationSelectProps) {
  const identities = integrations.filter(
    (i) => i.slug !== excludeSlug && i.capabilities.identity?.enabled,
  )
  return (
    <Select
      disabled={disabled}
      onValueChange={(v) => onChange(v === DEFAULT_VALUE ? null : v)}
      value={value || DEFAULT_VALUE}
    >
      <SelectTrigger aria-label={label} className="h-9 max-w-90" id={id}>
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={DEFAULT_VALUE}>
          Same Integration (default)
        </SelectItem>
        {identities.map((i) => (
          <SelectItem key={i.slug} value={i.slug}>
            {i.name}
          </SelectItem>
        ))}
        {/* Keep a stored value visible even when it no longer qualifies. */}
        {value && !identities.some((i) => i.slug === value) && (
          <SelectItem value={value}>{value}</SelectItem>
        )}
      </SelectContent>
    </Select>
  )
}
