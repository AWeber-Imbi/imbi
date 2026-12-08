import { Settings } from 'lucide-react'

import { useStoredState } from '@/components/agents/useStoredState'
import { Button } from '@/components/ui/button'
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { IconTooltip } from '@/components/ui/tooltip'

/** A cog that shows or hides the optional columns of a table. */
export function ColumnPicker({
  columns,
  hidden,
  onChange,
}: {
  /** The optional columns as [key, label] pairs. */
  columns: [string, string][]
  hidden: string[]
  onChange: (hidden: string[]) => void
}) {
  return (
    <DropdownMenu modal={false}>
      <IconTooltip label="Columns">
        <DropdownMenuTrigger asChild>
          <Button
            aria-label="Columns"
            className="size-9"
            size="icon"
            variant="outline"
          >
            <Settings className="size-4" />
          </Button>
        </DropdownMenuTrigger>
      </IconTooltip>
      <DropdownMenuContent align="end" className="w-48">
        <DropdownMenuLabel className="text-tertiary text-xs">
          Columns
        </DropdownMenuLabel>
        {columns.map(([key, label]) => (
          <DropdownMenuCheckboxItem
            checked={!hidden.includes(key)}
            key={key}
            onCheckedChange={(shown) =>
              onChange(
                shown ? hidden.filter((k) => k !== key) : [...hidden, key],
              )
            }
            onSelect={(e) => e.preventDefault()}
          >
            {label}
          </DropdownMenuCheckboxItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

/**
 * The columns of a table that the user hid, kept in localStorage under
 * `columns.<table>` so the choice survives navigation and reloads.
 */
export function useHiddenColumns(
  table: string,
  /** The columns hidden until the user picks. */
  byDefault: string[] = [],
): [string[], (next: string[]) => void] {
  return useStoredState<string[]>(`columns.${table}`, byDefault, (raw) =>
    Array.isArray(raw)
      ? raw.filter((v): v is string => typeof v === 'string')
      : undefined,
  )
}
