import { useState } from 'react'

import { Check, Lock, Plus } from 'lucide-react'

import { Alert } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import {
  buildRows,
  type FormatRow,
  nextRowId,
  toFormats,
} from '@/lib/versionFormats'
import type { TagFormat } from '@/types'

import { FormatEditor } from '../version-formats/FormatEditor'
import { FormatList } from '../version-formats/FormatList'

type Scope = 'project' | 'project-type'

// The editor serves a project type (inherits the organization) and a
// single project (inherits its project types, then the organization).
const COPY: Record<
  Scope,
  {
    alertSubject: (name: string) => string
    ariaLabel: string
    emptyInherited: string
    inheritedFooter: string
    inheritedHeader: string
    intro: (name: string) => string
    overrideHeader: string
    replaces: string
  }
> = {
  project: {
    alertSubject: () => "This project's",
    ariaLabel: 'Override inherited version formats',
    emptyInherited:
      'Neither the project types nor the organization define version formats, so any non-empty version is accepted.',
    inheritedFooter:
      "Managed on the project type, or in the organization's default settings.",
    inheritedHeader: 'Inherited from project types or organization',
    intro: () =>
      "By default, this project inherits the version formats of its project types, or the organization's when they define none. Override to validate releases against a set specific to this project.",
    overrideHeader: 'Project formats',
    replaces: 'the project type and organization formats',
  },
  'project-type': {
    alertSubject: (name) => name,
    ariaLabel: 'Override organization version formats',
    emptyInherited:
      "The organization defines no version formats, so any non-empty version is accepted. Set defaults in the organization's default settings, or override here.",
    inheritedFooter:
      "Managed in the organization's default settings. These apply to every project type that doesn't define its own.",
    inheritedHeader: 'Inherited from organization defaults',
    intro: (name) =>
      `By default, ${name} projects inherit the organization's supported version formats. Override to validate releases against a set specific to this project type.`,
    overrideHeader: 'Project type formats',
    replaces: 'the organization defaults',
  },
}

interface InheritedFormatsProps {
  inherited?: TagFormat[]
  scope: Scope
}

interface OverridePanelProps {
  disabled: boolean
  onRemove: (id: string) => void
  onToggle: (id: string) => void
  onUpsert: (
    editingId: null | string,
    row: TagFormat & { example: string },
  ) => void
  ptName: string
  rows: FormatRow[]
  saved: boolean
  scope: Scope
}

interface VersionFormatsEditorProps {
  disabled?: boolean
  // Undefined while the inherited formats are loading or failed to load.
  inherited?: TagFormat[]
  onChange: (next: TagFormat[]) => void
  projectTypeName?: string
  scope?: Scope
  value: TagFormat[]
}

export function VersionFormatsEditor({
  disabled = false,
  inherited,
  onChange,
  projectTypeName = '',
  scope = 'project-type',
  value,
}: VersionFormatsEditorProps) {
  const [override, setOverride] = useState(value.length > 0)
  const [rows, setRows] = useState<FormatRow[]>(() => buildRows(value))

  const ptName = projectTypeName.trim() || 'these'

  // The persisted output is empty when inheriting (the backend then falls back
  // to the organization defaults) and the enabled rows when overriding.
  const commit = (nextOverride: boolean, nextRows: FormatRow[]) => {
    setOverride(nextOverride)
    setRows(nextRows)
    onChange(nextOverride ? toFormats(nextRows) : [])
  }

  const handleOverrideToggle = (checked: boolean) => {
    // Seed the editable set from the inherited defaults so overriding starts
    // from the current behaviour rather than an empty (meaningless) set.
    const seeded = checked && toFormats(rows).length === 0
    commit(checked, seeded ? buildRows(inherited ?? []) : rows)
  }

  // With no enabled rows the saved value is empty, which means inherit, so
  // show the inherited state too.
  const commitRows = (nextRows: FormatRow[]) => {
    commit(override && toFormats(nextRows).length > 0, nextRows)
  }

  const toggleRow = (id: string) => {
    commitRows(
      rows.map((r) => (r.id === id ? { ...r, enabled: !r.enabled } : r)),
    )
  }

  const removeRow = (id: string) => {
    commitRows(rows.filter((r) => r.id !== id))
  }

  const upsert = (
    editingId: null | string,
    row: TagFormat & { example: string },
  ) => {
    const next = editingId
      ? rows.map((r) => (r.id === editingId ? { ...r, ...row } : r))
      : [
          ...rows,
          {
            builtin: false,
            description: 'Custom version format.',
            enabled: true,
            id: nextRowId(),
            ...row,
          },
        ]
    commit(override, next)
  }

  // An override with no enabled format saves an empty list, which means
  // inherit; only a nonempty one overrides.
  const saved = override && toFormats(rows).length > 0

  const statusBadge = saved ? (
    <Badge variant="warning">Overriding defaults</Badge>
  ) : (
    <Badge variant="neutral">Using defaults</Badge>
  )

  return (
    <div className="border-input border-t pt-4">
      <div className="flex items-start justify-between gap-6">
        <div>
          <div className="flex items-center gap-2">
            <span className="text-foreground text-sm font-medium">
              Version formats
            </span>
            {statusBadge}
          </div>
          <p className="text-tertiary mt-1 max-w-2xl text-xs leading-relaxed">
            {COPY[scope].intro(ptName)}
          </p>
        </div>
        <Switch
          aria-label={COPY[scope].ariaLabel}
          checked={override}
          // Overriding seeds from the inherited formats, so wait for them.
          disabled={disabled || (!override && inherited === undefined)}
          onCheckedChange={handleOverrideToggle}
        />
      </div>

      {override ? (
        <OverridePanel
          disabled={disabled}
          onRemove={removeRow}
          onToggle={toggleRow}
          onUpsert={upsert}
          ptName={ptName}
          rows={rows}
          saved={saved}
          scope={scope}
        />
      ) : (
        <InheritedFormats inherited={inherited} scope={scope} />
      )}
    </div>
  )
}

function InheritedFormats({ inherited, scope }: InheritedFormatsProps) {
  return (
    <div className="border-input bg-secondary mt-4 rounded-lg border p-4">
      <div className="text-tertiary mb-3 flex items-center gap-1.5 text-xs font-semibold tracking-wide uppercase">
        <Lock className="size-3" />
        {COPY[scope].inheritedHeader}
      </div>
      {inherited === undefined ? (
        <p className="text-tertiary text-xs leading-relaxed">
          The inherited version formats are not available.
        </p>
      ) : inherited.length === 0 ? (
        <p className="text-tertiary text-xs leading-relaxed">
          {COPY[scope].emptyInherited}
        </p>
      ) : (
        <div className="space-y-2">
          {inherited.map((f) => (
            <div
              className="border-input bg-background grid grid-cols-1 items-center gap-2 rounded-lg border px-3 py-2.5 sm:grid-cols-[190px_minmax(0,1fr)]"
              key={f.pattern}
            >
              <span className="text-secondary flex items-center gap-1.5 text-sm font-medium">
                <Check className="text-success size-3.5 shrink-0" />
                {f.label}
              </span>
              <span className="text-tertiary font-mono text-xs break-all">
                {f.pattern}
              </span>
            </div>
          ))}
        </div>
      )}
      <p className="text-tertiary mt-3 text-xs leading-relaxed">
        {COPY[scope].inheritedFooter}
      </p>
    </div>
  )
}

// fallow-ignore-next-line complexity
function OverridePanel({
  disabled,
  onRemove,
  onToggle,
  onUpsert,
  ptName,
  rows,
  saved,
  scope,
}: OverridePanelProps) {
  const [editorOpen, setEditorOpen] = useState(false)
  const [editing, setEditing] = useState<FormatRow | null>(null)

  const close = () => {
    setEditing(null)
    setEditorOpen(false)
  }

  const save = (
    label: string,
    pattern: string,
    example: string,
    scheme: null | string,
  ) => {
    onUpsert(editing?.id ?? null, { example, label, pattern, scheme })
    close()
  }

  return (
    <div className="mt-4 space-y-4">
      {saved ? (
        <Alert variant="warning">
          These formats <strong>replace</strong> {COPY[scope].replaces}.{' '}
          {COPY[scope].alertSubject(ptName)} releases will be validated only
          against the enabled formats below — the inherited defaults will not
          apply.
        </Alert>
      ) : (
        <Alert>
          No format is enabled, so the inherited formats still apply. Enable or
          add a format to override them.
        </Alert>
      )}

      <div className="flex items-center justify-between gap-3">
        <span className="text-tertiary text-xs font-semibold tracking-wide uppercase">
          {COPY[scope].overrideHeader}
        </span>
        <Button
          disabled={disabled}
          onClick={() => {
            setEditing(null)
            setEditorOpen(true)
          }}
          size="sm"
          variant="outline"
        >
          <Plus className="mr-1.5 size-3.5" />
          Add custom format
        </Button>
      </div>

      {editorOpen && (
        <FormatEditor
          initialExample={editing?.example}
          initialName={editing?.label}
          initialPattern={editing?.pattern}
          initialScheme={editing?.scheme ?? ''}
          key={editing?.id ?? 'new'}
          onCancel={close}
          onSave={save}
          title={editing ? 'Edit custom format' : 'Add custom format'}
        />
      )}

      <FormatList
        disabled={disabled}
        onDelete={onRemove}
        onEdit={(row) => {
          setEditing(row)
          setEditorOpen(true)
        }}
        onToggle={onToggle}
        rows={rows}
      />
    </div>
  )
}
