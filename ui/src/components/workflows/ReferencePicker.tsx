import { type ChangeEvent, type UIEvent, useRef, useState } from 'react'

import { Braces, Hash } from 'lucide-react'

import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command'
import { Input } from '@/components/ui/input'
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover'
import { Textarea } from '@/components/ui/textarea'
import { cn } from '@/lib/utils'

import {
  insertReference,
  type ReferenceGroup,
  templateParts,
} from './references'
import { hasTemplate } from './schemaFields'
import { Token } from './StepTile'

type TextElement = HTMLInputElement | HTMLTextAreaElement

export function TemplateInput({
  className,
  groups,
  id,
  multiline,
  onChange,
  value,
}: {
  className?: string
  groups: ReferenceGroup[]
  id: string
  multiline: boolean
  onChange: (value: string) => void
  value: string
}) {
  const element = useRef<null | TextElement>(null)
  const selected = useRef(false)
  const insert = (path: string) => {
    const target = element.current
    const next = insertReference(
      value,
      path,
      target && selected.current
        ? [
            target.selectionStart ?? value.length,
            target.selectionEnd ?? value.length,
          ]
        : null,
    )
    onChange(next.value)
    requestAnimationFrame(() => {
      target?.focus()
      target?.setSelectionRange(next.caret, next.caret)
    })
  }
  const overlay = useRef<HTMLDivElement>(null)
  // While the field does not have the focus, chips with the titles of
  // the steps cover its text. The field stays in place, so a click, a
  // label, and a screen reader still reach it.
  const chips = hasTemplate(value)
  const props = {
    className: cn(
      groups.length > 0 && !multiline && 'pr-10',
      chips && 'peer not-focus:text-transparent',
      className,
    ),
    id,
    onChange: (event: ChangeEvent<TextElement>) => onChange(event.target.value),
    onScroll: (event: UIEvent<TextElement>) => {
      if (overlay.current)
        overlay.current.scrollTop = event.currentTarget.scrollTop
    },
    onSelect: () => {
      selected.current = true
    },
    ref: (node: null | TextElement) => {
      element.current = node
    },
    value,
  }
  return (
    <div className="relative">
      {multiline ? <Textarea {...props} rows={8} /> : <Input {...props} />}
      {chips && (
        <div
          aria-hidden
          className={cn(
            'pointer-events-none absolute inset-0 overflow-hidden border border-transparent px-3 py-2 text-sm peer-focus:hidden',
            multiline
              ? 'leading-6 whitespace-pre-wrap'
              : 'flex items-center gap-1 whitespace-pre',
            groups.length > 0 && !multiline && 'mr-9',
            className,
          )}
          ref={overlay}
        >
          {templateParts(value, groups).map((part, i) =>
            part.template ? (
              <Token key={i}>{part.text}</Token>
            ) : (
              <span key={i}>{part.text}</span>
            ),
          )}
        </div>
      )}
      {groups.length > 0 && (
        <ReferencePicker groups={groups} onPick={insert} text={multiline} />
      )}
    </div>
  )
}

function GroupHeading({ group }: { group: ReferenceGroup }) {
  return (
    <span className="flex items-center gap-1.5">
      <span className="truncate">{group.title}</span>
      {group.mayNotRun && (
        <span
          className="bg-amber-bg text-amber-text rounded-sm px-1 text-[10px]"
          title="This step is not on every path to this one, so its values can be empty."
        >
          may not run
        </span>
      )}
    </span>
  )
}

function ReferencePicker({
  groups,
  onPick,
  text,
}: {
  groups: ReferenceGroup[]
  onPick: (path: string) => void
  /** A text button level with the label, not an icon in the field. */
  text: boolean
}) {
  const [open, setOpen] = useState(false)
  return (
    <Popover onOpenChange={setOpen} open={open}>
      <PopoverTrigger asChild>
        {text ? (
          <button
            className="text-secondary hover:text-primary absolute right-0 bottom-full mb-1.5 flex items-center gap-1.5 text-xs"
            type="button"
          >
            <Hash className="size-3.5" />
            Insert value
          </button>
        ) : (
          <button
            aria-label="Insert a reference"
            className="text-tertiary hover:bg-secondary hover:text-primary absolute top-1.5 right-1.5 flex size-7 items-center justify-center rounded-md"
            title="Insert a reference"
            type="button"
          >
            <Braces className="size-3.5" />
          </button>
        )}
      </PopoverTrigger>
      <PopoverContent
        align="end"
        className="w-[32rem] max-w-[calc(100vw-2rem)] p-0"
        onCloseAutoFocus={(event) => event.preventDefault()}
      >
        <Command>
          <CommandInput placeholder="Search references…" />
          <CommandList>
            <CommandEmpty>No reference matches that search.</CommandEmpty>
            {groups.map((group) => (
              <CommandGroup
                heading={<GroupHeading group={group} />}
                key={group.key}
              >
                {group.references.map((reference) => (
                  <CommandItem
                    key={reference.path}
                    keywords={[group.title]}
                    onSelect={() => {
                      onPick(reference.path)
                      setOpen(false)
                    }}
                    value={reference.path}
                  >
                    <span className="min-w-0 flex-1 font-mono text-xs break-all">
                      {reference.path}
                    </span>
                    <span className="text-tertiary shrink-0 self-start font-mono text-xs whitespace-nowrap">
                      {reference.type}
                    </span>
                  </CommandItem>
                ))}
              </CommandGroup>
            ))}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
}
