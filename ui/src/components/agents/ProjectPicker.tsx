import { useState } from 'react'

import { useQuery } from '@tanstack/react-query'
import { Check, Search, X } from 'lucide-react'

import { getProjectsSlim } from '@/api/endpoints'
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command'
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover'
import { cn } from '@/lib/utils'

/** Projects as chips and a search that adds one. */
export function ProjectPicker({
  disabled,
  id,
  isOpen,
  onChange,
  orgSlug,
  value,
}: {
  disabled?: boolean
  id: string
  isOpen: boolean
  onChange: (ids: string[]) => void
  orgSlug: string
  value: string[]
}) {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const { data: projectList = [] } = useQuery({
    enabled: !!orgSlug && isOpen,
    queryFn: ({ signal }) => getProjectsSlim(orgSlug, signal),
    queryKey: ['projects', orgSlug, 'slim'],
  })
  const selected = value
    .map((pid) => projectList.find((p) => p.id === pid))
    .filter((p) => !!p)
  const q = query.trim().toLowerCase()
  const matches = projectList
    .filter((p) => !p.archived && (!q || p.slug.includes(q)))
    .sort((a, b) => a.slug.localeCompare(b.slug))
  const toggle = (pid: string) => {
    if (disabled) return
    onChange(
      value.includes(pid) ? value.filter((x) => x !== pid) : [...value, pid],
    )
  }
  return (
    <div className="border-input bg-primary flex min-h-9 flex-wrap items-center gap-1 rounded-md border px-1.5 py-1">
      {selected.map((p) => (
        <span
          className="bg-secondary inline-flex h-6 items-center gap-1 rounded-sm pr-1 pl-2 font-mono text-[12.5px]"
          key={p.id}
        >
          {p.slug}
          <button
            aria-label={`Remove project ${p.slug}`}
            className="text-tertiary hover:text-primary flex size-4.5 items-center justify-center rounded disabled:pointer-events-none disabled:opacity-50"
            disabled={disabled}
            onClick={() => toggle(p.id)}
            type="button"
          >
            <X className="size-3" />
          </button>
        </span>
      ))}
      <Popover
        modal
        onOpenChange={(next) => {
          setOpen(next)
          if (!next) setQuery('')
        }}
        open={open}
      >
        <PopoverTrigger asChild>
          <button
            aria-expanded={open}
            aria-haspopup="listbox"
            className="text-tertiary flex h-6.5 min-w-20 flex-1 items-center gap-1.5 px-1 text-left text-sm disabled:cursor-not-allowed disabled:opacity-50"
            disabled={disabled}
            id={id}
            type="button"
          >
            <Search aria-hidden className="size-3.5 shrink-0" />
            {selected.length ? 'Add project' : 'Search projects'}
          </button>
        </PopoverTrigger>
        <PopoverContent
          align="start"
          className="w-(--radix-popover-trigger-width) min-w-72 p-0"
        >
          <Command shouldFilter={false}>
            <CommandInput
              onValueChange={setQuery}
              placeholder="Search projects"
              value={query}
            />
            <CommandList className="max-h-75">
              <CommandEmpty>No projects match.</CommandEmpty>
              <CommandGroup>
                {matches.map((p) => (
                  <CommandItem
                    aria-checked={value.includes(p.id)}
                    key={p.id}
                    onSelect={() => toggle(p.id)}
                    value={p.id}
                  >
                    <Check
                      aria-hidden
                      className={cn(
                        'size-3.5 shrink-0',
                        !value.includes(p.id) && 'invisible',
                      )}
                    />
                    <span className="font-mono text-[12.5px]">{p.slug}</span>
                    <span className="text-tertiary ml-auto text-[11.5px]">
                      {p.project_types[0]?.name}
                    </span>
                  </CommandItem>
                ))}
              </CommandGroup>
            </CommandList>
          </Command>
        </PopoverContent>
      </Popover>
    </div>
  )
}
