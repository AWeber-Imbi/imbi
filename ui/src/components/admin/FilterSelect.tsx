import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'

/**
 * A toolbar filter: an app Select with "<label>: Any" and the options
 * as [value, text] pairs. The empty value means Any.
 */
export function FilterSelect({
  any = true,
  label,
  onChange,
  options,
  value,
}: {
  /** Offer an empty "Any" option. */
  any?: boolean
  label: string
  onChange: (value: string) => void
  options: readonly (readonly string[])[]
  value: string
}) {
  return (
    <Select
      onValueChange={(v) => onChange(v === ANY ? '' : v)}
      value={value || ANY}
    >
      <SelectTrigger aria-label={label} className="h-9 w-auto min-w-40">
        <SelectValue>
          {/* A picked value keeps its label, so the filter stays named. */}
          {any
            ? `${label}: ${options.find(([v]) => v === value)?.[1] ?? 'Any'}`
            : undefined}
        </SelectValue>
      </SelectTrigger>
      <SelectContent>
        {any && <SelectItem value={ANY}>{label}: Any</SelectItem>}
        {options.map(([v, text]) => (
          <SelectItem key={v} value={v}>
            {text}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}

// Radix Select cannot hold an empty value, so "Any" has its own.
const ANY = '__any__'
