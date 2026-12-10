import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'

// A Radix select item cannot have the empty string as its value. The
// NUL prefix keeps the sentinel apart from any real option value.
const NONE = '\u0000none'

/** `optional` adds a "None" option, which sets the value to ''. */
export function SelectField({
  id,
  label,
  onChange,
  optional = false,
  options,
  value,
}: {
  id: string
  label?: string
  onChange: (value: string) => void
  optional?: boolean
  options: { label: string; value: string }[]
  value: string
}) {
  return (
    <Select
      onValueChange={(v) => onChange(optional && v === NONE ? '' : v)}
      value={value}
    >
      <SelectTrigger aria-label={label} id={id}>
        <SelectValue placeholder="Choose…" />
      </SelectTrigger>
      <SelectContent>
        {optional && <SelectItem value={NONE}>None</SelectItem>}
        {options.map((o) => (
          <SelectItem key={o.value} value={o.value}>
            {o.label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}
