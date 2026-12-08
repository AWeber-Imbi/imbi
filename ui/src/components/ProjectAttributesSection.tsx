import { memo, useCallback, useMemo } from 'react'

import type {
  ProjectSchemaResponse,
  ProjectSchemaSection,
  ProjectSchemaSectionProperty,
} from '@/api/endpoints'
import { AttributeValue } from '@/components/ui/attribute-value'
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from '@/components/ui/hover-card'
import { isFieldEditable } from '@/components/ui/inline-edit/field-policy'
import { InlineField } from '@/components/ui/inline-edit/InlineField'
import {
  formatFieldKey,
  formatFieldValue,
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
  patch: (path: string, value: unknown) => Promise<void>
  pendingPaths: ReadonlySet<string>
  /** Show the values with no inline edit. */
  readOnly?: boolean
  sections: ProjectSchemaSection[]
  valueOf: (key: string, section: ProjectSchemaSection) => unknown
}

interface ProjectAttributeRowProps {
  field: AttributeField
  patch: (path: string, value: unknown) => Promise<void>
  pending: boolean
  readOnly?: boolean
}

interface ProjectAttributesSectionProps {
  patch: (path: string, value: unknown) => Promise<void>
  pendingPaths: ReadonlySet<string>
  project: Project
  projectSchema: ProjectSchemaResponse | undefined
}

const LABEL_CLASS = 'text-tertiary'
const MUTED_CLASS = 'text-tertiary'
const DIVIDER_CLASS = 'border-tertiary'

const ProjectAttributeRow = memo(function ProjectAttributeRow({
  field,
  patch,
  pending,
  readOnly = false,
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
  const richDisplay =
    fieldValue !== null ? (
      <AttributeValue def={def} rawValue={rawValue} />
    ) : null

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
      className={`flex scroll-mt-24 items-center justify-between border-b py-1.5 ${DIVIDER_CLASS} last:border-0`}
      id={`field-${field.key}`}
    >
      {labelNode}
      {editable ? (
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
  patch,
  pendingPaths,
  readOnly,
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

  return (
    <>
      {attributeFields.map((field) => (
        <ProjectAttributeRow
          field={field}
          key={field.key}
          patch={patch}
          pending={pendingPaths.has(`/${field.key}`)}
          readOnly={readOnly}
        />
      ))}
    </>
  )
}

export function ProjectAttributesSection({
  patch,
  pendingPaths,
  project,
  projectSchema,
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
      patch={patch}
      pendingPaths={pendingPaths}
      sections={sections}
      valueOf={valueOf}
    />
  )
}
