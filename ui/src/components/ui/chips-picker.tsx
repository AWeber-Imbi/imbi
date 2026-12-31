import { X } from 'lucide-react'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Combobox, type ComboboxOption } from '@/components/ui/combobox'

/** Chosen values as chips, and a search that adds one. */
export function ChipsPicker({
  creatable,
  disabled,
  id,
  onChange,
  options,
  placeholder,
  value,
}: {
  /** The person can also add a typed value. */
  creatable?: boolean
  disabled?: boolean
  id?: string
  onChange: (value: string[]) => void
  options: readonly ComboboxOption[]
  placeholder?: string
  value: string[]
}) {
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      {value.map((v) => {
        const label = options.find((o) => o.value === v)?.label ?? v
        return (
          <Badge className="gap-1 pr-1" key={v} variant="neutral">
            {label}
            {!disabled && (
              <Button
                aria-label={`Remove ${label}`}
                className="size-4 [&_svg]:size-3"
                onClick={() => onChange(value.filter((x) => x !== v))}
                size="icon"
                type="button"
                variant="ghost"
              >
                <X />
              </Button>
            )}
          </Badge>
        )
      })}
      <Combobox
        className="h-8 w-56"
        creatable={creatable}
        disabled={disabled}
        id={id}
        onChange={(v) => v && !value.includes(v) && onChange([...value, v])}
        options={options.filter((o) => !value.includes(o.value))}
        placeholder={placeholder}
        value=""
      />
    </div>
  )
}
