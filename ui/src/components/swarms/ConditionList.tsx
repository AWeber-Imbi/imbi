import { Plus, X } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { cn } from '@/lib/utils'

import { SELECT } from './parts'

/** A change of the conditions, of "match all or any", or of both. */
export type ConditionPatch = {
  condition_type?: string
  conditions?: Condition[]
}

type Condition = Record<string, unknown>

const SELECT_AUTO = cn(SELECT, 'w-auto')

/** The kinds of a condition row: the key of the engine model that it sets. */
const KINDS: { key: string; label: string }[] = [
  { key: 'file_exists', label: 'File exists, in the clone' },
  { key: 'file_not_exists', label: 'File does not exist, in the clone' },
  { key: 'file_contains', label: 'File contains, in the clone' },
  { key: 'file_doesnt_contain', label: 'File does not contain, in the clone' },
  { key: 'remote_file_exists', label: 'File exists, on GitHub' },
  { key: 'remote_file_not_exists', label: 'File does not exist, on GitHub' },
  { key: 'remote_file_contains', label: 'File contains, on GitHub' },
  {
    key: 'remote_file_doesnt_contain',
    label: 'File does not contain, on GitHub',
  },
  { key: 'when', label: 'Expression (Jinja2)' },
]

/**
 * Condition rows (design 2) with "match all or any". A "contains" row
 * has the text or regex and the file that it checks.
 */
export function ConditionList({
  conditions,
  conditionType,
  id,
  onChange,
}: {
  conditions: Condition[]
  conditionType: string
  id: string
  onChange: (patch: ConditionPatch) => void
}) {
  const set = (i: number, next: Condition) =>
    onChange({ conditions: conditions.map((c, j) => (j === i ? next : c)) })
  return (
    <div className="flex flex-col gap-2">
      <label className="flex items-center gap-2 text-sm">
        Match
        <select
          aria-label="Match"
          className={SELECT_AUTO}
          onChange={(e) => onChange({ condition_type: e.target.value })}
          value={conditionType}
        >
          <option value="all">all</option>
          <option value="any">any</option>
        </select>
      </label>
      {conditions.map((condition, i) => {
        const kind = conditionKind(condition)
        const fileKey = kind.startsWith('remote_') ? 'remote_file' : 'file'
        return (
          <div className="flex flex-wrap items-center gap-2" key={i}>
            <select
              aria-label={`Condition ${i + 1} kind`}
              className={SELECT_AUTO}
              onChange={(e) =>
                set(i, { [e.target.value]: condition[kind] ?? '' })
              }
              value={kind}
            >
              {KINDS.map((k) => (
                <option key={k.key} value={k.key}>
                  {k.label}
                </option>
              ))}
            </select>
            <Input
              aria-label={`Condition ${i + 1} value`}
              className="h-9 max-w-80 flex-1 font-mono"
              id={`${id}-${i}`}
              onChange={(e) => set(i, { ...condition, [kind]: e.target.value })}
              placeholder={
                kind === 'when'
                  ? '{{ imbi_project.project_type_slugs }}'
                  : kind.includes('contain')
                    ? 'Text or regex'
                    : 'repository:///setup.cfg'
              }
              value={String(condition[kind] ?? '')}
            />
            {kind.includes('contain') && (
              <Input
                aria-label={`Condition ${i + 1} file`}
                className="h-9 max-w-60 flex-1 font-mono"
                onChange={(e) =>
                  set(i, { ...condition, [fileKey]: e.target.value })
                }
                placeholder="File"
                value={String(condition[fileKey] ?? '')}
              />
            )}
            <Button
              aria-label={`Remove condition ${i + 1}`}
              onClick={() =>
                onChange({ conditions: conditions.filter((_, j) => j !== i) })
              }
              size="icon"
              type="button"
              variant="ghost"
            >
              <X />
            </Button>
          </div>
        )
      })}
      <Button
        className="self-start"
        onClick={() =>
          onChange({ conditions: [...conditions, { file_exists: '' }] })
        }
        size="sm"
        type="button"
        variant="outline"
      >
        <Plus /> Add condition
      </Button>
    </div>
  )
}

/** The kind of a row: the first kind key that it has. */
function conditionKind(condition: Condition): string {
  return KINDS.find((k) => condition[k.key] != null)?.key ?? 'file_exists'
}
