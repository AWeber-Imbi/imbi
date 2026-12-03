import { useRef, useState } from 'react'

import { Plus, X } from 'lucide-react'

import { PURPOSE_PATTERN } from '@/components/admin/secrets/types'
import { Input } from '@/components/ui/input'

interface Row extends Secret {
  key: string
  name: string
}

/** A secret of an HTTP request step, and the header that it goes in. */
interface Secret {
  header: string
  prefix: string
  purpose: string
  reference: string
}

const NAME = /^[a-z][a-z0-9_]*$/
const BLANK: Secret = {
  header: 'Authorization',
  prefix: 'Bearer ',
  purpose: '',
  reference: '',
}

/**
 * The secrets of an HTTP request step, by name. The values are literal:
 * a saved version shows which secrets it uses. A rename or a removal of
 * the secret that `auth` names carries over to `auth`, so the patch can
 * hold both params. A row with no name, or a repeated one, is kept here
 * only, until it has a name of its own.
 */
export function SecretsField({
  auth,
  id,
  label,
  onChange,
  value,
}: {
  auth: unknown
  id: string
  label: string
  onChange: (patch: Record<string, unknown>) => void
  value: Record<string, unknown>
}) {
  const [rows, setRows] = useState<Row[]>(() =>
    Object.entries(value).map(([name, secret]) => ({
      ...BLANK,
      ...(secret as Partial<Secret>),
      key: crypto.randomUUID(),
      name,
    })),
  )
  const committed = useRef(rows)
  const update = (next: Row[]) => {
    setRows(next)
    const named = next.filter((row) => row.name)
    if (new Set(named.map((row) => row.name)).size !== named.length) return
    const patch: Record<string, unknown> = {
      secrets: Object.fromEntries(
        named.map(({ key: _key, name, ...secret }) => [name, secret]),
      ),
    }
    const authKey = committed.current.find((row) => row.name === auth)?.key
    if (authKey) {
      const followed = next.find((row) => row.key === authKey)?.name
      if (followed !== auth) patch.auth = followed || undefined
    }
    committed.current = next
    onChange(patch)
  }
  const set = (index: number, patch: Partial<Row>) =>
    update(rows.map((row, i) => (i === index ? { ...row, ...patch } : row)))
  const names = rows.map((row) => row.name)
  return (
    <div
      aria-label={label}
      className="flex flex-col gap-2"
      id={id}
      role="group"
    >
      {rows.map((row, i) => {
        const errors = rowErrors(row, names.indexOf(row.name) !== i)
        const text = (field: keyof Secret, placeholder: string) => (
          <label className="text-secondary flex min-w-0 flex-1 flex-col gap-1 text-xs">
            {field.charAt(0).toUpperCase() + field.slice(1)}
            <Input
              aria-invalid={field in errors}
              aria-label={`Secret ${i + 1} ${field}`}
              className="h-8.5 font-mono text-xs"
              onChange={(e) => set(i, { [field]: e.target.value })}
              placeholder={placeholder}
              value={row[field]}
            />
          </label>
        )
        return (
          <div
            className="border-tertiary flex flex-col gap-2 rounded-md border p-2"
            key={row.key}
          >
            <div className="flex items-center gap-1.5">
              <Input
                aria-invalid={'name' in errors}
                aria-label={`Secret ${i + 1} name`}
                className="h-8.5 font-mono text-xs"
                onChange={(e) => set(i, { name: e.target.value })}
                placeholder="name"
                value={row.name}
              />
              <button
                aria-label={`Remove secret ${i + 1}`}
                className="text-secondary hover:bg-secondary flex size-7 shrink-0 items-center justify-center rounded-md"
                onClick={() => update(rows.filter((_, j) => j !== i))}
                type="button"
              >
                <X className="size-3.5" />
              </button>
            </div>
            {text('reference', 'secret://team/github_token')}
            {text('purpose', 'github_read')}
            <div className="flex gap-1.5">
              {text('header', 'Authorization')}
              {text('prefix', 'none')}
            </div>
            {Object.values(errors).map((error) => (
              <p className="text-danger text-xs" key={error}>
                {error}
              </p>
            ))}
          </div>
        )
      })}
      <button
        className="border-input text-secondary hover:border-amber-border hover:text-primary flex h-8.5 items-center justify-center gap-1.5 rounded-md border border-dashed text-sm"
        onClick={() =>
          update([...rows, { ...BLANK, key: crypto.randomUUID(), name: '' }])
        }
        type="button"
      >
        <Plus className="size-3.5" />
        Add secret
      </button>
    </div>
  )
}

function rowErrors(
  row: Row,
  repeated: boolean,
): Partial<Record<'name' | keyof Secret, string>> {
  const errors: Partial<Record<'name' | keyof Secret, string>> = {}
  if (row.name && !NAME.test(row.name)) {
    errors.name =
      'Name: use lowercase letters, digits, and _, starting with a letter.'
  } else if (row.name && repeated) {
    errors.name = 'Another secret has this name.'
  }
  if (row.reference && !row.reference.startsWith('secret://')) {
    errors.reference =
      'Reference: use a secret reference, such as secret://team/github_token.'
  }
  if (row.purpose && !PURPOSE_PATTERN.test(row.purpose)) {
    errors.purpose =
      'Purpose: use lowercase letters, digits, and _, starting with a letter.'
  }
  return errors
}
