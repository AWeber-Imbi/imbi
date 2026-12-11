import { memo, type ReactNode, useCallback, useMemo } from 'react'

import type {
  ProjectSchemaResponse,
  ProjectSchemaSection,
  ProjectSchemaSectionProperty,
} from '@/api/endpoints'
import {
  fmtPts,
  type ScoredContribution,
} from '@/components/project/HealthCard'
import { AttributeValue } from '@/components/ui/attribute-value'
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from '@/components/ui/hover-card'
import { isFieldEditable } from '@/components/ui/inline-edit/field-policy'
import { InlineField } from '@/components/ui/inline-edit/InlineField'
import { RichMarkdown } from '@/components/ui/rich-markdown'
import { IconTooltip } from '@/components/ui/tooltip'
import {
  formatFieldKey,
  formatFieldValue,
  isMarkdownField,
  resolveFieldValue,
} from '@/lib/project-field-formatting'
import type { Project } from '@/types'

interface AttributeField {
  def: ProjectSchemaSectionProperty
  description?: string
  key: string
  label: string
  rawValue: unknown
  value: null | string
}

interface BlueprintFieldsProps {
  /** Organization field groups, in order. None: one A to Z list. */
  groups?: FieldGroup[]
  /** Rows that go first, in the first group (the core project fields). */
  leading?: ReactNode
  patch: (path: string, value: unknown) => Promise<void>
  pendingPaths: ReadonlySet<string>
  /** Show the values with no inline edit. */
  readOnly?: boolean
  /** Score contributions by attribute name, for the point badges. */
  scores?: Map<string, ScoredContribution>
  sections: ProjectSchemaSection[]
  valueOf: (key: string, section: ProjectSchemaSection) => unknown
}

interface FieldGroup {
  label: string
  slug: string
}

interface ProjectAttributeRowProps {
  field: AttributeField
  patch: (path: string, value: unknown) => Promise<void>
  pending: boolean
  readOnly?: boolean
  score?: ScoredContribution
}

interface ProjectAttributesSectionProps {
  groups?: FieldGroup[]
  leading?: ReactNode
  patch: (path: string, value: unknown) => Promise<void>
  pendingPaths: ReadonlySet<string>
  project: Project
  projectSchema: ProjectSchemaResponse | undefined
  scores?: Map<string, ScoredContribution>
}

const LABEL_CLASS = 'text-secondary'
const MUTED_CLASS = 'text-tertiary'
const DIVIDER_CLASS = 'border-tertiary'

const ProjectAttributeRow = memo(function ProjectAttributeRow({
  field,
  patch,
  pending,
  readOnly = false,
  score,
}: ProjectAttributeRowProps) {
  const {
    def,
    description: fieldDescription,
    key,
    label: fieldLabel,
    rawValue,
    value: fieldValue,
  } = field

  const handleCommit = useCallback(
    (v: unknown) => patch(`/${key}`, v),
    [patch, key],
  )

  const editable = !readOnly && isFieldEditable(key, def)
  // A Markdown value renders as a block under the label.
  const markdown = isMarkdownField(def)
  const richDisplay =
    fieldValue === null ? null : markdown ? (
      <div className="document-markdown text-sm [&>*:first-child]:mt-0 [&>*:last-child]:mb-0">
        <RichMarkdown deferImages>{String(rawValue)}</RichMarkdown>
      </div>
    ) : (
      <AttributeValue def={def} rawValue={rawValue} />
    )
  const valueNode = editable ? (
    <InlineField
      def={def}
      display={richDisplay}
      onCommit={handleCommit}
      pending={pending}
      raw={rawValue}
    />
  ) : richDisplay !== null ? (
    richDisplay
  ) : (
    <span className={`text-sm italic ${MUTED_CLASS}`}>Not set</span>
  )

  const labelNode = fieldDescription ? (
    <HoverCard openDelay={200}>
      <HoverCardTrigger asChild>
        <button
          className={`text-sm ${LABEL_CLASS} cursor-help bg-transparent p-0 text-left underline decoration-dotted`}
          type="button"
        >
          {fieldLabel}
        </button>
      </HoverCardTrigger>
      <HoverCardContent className="text-sm" side="top">
        {fieldDescription}
      </HoverCardContent>
    </HoverCard>
  ) : (
    <span className={`text-sm ${LABEL_CLASS}`}>{fieldLabel}</span>
  )

  return (
    <div
      className={`scroll-mt-24 border-b py-2.5 ${DIVIDER_CLASS} last:border-0`}
      id={`field-${field.key}`}
    >
      <div className="flex items-center justify-between">
        <span className="flex items-center gap-1.5">
          {labelNode}
          {score && (
            <IconTooltip label="Points this field gives to the score, of the most it can give">
              <span
                className={`font-mono text-xs tabular-nums ${score.gain > 0 ? 'text-danger' : 'text-tertiary'}`}
              >
                {fmtPts(score.earned)}/{fmtPts(score.earned + score.gain)} pts
              </span>
            </IconTooltip>
          )}
        </span>
        {!markdown && valueNode}
      </div>
      {markdown && <div className="mt-1.5">{valueNode}</div>}
      {score && score.gain > 0 && (
        <p className="text-danger mt-0.5 text-xs">
          Losing {fmtPts(score.gain)} pts
        </p>
      )}
    </div>
  )
})

/**
 * The fields of blueprint sections, by label, each editable in place.
 * As in the API, a later section (higher blueprint priority) overrides
 * an earlier one for the same field. `patch` gets the path
 * `/<field>`.
 */
export function BlueprintFields({
  groups,
  leading,
  patch,
  pendingPaths,
  readOnly,
  scores,
  sections,
  valueOf,
}: BlueprintFieldsProps) {
  const attributeFields = useMemo<AttributeField[]>(() => {
    const fields = new Map<string, AttributeField>()
    for (const section of sections) {
      for (const [key, def] of Object.entries(section.properties)) {
        const raw = valueOf(key, section)
        fields.set(key, {
          def,
          description: def.description ?? undefined,
          key,
          label: def.title || formatFieldKey(key),
          rawValue: raw,
          value: formatFieldValue(raw, def),
        })
      }
    }
    return [...fields.values()].sort((a, b) => a.label.localeCompare(b.label))
  }, [sections, valueOf])

  const row = (field: AttributeField) => (
    <ProjectAttributeRow
      field={field}
      key={field.key}
      patch={patch}
      pending={pendingPaths.has(`/${field.key}`)}
      readOnly={readOnly}
      score={scores?.get(field.key)}
    />
  )
  if (!groups?.length) {
    return (
      <>
        {leading}
        {attributeFields.map(row)}
      </>
    )
  }
  // Groups flow in two columns, in order: row by row, left then right.
  // The leading rows go in General, not in whichever group is first.
  return (
    <div className="grid grid-cols-1 gap-x-10 gap-y-6 md:grid-cols-2">
      {groupFields(
        attributeFields,
        leading ? withGeneral(groups) : groups,
        leading ? GENERAL.slug : undefined,
      ).map(([label, fields, slug]) => (
        <section key={slug}>
          <h3 className="text-overline text-tertiary pt-3 pb-1 tracking-wide uppercase">
            {label}
          </h3>
          {slug === GENERAL.slug && leading}
          {fields.map(row)}
        </section>
      ))}
    </div>
  )
}

/** The group of the core project fields (Team, Slug, types, Created). */
export const GENERAL: FieldGroup = { label: 'General', slug: 'general' }

/**
 * Fields by group, in the order of `groups`, each group by x-ui order
 * then A to Z, as [label, fields, slug]. Fields with no group or an
 * unknown one go in Other, last. Empty groups are dropped, except the
 * one with the slug `keep` (it holds rows given from outside).
 */
export function groupFields(
  fields: AttributeField[],
  groups: FieldGroup[],
  keep?: string,
): [string, AttributeField[], string][] {
  const byGroup = new Map<string, AttributeField[]>(
    groups.map((g) => [g.slug, []]),
  )
  const other: AttributeField[] = []
  for (const f of fields) {
    const slug = f.def['x-ui']?.group
    const list = slug ? byGroup.get(slug) : undefined
    ;(list ?? other).push(f)
  }
  const order = (f: AttributeField) =>
    f.def['x-ui']?.order ?? Number.POSITIVE_INFINITY
  const sorted = (list: AttributeField[]) =>
    [...list].sort(
      (a, b) => order(a) - order(b) || a.label.localeCompare(b.label),
    )
  const out = groups
    .map((g): [string, AttributeField[], string] => [
      g.label,
      sorted(byGroup.get(g.slug) ?? []),
      g.slug,
    ])
    .filter(([, list, slug]) => slug === keep || list.length > 0)
  if (other.length > 0) out.push(['Other', sorted(other), '__other'])
  return out
}

export function ProjectAttributesSection({
  groups,
  leading,
  patch,
  pendingPaths,
  project,
  projectSchema,
  scores,
}: ProjectAttributesSectionProps) {
  // Environment-scoped (relationship-blueprint) attributes are rendered
  // per-environment in the Environments card, not as project attributes.
  // The project URL shows elsewhere.
  const sections = useMemo(
    () =>
      (projectSchema?.sections ?? [])
        .filter((section) => section.scope !== 'environment')
        .map((section) => ({
          ...section,
          properties: Object.fromEntries(
            Object.entries(section.properties).filter(([key]) => key !== 'url'),
          ),
        })),
    [projectSchema],
  )
  const valueOf = useCallback(
    (key: string, section: ProjectSchemaSection) =>
      resolveFieldValue(key, section, project),
    [project],
  )
  return (
    <BlueprintFields
      groups={groups}
      leading={leading}
      patch={patch}
      pendingPaths={pendingPaths}
      scores={scores}
      sections={sections}
      valueOf={valueOf}
    />
  )
}

/** `groups` with General first, unless the organization already has it. */
export function withGeneral(groups: FieldGroup[]): FieldGroup[] {
  return groups.some((g) => g.slug === GENERAL.slug)
    ? groups
    : [GENERAL, ...groups]
}
