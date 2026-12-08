import { useState } from 'react'

import { ArrowDown, ArrowUp, Plus, Trash2 } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'

export interface FieldGroup {
  label: string
  slug: string
}

/**
 * The ordered field groups of an organization. A slug is set from the
 * label when the group is added and does not change on rename, so the
 * blueprints that refer to it stay valid. A deleted group's fields show
 * under Other.
 */
export function FieldGroupsEditor({
  disabled,
  onChange,
  value,
}: {
  disabled?: boolean
  onChange: (groups: FieldGroup[]) => void
  value: FieldGroup[]
}) {
  // Saved slugs do not change: blueprints refer to them. A new group's
  // slug follows its label until the form is saved.
  const [saved] = useState(() => new Set(value.map((g) => g.slug)))
  const move = (i: number, by: -1 | 1) => {
    const next = [...value]
    ;[next[i], next[i + by]] = [next[i + by], next[i]]
    onChange(next)
  }
  const add = () => {
    const taken = new Set(value.map((g) => g.slug))
    let n = value.length + 1
    while (taken.has(`group-${n}`)) n++
    onChange([...value, { label: '', slug: `group-${n}` }])
  }
  return (
    <div className="space-y-2">
      {value.map((g, i) => (
        // Index keys: a new group's slug changes as its label is typed.
        <div className="flex items-center gap-2" key={i}>
          <Input
            aria-label={`Group ${i + 1} label`}
            // A new row mounts empty: focus it to type its label.
            autoFocus={!g.label && i === value.length - 1}
            disabled={disabled}
            onChange={(e) =>
              onChange(
                value.map((x, j) =>
                  j === i
                    ? {
                        label: e.target.value,
                        slug: saved.has(x.slug)
                          ? x.slug
                          : slugify(e.target.value, `group-${i + 1}`),
                      }
                    : x,
                ),
              )
            }
            placeholder="e.g., Build & CI"
            value={g.label}
          />
          <span className="text-tertiary w-40 shrink-0 truncate font-mono text-xs">
            {g.slug}
          </span>
          <Button
            aria-label="Move up"
            disabled={disabled || i === 0}
            onClick={() => move(i, -1)}
            size="icon"
            type="button"
            variant="ghost"
          >
            <ArrowUp className="size-3.5" />
          </Button>
          <Button
            aria-label="Move down"
            disabled={disabled || i === value.length - 1}
            onClick={() => move(i, 1)}
            size="icon"
            type="button"
            variant="ghost"
          >
            <ArrowDown className="size-3.5" />
          </Button>
          <Button
            aria-label="Delete group"
            disabled={disabled}
            onClick={() => onChange(value.filter((_, j) => j !== i))}
            size="icon"
            type="button"
            variant="ghost"
          >
            <Trash2 className="size-3.5" />
          </Button>
        </div>
      ))}
      <Button
        disabled={disabled}
        onClick={add}
        size="sm"
        type="button"
        variant="outline"
      >
        <Plus className="mr-1 size-3.5" />
        Add group
      </Button>
    </div>
  )
}

/** A slug from `label`, or `fallback` when the label has no letters. */
function slugify(label: string, fallback: string): string {
  const slug = label
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-|-$/g, '')
  return slug || fallback
}
