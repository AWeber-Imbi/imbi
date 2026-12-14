import { useState } from 'react'

import { AlertCircle, Code, List, Plus } from 'lucide-react'

import { Button } from '@/components/ui/button'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { Textarea } from '@/components/ui/textarea'
import type { SchemaProperty } from '@/types'

import { type SchemaEditorMode } from './blueprint-schema-utils'
import { BlueprintSchemaPropertyRow } from './BlueprintSchemaPropertyRow'

interface BlueprintSchemaEditorProps {
  addProperty: () => void
  editorMode: SchemaEditorMode
  expandedProps: Set<string>
  handleEditorModeSwitch: (mode: SchemaEditorMode) => void
  moveProperty: (index: number, direction: 'down' | 'up') => void
  rawSchema: string
  removeProperty: (id: string) => void
  schemaError: null | string
  schemaProperties: SchemaProperty[]
  setExpandedProps: (value: Set<string>) => void
  setRawSchema: (value: string) => void
  setSchemaError: (value: null | string) => void
  setUiMapEntries: (value: Record<string, [string, string][]>) => void
  syncCodeToVisual: (raw: string) => boolean
  touched: Record<string, boolean>
  uiMapEntries: Record<string, [string, string][]>
  updateProperty: (id: string, updates: Partial<SchemaProperty>) => void
  validationErrors: Record<string, string>
  /** Offer "Show on ticket rows" (`x-ui.summary`): Ticket blueprints. */
  withSummary?: boolean
}

export function BlueprintSchemaEditor({
  addProperty,
  editorMode,
  expandedProps,
  handleEditorModeSwitch,
  moveProperty,
  rawSchema,
  removeProperty,
  schemaError,
  schemaProperties,
  setExpandedProps,
  setRawSchema,
  setSchemaError,
  setUiMapEntries,
  syncCodeToVisual,
  touched,
  uiMapEntries,
  updateProperty,
  validationErrors,
  withSummary = false,
}: BlueprintSchemaEditorProps) {
  const [enumRawText, setEnumRawText] = useState<Record<string, string>>({})

  const toggleExpandProp = (id: string) => {
    const next = new Set(expandedProps)
    if (next.has(id)) {
      next.delete(id)
    } else {
      next.add(id)
    }
    setExpandedProps(next)
  }

  return (
    <div className="border-border bg-card rounded-lg border p-6">
      <div className="mb-4 flex items-center justify-between">
        <h3 className="text-primary text-sm font-medium">JSON Schema</h3>
        <SegmentedControl
          ariaLabel="Editor mode"
          onValueChange={(v) => handleEditorModeSwitch(v as 'code' | 'visual')}
          value={editorMode}
        >
          <SegmentedControlItem className="px-3 py-1.5 text-sm" value="visual">
            <List className="size-3.5" />
            Visual
          </SegmentedControlItem>
          <SegmentedControlItem className="px-3 py-1.5 text-sm" value="code">
            <Code className="size-3.5" />
            Code
          </SegmentedControlItem>
        </SegmentedControl>
      </div>

      {/* Schema Error */}
      {(schemaError || (touched.schema && validationErrors.schema)) && (
        <div className="bg-danger text-danger mb-4 flex items-start gap-2 rounded-lg p-3">
          <AlertCircle className="mt-0.5 size-4 shrink-0" />
          <div className="text-xs">
            {schemaError || validationErrors.schema}
          </div>
        </div>
      )}

      {/* Visual Mode */}
      {editorMode === 'visual' && (
        <div className="space-y-3">
          {schemaProperties.length === 0 ? (
            <div className="text-tertiary py-8 text-center">
              <div>No properties defined</div>
              <div className="mt-1 text-sm">
                Add properties to define the schema
              </div>
            </div>
          ) : (
            schemaProperties.map((prop, index) => {
              const isExpanded = expandedProps.has(prop.id)
              return (
                <BlueprintSchemaPropertyRow
                  enumRawText={enumRawText}
                  index={index}
                  isExpanded={isExpanded}
                  key={prop.id}
                  moveProperty={moveProperty}
                  prop={prop}
                  removeProperty={removeProperty}
                  setEnumRawText={setEnumRawText}
                  setUiMapEntries={setUiMapEntries}
                  toggleExpandProp={toggleExpandProp}
                  totalCount={schemaProperties.length}
                  uiMapEntries={uiMapEntries}
                  updateProperty={updateProperty}
                  withSummary={withSummary}
                />
              )
            })
          )}

          <Button className="w-full" onClick={addProperty} variant="outline">
            <Plus className="mr-2 size-4" />
            Add Property
          </Button>
        </div>
      )}

      {/* Code Mode */}
      {editorMode === 'code' && (
        <Textarea
          className="bg-secondary text-primary resize-y px-4 py-3 font-mono"
          onBlur={() => syncCodeToVisual(rawSchema)}
          onChange={(e) => {
            setRawSchema(e.target.value)
            setSchemaError(null)
          }}
          rows={20}
          spellCheck={false}
          value={rawSchema}
        />
      )}
    </div>
  )
}
