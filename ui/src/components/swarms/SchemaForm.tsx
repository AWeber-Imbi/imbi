import { ParamsForm } from '@/components/workflows/ParamsForm'
import {
  type ParamField,
  paramFields,
} from '@/components/workflows/schemaFields'
import type { JsonSchema } from '@/components/workflows/types'

/**
 * A form for one model of the definition schema (`$defs[model]`), built
 * by the workflow inspector's schema fields. `pick` or `omit` limits the
 * fields; `json` names fields that show as JSON text.
 */
export function SchemaForm({
  idPrefix,
  json = [],
  model,
  omit = [],
  onChange,
  orgSlug,
  pick,
  schema,
  value,
}: {
  idPrefix: string
  json?: string[]
  model: string
  omit?: string[]
  onChange: (value: Record<string, unknown>) => void
  orgSlug: string
  pick?: string[]
  schema: JsonSchema
  value: Record<string, unknown>
}) {
  const def = schema.$defs?.[model] ?? {}
  const fields = paramFields({ ...def, $defs: schema.$defs })
    .filter((f) => (!pick || pick.includes(f.name)) && !omit.includes(f.name))
    .map(
      (f): ParamField => (json.includes(f.name) ? { ...f, kind: 'json' } : f),
    )
  // Show the schema default of a field with no value; only edits are saved.
  const defaults = Object.fromEntries(
    Object.entries(def.properties ?? {}).flatMap(([name, prop]) =>
      prop && typeof prop === 'object' && 'default' in prop
        ? [[name, (prop as { default: unknown }).default]]
        : [],
    ),
  )
  return (
    <ParamsForm
      fields={fields}
      idPrefix={idPrefix}
      onChange={(patch) => onChange({ ...value, ...patch })}
      onRemoveItem={(name, index) =>
        onChange({
          ...value,
          [name]: (Array.isArray(value[name]) ? value[name] : []).filter(
            (_: unknown, i: number) => i !== index,
          ),
        })
      }
      orgSlug={orgSlug}
      params={{ ...defaults, ...value }}
      references={[]}
      webhookProject={false}
    />
  )
}
