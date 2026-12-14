import { formatDistanceToNow } from 'date-fns'

import type { ProjectSchemaSection } from '@/api/endpoints'
import { dateFormatOf, parseServerTs } from '@/lib/formatDate'
import type { Project } from '@/types'

export const COLOR_TEXT: Record<string, string> = {
  amber: 'text-amber-600',
  blue: 'text-blue-600',
  gray: 'text-gray-500',
  green: 'text-success',
  grey: 'text-gray-500',
  red: 'text-red-600',
  yellow: 'text-yellow-600',
}

/** The `Badge` variant of an `x-ui` color name. */
export const COLOR_BADGE: Record<
  string,
  'accent' | 'danger' | 'info' | 'neutral' | 'success' | 'warning'
> = {
  amber: 'warning',
  blue: 'info',
  gray: 'neutral',
  green: 'success',
  grey: 'neutral',
  orange: 'warning',
  purple: 'accent',
  red: 'danger',
  yellow: 'warning',
}

/** Format a snake_case or camelCase key as a readable label */
const WORD_OVERRIDES: Record<string, string> = {
  aws: 'AWS',
  ci: 'CI',
  github: 'GitHub',
  gitlab: 'GitLab',
  openapi: 'OpenAPI',
  sonarqube: 'SonarQube',
}

// Blueprint `x-display` value transforms, keyed by `format`:
//   - `humanize`   — replace `_`/`-` with spaces and Title-Case each word
//   - `titlecase`  — Title-Case each word (separators left intact)
//   - `uppercase`  — UPPER CASE
//   - `lowercase`  — lower case
//   - `capitalize` — capitalize the first character only
const DISPLAY_TRANSFORMS: Record<string, (value: string) => string> = {
  capitalize: (v) => (v ? v[0].toUpperCase() + v.slice(1) : v),
  humanize: (v) => humanizeValue(v),
  lowercase: (v) => v.toLowerCase(),
  titlecase: (v) => v.replace(/\b\w/g, (c) => c.toUpperCase()),
  uppercase: (v) => v.toUpperCase(),
}

/**
 * Apply a blueprint `x-display` transform to an already-formatted value.
 * Unknown/absent transforms return the value as-is.
 */
export function applyDisplayFormat(
  value: string,
  xDisplay?: null | { format?: null | string },
): string {
  const transform = xDisplay?.format
    ? DISPLAY_TRANSFORMS[xDisplay.format]
    : undefined
  return transform ? transform(value) : value
}

export function formatFieldKey(key: null | string | undefined): string {
  if (!key) return ''
  return key
    .replace(/_/g, ' ')
    .replace(/([a-z])([A-Z])/g, '$1 $2')
    .replace(/\b\w/g, (c) => c.toUpperCase())
    .split(' ')
    .map((w) => {
      const override = WORD_OVERRIDES[w.toLowerCase()]
      if (override) return override
      if (w.length > 0 && /^[^aeiouAEIOU]+$/.test(w)) return w.toUpperCase()
      return w
    })
    .join(' ')
}

/** Render a field value as a display string using schema metadata for formatting. */
export function formatFieldValue(
  value: unknown,
  def?: {
    format?: null | string
    maximum?: null | number
    minimum?: null | number
    type?: null | string
  },
): null | string {
  if (value === null || value === undefined || value === '') return null

  // Arrays — render as a comma-joined display so the read-only view
  // looks like "foo, bar, baz" rather than a JSON literal. Empty arrays
  // are treated as "not set". Object items fall back to JSON so they
  // don't render as "[object Object]".
  if (Array.isArray(value)) {
    if (value.length === 0) return null
    const hasComplexItem = value.some(
      (v) => typeof v === 'object' && v !== null,
    )
    if (hasComplexItem) return JSON.stringify(value)
    return value.map((v) => String(v)).join(', ')
  }

  const raw = String(value).trim()
  if (raw === '') return null

  const type = def?.type
  const format = dateFormatOf(raw, def?.format)

  // Booleans — stored as strings "true"/"false" from Neo4j
  if (type === 'boolean' || raw === 'true' || raw === 'false') {
    return raw === 'true' ? 'True' : 'False'
  }

  // Dates and datetimes — display as relative time. parseServerTs anchors
  // a date-only value at local midnight rather than UTC midnight, so the
  // relative reading no longer swings by the viewer's offset.
  if (format === 'date-time' || format === 'date') {
    const d = parseServerTs(raw)
    if (!isNaN(d.getTime())) {
      return formatDistanceToNow(d, { addSuffix: true })
    }
  }

  // Integers
  if (type === 'integer') {
    const n = parseInt(raw, 10)
    if (!isNaN(n)) return n.toLocaleString()
  }

  // Numbers / floats
  if (type === 'number') {
    const n = parseFloat(raw)
    if (!isNaN(n)) {
      if (def?.minimum === 0 && def?.maximum === 100) {
        return (
          n.toLocaleString(undefined, {
            maximumFractionDigits: 2,
            minimumFractionDigits: 2,
          }) + '%'
        )
      }
      return n.toLocaleString()
    }
  }

  if (typeof value === 'object') return JSON.stringify(value)
  return raw
}

/** Whether a field holds Markdown: a string with `contentMediaType: text/markdown`. */
export function isMarkdownField(def: {
  contentMediaType?: null | string
  type?: null | string
}): boolean {
  return def.type === 'string' && def.contentMediaType === 'text/markdown'
}

export function resolveFieldValue(
  key: string,
  _section: ProjectSchemaSection,
  project: Project,
): unknown {
  // Determine if this section is environment-scoped by checking if any
  // of the project's environments has a matching value for this key.
  // The API already filtered sections to only applicable envs, so if the
  // project-level value is absent, check environment objects.
  const projectValue = project[key]
  if (
    projectValue !== null &&
    projectValue !== undefined &&
    projectValue !== ''
  ) {
    return projectValue
  }
  // Fall back to environment objects (e.g. url, or any env-scoped field)
  for (const env of project.environments || []) {
    const envVal = (env as Record<string, unknown>)[key]
    if (envVal !== null && envVal !== undefined && envVal !== '') {
      return envVal
    }
  }
  return undefined
}

/** Replace `_`/`-` separators with spaces and Title-Case each word. */
function humanizeValue(value: string): string {
  return value
    .replace(/[_-]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .split(' ')
    .map((word) => (word ? word[0].toUpperCase() + word.slice(1) : word))
    .join(' ')
}
