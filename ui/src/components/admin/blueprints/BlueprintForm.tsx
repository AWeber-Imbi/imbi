import { useCallback, useEffect, useState } from 'react'

import { useQuery } from '@tanstack/react-query'
import { AlertCircle, Save, X } from 'lucide-react'

import {
  getBlueprint,
  listEnvironments,
  listProjectTypes,
} from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { CardTitle } from '@/components/ui/card'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { RequiredAsterisk } from '@/components/ui/required-asterisk'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Textarea } from '@/components/ui/textarea'
import { useOrganization } from '@/contexts/OrganizationContext'
import { queryKeys } from '@/lib/queryKeys'
import { parseFilterFromBlueprint } from '@/lib/utils'
import type { BlueprintCreate, BlueprintFilter, SchemaProperty } from '@/types'

import {
  ajv,
  buildJsonSchema,
  generateId,
  getRelationshipTypes,
  type SchemaEditorMode,
  schemaToProperties,
  toSlug,
  toTitleCase,
} from './blueprint-schema-utils'
import { BlueprintFilterEditor } from './BlueprintFilterEditor'
import { BlueprintSchemaEditor } from './BlueprintSchemaEditor'

interface BlueprintFormProps {
  blueprintKey: null | { slug: string; type: string }
  blueprintTypes: string[]
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  error?: any
  isLoading?: boolean
  onCancel: () => void
  onSave: (data: BlueprintCreate) => void
}

export function BlueprintForm({
  blueprintKey,
  blueprintTypes,
  error,
  isLoading = false,
  onCancel,
  onSave,
}: BlueprintFormProps) {
  const isEditing = !!blueprintKey

  // Fetch existing blueprint when editing
  const {
    data: existingBlueprint,
    error: bpError,
    isLoading: bpLoading,
  } = useQuery({
    enabled: isEditing,
    queryFn: ({ signal }) =>
      getBlueprint(blueprintKey!.type, blueprintKey!.slug, signal),
    queryKey: ['blueprint', blueprintKey?.type, blueprintKey?.slug],
  })

  // Fetch available entities for filter checkboxes
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug

  const {
    data: availableProjectTypes = [],
    isError: ptIsError,
    isLoading: ptLoading,
  } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listProjectTypes(orgSlug!, signal),
    queryKey: queryKeys.projectTypes(orgSlug ?? ''),
  })

  const {
    data: availableEnvironments = [],
    isError: envIsError,
    isLoading: envLoading,
  } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listEnvironments(orgSlug!, signal),
    queryKey: ['environments', orgSlug],
  })

  // Form state
  const [name, setName] = useState('')
  const [slug, setSlug] = useState('')
  const [kind, setKind] = useState<'node' | 'relationship'>('node')
  const [type, setType] = useState('')
  const [source, setSource] = useState('')
  const [target, setTarget] = useState('')
  const [edge, setEdge] = useState('')
  const [description, setDescription] = useState('')
  const [enabled, setEnabled] = useState(true)
  const [priority, setPriority] = useState(0)
  const [slugManuallyEdited, setSlugManuallyEdited] = useState(false)

  // Filter state
  const [filterEnabled, setFilterEnabled] = useState(false)
  const [selectedProjectTypes, setSelectedProjectTypes] = useState<Set<string>>(
    new Set(),
  )
  const [selectedEnvironments, setSelectedEnvironments] = useState<Set<string>>(
    new Set(),
  )
  const [selectedTicketTypes, setSelectedTicketTypes] = useState<Set<string>>(
    new Set(),
  )
  const [selectedPriorities, setSelectedPriorities] = useState<Set<string>>(
    new Set(),
  )
  const [labels, setLabels] = useState<string[]>([])
  const [selectedInitiatives, setSelectedInitiatives] = useState<Set<string>>(
    new Set(),
  )

  // Schema editor state
  const [editorMode, setEditorMode] = useState<SchemaEditorMode>('visual')
  const [schemaProperties, setSchemaProperties] = useState<SchemaProperty[]>([])
  const [rawSchema, setRawSchema] = useState(
    '{\n  "type": "object",\n  "properties": {}\n}',
  )
  // Unified UI map editing state: keyed by "mapType:propId"
  // e.g. "colorMap:abc123" -> [["true", "green"], ["false", "red"]]
  const [uiMapEntries, setUiMapEntries] = useState<
    Record<string, [string, string][]>
  >({})
  const [schemaError, setSchemaError] = useState<null | string>(null)
  const [expandedProps, setExpandedProps] = useState<Set<string>>(new Set())

  // Validation
  const [validationErrors, setValidationErrors] = useState<
    Record<string, string>
  >({})
  const [touched, setTouched] = useState<Record<string, boolean>>({})

  // Populate form when editing
  useEffect(() => {
    if (existingBlueprint) {
      setName(existingBlueprint.name)
      setSlug(existingBlueprint.slug ?? '')
      setKind(existingBlueprint.kind || 'node')
      setType(existingBlueprint.type || '')
      setSource(existingBlueprint.source || '')
      setTarget(existingBlueprint.target || '')
      setEdge(existingBlueprint.edge || '')
      setDescription(existingBlueprint.description || '')
      setEnabled(existingBlueprint.enabled)
      setPriority(existingBlueprint.priority)
      setSlugManuallyEdited(true)
      const f = parseFilterFromBlueprint(existingBlueprint.filter)
      if (f) {
        setFilterEnabled(true)
        if (f.project_type?.length > 0) {
          setSelectedProjectTypes(new Set(f.project_type))
        }
        if (f.environment?.length > 0) {
          setSelectedEnvironments(new Set(f.environment))
        }
        setSelectedTicketTypes(new Set(f.ticket_type ?? []))
        setSelectedPriorities(new Set(f.priority ?? []))
        setSelectedInitiatives(new Set(f.initiative ?? []))
        setLabels(f.label ?? [])
      }

      try {
        const parsed =
          typeof existingBlueprint.json_schema === 'string'
            ? JSON.parse(existingBlueprint.json_schema)
            : existingBlueprint.json_schema
        const props = schemaToProperties(parsed)
        setSchemaProperties(props)
        setRawSchema(JSON.stringify(parsed, null, 2))

        // Auto-expand properties that have advanced options set
        const toExpand = props
          .filter(
            (p) =>
              p.description ||
              p.format ||
              p.defaultValue !== undefined ||
              (p.enumValues && p.enumValues.length > 0) ||
              p.minimum !== undefined ||
              p.maximum !== undefined ||
              p.minLength !== undefined ||
              p.maxLength !== undefined ||
              [
                p.colorMap,
                p.iconMap,
                p.colorRange,
                p.iconRange,
                p.colorAge,
                p.iconAge,
              ].some((m) => m && Object.keys(m).length > 0),
          )
          .map((p) => p.id)
        if (toExpand.length > 0) {
          setExpandedProps(new Set(toExpand))
        }

        // Initialise UI map editing state from loaded properties
        const mapTypes = [
          'colorMap',
          'iconMap',
          'colorRange',
          'iconRange',
          'colorAge',
          'iconAge',
        ] as const
        const initialUiMapEntries: Record<string, [string, string][]> = {}
        for (const p of props) {
          for (const mt of mapTypes) {
            const map = p[mt]
            if (map && Object.keys(map).length > 0) {
              initialUiMapEntries[`${mt}:${p.id}`] = Object.entries(map) as [
                string,
                string,
              ][]
            }
          }
        }
        if (Object.keys(initialUiMapEntries).length > 0) {
          setUiMapEntries(initialUiMapEntries)
        }
      } catch {
        setRawSchema(
          typeof existingBlueprint.json_schema === 'string'
            ? existingBlueprint.json_schema
            : '{}',
        )
      }
    }
  }, [existingBlueprint])

  const handleNameChange = (value: string) => {
    setName(value)
    if (!isEditing && !slugManuallyEdited) {
      setSlug(toSlug(value))
    }
    handleFieldChange('name')
  }

  const handleSlugChange = (value: string) => {
    setSlug(toSlug(value))
    setSlugManuallyEdited(true)
    handleFieldChange('slug')
  }

  const handleFieldChange = (field: string) => {
    setTouched({ ...touched, [field]: true })
    if (validationErrors[field]) {
      const newErrors = { ...validationErrors }
      delete newErrors[field]
      setValidationErrors(newErrors)
    }
  }

  // Sync visual -> code
  const syncVisualToCode = useCallback((props: SchemaProperty[]) => {
    const schema = buildJsonSchema(props)
    setRawSchema(JSON.stringify(schema, null, 2))
    setSchemaError(null)
  }, [])

  // Sync code -> visual
  const syncCodeToVisual = useCallback((raw: string) => {
    try {
      const parsed = JSON.parse(raw)

      // Validate it's a valid JSON Schema
      const isValid = ajv.validateSchema(parsed)
      if (!isValid) {
        setSchemaError('Invalid JSON Schema structure')
        return false
      }

      // Check for unsupported nested structures
      const props = parsed.properties || {}
      const hasNested = Object.values(props).some(
        (p: unknown) =>
          (p as Record<string, unknown>).type === 'object' &&
          (p as Record<string, unknown>).properties,
      )
      if (hasNested) {
        setSchemaError(
          'Visual editor does not support nested object properties. Use code mode to edit.',
        )
        return false
      }

      setSchemaProperties(schemaToProperties(parsed))
      setSchemaError(null)
      return true
    } catch {
      setSchemaError('Invalid JSON')
      return false
    }
  }, [])

  const handleEditorModeSwitch = (mode: SchemaEditorMode) => {
    if (mode === 'code' && editorMode === 'visual') {
      syncVisualToCode(schemaProperties)
    } else if (mode === 'visual' && editorMode === 'code') {
      // A draft that does not convert stays in Code, with its error:
      // Visual would show the last valid schema, and the switch back to
      // Code would overwrite the draft with it.
      if (!syncCodeToVisual(rawSchema)) return
    }
    setEditorMode(mode)
  }

  // Schema property operations
  const addProperty = () => {
    const newProp: SchemaProperty = {
      id: generateId(),
      name: '',
      required: false,
      type: 'string',
    }
    const updated = [...schemaProperties, newProp]
    setSchemaProperties(updated)
    setExpandedProps(new Set([...expandedProps, newProp.id]))
    syncVisualToCode(updated)
  }

  const removeProperty = (id: string) => {
    const updated = schemaProperties.filter((p) => p.id !== id)
    setSchemaProperties(updated)
    syncVisualToCode(updated)
  }

  const updateProperty = (id: string, updates: Partial<SchemaProperty>) => {
    const updated = schemaProperties.map((p) =>
      p.id === id ? { ...p, ...updates } : p,
    )
    setSchemaProperties(updated)
    syncVisualToCode(updated)
  }

  const moveProperty = (index: number, direction: 'down' | 'up') => {
    const newIndex = direction === 'up' ? index - 1 : index + 1
    if (newIndex < 0 || newIndex >= schemaProperties.length) return
    const updated = [...schemaProperties]
    ;[updated[index], updated[newIndex]] = [updated[newIndex], updated[index]]
    setSchemaProperties(updated)
    syncVisualToCode(updated)
  }

  // Validation
  const validateForm = (): boolean => {
    const errors: Record<string, string> = {}
    if (!name.trim()) errors.name = 'Name is required'
    if (!slug.trim()) errors.slug = 'Slug is required'
    else if (!/^[a-z0-9]([a-z0-9-]*[a-z0-9])?$/.test(slug)) {
      errors.slug =
        'Slug must contain only lowercase letters, numbers, and hyphens'
    }
    if (kind === 'node') {
      if (!type) errors.type = 'Type is required'
    } else {
      if (!source.trim()) errors.source = 'Source is required'
      if (!target.trim()) errors.target = 'Target is required'
      if (!edge.trim()) errors.edge = 'Edge is required'
    }

    // Validate schema
    try {
      const schemaObj =
        editorMode === 'visual'
          ? buildJsonSchema(schemaProperties)
          : JSON.parse(rawSchema)
      const isValid = ajv.validateSchema(schemaObj)
      if (!isValid) {
        errors.schema = 'Invalid JSON Schema'
      }
    } catch {
      errors.schema = 'Invalid JSON in schema'
    }

    // Check for empty property names in visual mode
    if (editorMode === 'visual') {
      const emptyNames = schemaProperties.some((p) => !p.name.trim())
      if (emptyNames) {
        errors.schema = 'All schema properties must have a name'
      }
      const names = schemaProperties.map((p) => p.name.trim())
      const dupes = names.filter((n, i) => n && names.indexOf(n) !== i)
      if (dupes.length > 0) {
        errors.schema = `Duplicate property name: ${dupes[0]}`
      }
      // Property names must be lowercase, underscore-delimited (snake_case):
      // start with a lowercase letter, then lowercase letters/digits/_.
      const badName = names.find((n) => n && !/^[a-z][a-z0-9_]*$/.test(n))
      if (badName) {
        errors.schema =
          `Property name "${badName}" must be lowercase and ` +
          'underscore-delimited (e.g. acceptance_test_status)'
      }
    }

    setValidationErrors(errors)
    setTouched({
      edge: true,
      name: true,
      schema: true,
      slug: true,
      source: true,
      target: true,
      type: true,
    })
    return Object.keys(errors).length === 0
  }

  const handleSave = () => {
    if (isEditing && !existingBlueprint) return
    if (!validateForm()) return

    const schemaObj =
      editorMode === 'visual'
        ? buildJsonSchema(schemaProperties)
        : JSON.parse(rawSchema)

    // Send only the filter fields that are valid for the type.
    let filterObj: BlueprintFilter | null = null
    if (filterEnabled) {
      const ticket = kind === 'node' && type === 'Ticket'
      const f: BlueprintFilter = {
        environment: ticket ? [] : Array.from(selectedEnvironments),
        initiative: ticket ? Array.from(selectedInitiatives) : [],
        label: ticket ? labels : [],
        priority: ticket ? Array.from(selectedPriorities) : [],
        project_type: ticket ? [] : Array.from(selectedProjectTypes),
        ticket_type: ticket ? Array.from(selectedTicketTypes) : [],
      }
      if (Object.values(f).some((v) => v.length > 0)) filterObj = f
    }

    const data: BlueprintCreate = {
      kind,
      name: name.trim(),
      slug: slug.trim() || undefined,
      ...(kind === 'node'
        ? { type }
        : {
            edge: edge.trim(),
            source: source.trim(),
            target: target.trim(),
            type: null,
          }),
      description: description.trim() || null,
      enabled,
      filter: filterObj,
      json_schema: schemaObj,
      priority,
      ...(isEditing && existingBlueprint
        ? { version: existingBlueprint.version }
        : {}),
    }
    onSave(data)
  }

  if (isEditing && bpLoading) {
    return (
      <div className="flex items-center justify-center py-12">
        <div className="text-secondary text-sm">Loading blueprint...</div>
      </div>
    )
  }

  if (isEditing && bpError) {
    return (
      <div className="border-danger bg-danger text-danger flex items-center gap-3 rounded-lg border p-4">
        <AlertCircle className="size-5 shrink-0" />
        <div>
          <div className="font-medium">Failed to load blueprint</div>
          <div className="mt-1 text-sm">
            {bpError instanceof Error ? bpError.message : 'An error occurred'}
          </div>
        </div>
      </div>
    )
  }

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <CardTitle>
            {isEditing ? 'Edit Blueprint' : 'Create Blueprint'}
          </CardTitle>
          <p className="text-secondary mt-1">
            {isEditing
              ? 'Update blueprint configuration and schema'
              : 'Define a new metadata schema blueprint'}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button disabled={isLoading} onClick={onCancel} variant="outline">
            <X className="mr-2 size-4" />
            Cancel
          </Button>
          <Button
            className="bg-action text-action-foreground hover:bg-action-hover"
            disabled={isLoading}
            onClick={handleSave}
          >
            <Save className="mr-2 size-4" />
            {isLoading
              ? 'Saving...'
              : isEditing
                ? 'Save Changes'
                : 'Create Blueprint'}
          </Button>
        </div>
      </div>

      {/* API Error Display */}
      {error && (
        <div className="border-danger bg-danger rounded-lg border p-4">
          <div className="flex items-start gap-3">
            <AlertCircle className="text-danger size-5 shrink-0" />
            <div>
              <div className="text-danger font-medium">
                Failed to save blueprint
              </div>
              <div className="text-danger mt-1 text-sm">
                {(() => {
                  const detail = error?.response?.data?.detail
                  if (Array.isArray(detail)) {
                    return detail
                      .map(
                        (e: { loc?: Array<number | string>; msg?: string }) => {
                          const field =
                            e.loc
                              ?.filter((segment) => segment !== 'body')
                              .map(String)
                              .join('.') || 'field'
                          return e.msg
                            ? `${field}: ${e.msg}`
                            : JSON.stringify(e)
                        },
                      )
                      .join('; ')
                  }
                  return typeof detail === 'string'
                    ? detail
                    : error?.message || 'An error occurred'
                })()}
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Basic Information */}
      <div className="border-border bg-card rounded-lg border p-6">
        <h3 className="text-primary mb-4 text-sm font-medium">
          Basic Information
        </h3>

        <div className="grid grid-cols-2 gap-4">
          {/* Name */}
          <div>
            <Label className="text-secondary mb-1.5 block text-sm">
              Name <RequiredAsterisk />
            </Label>
            <Input
              className=""
              disabled={isLoading}
              onBlur={() => {
                setTouched({ ...touched, name: true })
                if (!name.trim())
                  setValidationErrors({
                    ...validationErrors,
                    name: 'Name is required',
                  })
              }}
              onChange={(e) => handleNameChange(e.target.value)}
              placeholder="e.g. AWS Metadata"
              value={name}
            />
            {touched.name && validationErrors.name && (
              <p className="mt-1 text-sm text-red-600">
                {validationErrors.name}
              </p>
            )}
          </div>

          {/* Slug */}
          {!isEditing && (
            <div>
              <Label className="text-secondary mb-1.5 block text-sm">
                Slug
              </Label>
              <Input
                className="font-mono"
                disabled={isLoading}
                onChange={(e) => handleSlugChange(e.target.value)}
                placeholder="auto-generated"
                value={slug}
              />
              {!slugManuallyEdited && name && (
                <p className="text-tertiary mt-1 text-xs">
                  Auto-generated from name
                </p>
              )}
              {touched.slug && validationErrors.slug && (
                <p className="mt-1 text-sm text-red-600">
                  {validationErrors.slug}
                </p>
              )}
            </div>
          )}

          {/* Kind */}
          <div>
            <Label className="text-secondary mb-1.5 block text-sm">
              Kind <RequiredAsterisk />
            </Label>
            <Select
              disabled={isLoading || isEditing}
              onValueChange={(v) => setKind(v as 'node' | 'relationship')}
              value={kind}
            >
              <SelectTrigger aria-label="Kind">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="node">Object</SelectItem>
                <SelectItem value="relationship">Relationship</SelectItem>
              </SelectContent>
            </Select>
            {isEditing && (
              <p className="text-tertiary mt-1 text-xs">
                Kind cannot be changed after creation
              </p>
            )}
          </div>

          {/* Type (node) or Source/Target/Edge (relationship) */}
          {kind === 'node' ? (
            <div>
              <Label className="text-secondary mb-1.5 block text-sm">
                Type <RequiredAsterisk />
              </Label>
              <Select
                disabled={isLoading || isEditing}
                onValueChange={(v) => {
                  setType(v)
                  handleFieldChange('type')
                }}
                value={type}
              >
                <SelectTrigger aria-label="Type">
                  <SelectValue placeholder="Select a type..." />
                </SelectTrigger>
                <SelectContent>
                  {blueprintTypes.map((t) => (
                    <SelectItem key={t} value={t}>
                      {t}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {touched.type && validationErrors.type && (
                <p className="mt-1 text-sm text-red-600">
                  {validationErrors.type}
                </p>
              )}
            </div>
          ) : (
            <div className="col-span-2 grid grid-cols-[1fr_auto_1fr_auto_1fr] items-end gap-2">
              <div>
                <Label className="text-secondary mb-1.5 block text-sm">
                  Source <RequiredAsterisk />
                </Label>
                <Select
                  disabled={isLoading || isEditing}
                  onValueChange={(v) => {
                    setSource(v)
                    handleFieldChange('source')
                    const valid = getRelationshipTypes(v, target)
                    if (edge && !valid.includes(edge)) setEdge('')
                  }}
                  value={source}
                >
                  <SelectTrigger aria-label="Source">
                    <SelectValue placeholder="Select source..." />
                  </SelectTrigger>
                  <SelectContent>
                    {blueprintTypes.map((t) => (
                      <SelectItem key={t} value={t}>
                        {t}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                {touched.source && validationErrors.source && (
                  <p className="mt-1 text-sm text-red-600">
                    {validationErrors.source}
                  </p>
                )}
              </div>
              <div className="text-tertiary pb-2">→</div>
              <div>
                <Label className="text-secondary mb-1.5 block text-sm">
                  Relationship Type <RequiredAsterisk />
                </Label>
                {source &&
                target &&
                (getRelationshipTypes(source, target).length === 0 ||
                  (edge &&
                    !getRelationshipTypes(source, target).includes(edge))) ? (
                  <Input
                    className={`w-full ${''}`}
                    disabled={isLoading || isEditing}
                    onChange={(e) => {
                      setEdge(e.target.value)
                      handleFieldChange('edge')
                    }}
                    placeholder="Enter relationship type..."
                    value={edge}
                  />
                ) : (
                  <Select
                    disabled={isLoading || isEditing || !source || !target}
                    onValueChange={(v) => {
                      setEdge(v)
                      handleFieldChange('edge')
                    }}
                    value={edge}
                  >
                    <SelectTrigger aria-label="Relationship Type">
                      <SelectValue
                        placeholder={
                          source && target
                            ? 'Select type...'
                            : 'Pick source & target first'
                        }
                      />
                    </SelectTrigger>
                    <SelectContent>
                      {getRelationshipTypes(source, target).map((rt) => (
                        <SelectItem key={rt} value={rt}>
                          {toTitleCase(rt)}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                )}
                {touched.edge && validationErrors.edge && (
                  <p className="mt-1 text-sm text-red-600">
                    {validationErrors.edge}
                  </p>
                )}
              </div>
              <div className="text-tertiary pb-2">→</div>
              <div>
                <Label className="text-secondary mb-1.5 block text-sm">
                  Target <RequiredAsterisk />
                </Label>
                <Select
                  disabled={isLoading || isEditing}
                  onValueChange={(v) => {
                    setTarget(v)
                    handleFieldChange('target')
                    const valid = getRelationshipTypes(source, v)
                    if (edge && !valid.includes(edge)) setEdge('')
                  }}
                  value={target}
                >
                  <SelectTrigger aria-label="Target">
                    <SelectValue placeholder="Select target..." />
                  </SelectTrigger>
                  <SelectContent>
                    {blueprintTypes.map((t) => (
                      <SelectItem key={t} value={t}>
                        {t}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                {touched.target && validationErrors.target && (
                  <p className="mt-1 text-sm text-red-600">
                    {validationErrors.target}
                  </p>
                )}
              </div>
            </div>
          )}

          {/* Priority */}
          <div>
            <Label className="text-secondary mb-1.5 block text-sm">
              Priority
            </Label>
            <Input
              className=""
              disabled={isLoading}
              inputMode="numeric"
              onChange={(e) => {
                const val = e.target.value.replace(/[^0-9]/g, '')
                setPriority(val === '' ? 0 : parseInt(val, 10))
              }}
              pattern="[0-9]*"
              placeholder="0"
              type="text"
              value={String(priority)}
            />
            <p className="text-tertiary mt-1 text-xs">
              Higher priority blueprints are applied later and can override
              lower priority ones
            </p>
          </div>

          {/* Description */}
          <div className="col-span-2">
            <Label className="text-secondary mb-1.5 block text-sm">
              Description
            </Label>
            <Textarea
              className="resize-none"
              disabled={isLoading}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="Brief description of what this blueprint defines"
              rows={3}
              value={description}
            />
          </div>

          {/* Enabled */}
          <div className="col-span-2">
            <div className="flex items-center gap-2">
              <Checkbox
                checked={enabled}
                disabled={isLoading}
                id="blueprint-enabled"
                onCheckedChange={(checked) => setEnabled(checked === true)}
              />
              <Label
                className="text-secondary cursor-pointer text-sm select-none"
                htmlFor="blueprint-enabled"
              >
                Enabled
              </Label>
            </div>
            <p className="text-tertiary mt-1 ml-6 text-xs">
              Disabled blueprints are not applied to entities
            </p>
          </div>
        </div>
      </div>

      {/* Conditional Filter */}
      <BlueprintFilterEditor
        availableEnvironments={availableEnvironments}
        availableProjectTypes={availableProjectTypes}
        envIsError={envIsError}
        envLoading={envLoading}
        filterEnabled={filterEnabled}
        isLoading={isLoading}
        isTicket={kind === 'node' && type === 'Ticket'}
        labels={labels}
        orgSlug={orgSlug ?? ''}
        ptIsError={ptIsError}
        ptLoading={ptLoading}
        selectedEnvironments={selectedEnvironments}
        selectedInitiatives={selectedInitiatives}
        selectedPriorities={selectedPriorities}
        selectedProjectTypes={selectedProjectTypes}
        selectedTicketTypes={selectedTicketTypes}
        setFilterEnabled={setFilterEnabled}
        setLabels={setLabels}
        setSelectedEnvironments={setSelectedEnvironments}
        setSelectedInitiatives={setSelectedInitiatives}
        setSelectedPriorities={setSelectedPriorities}
        setSelectedProjectTypes={setSelectedProjectTypes}
        setSelectedTicketTypes={setSelectedTicketTypes}
      />

      {/* JSON Schema Editor */}
      <BlueprintSchemaEditor
        addProperty={addProperty}
        editorMode={editorMode}
        expandedProps={expandedProps}
        handleEditorModeSwitch={handleEditorModeSwitch}
        moveProperty={moveProperty}
        rawSchema={rawSchema}
        removeProperty={removeProperty}
        schemaError={schemaError}
        schemaProperties={schemaProperties}
        setExpandedProps={setExpandedProps}
        setRawSchema={setRawSchema}
        setSchemaError={setSchemaError}
        setUiMapEntries={setUiMapEntries}
        syncCodeToVisual={syncCodeToVisual}
        touched={touched}
        uiMapEntries={uiMapEntries}
        updateProperty={updateProperty}
        validationErrors={validationErrors}
        withSummary={kind === 'node' && type === 'Ticket'}
      />
    </div>
  )
}
