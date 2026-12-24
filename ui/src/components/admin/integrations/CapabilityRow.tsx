import { type ComponentProps, type ReactNode, useState } from 'react'

import { Link } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'
import {
  Box,
  Check,
  ChevronDown,
  ChevronUp,
  Circle,
  Copy,
  Info,
  Layers,
  Pencil,
  X,
} from 'lucide-react'

import { listEnvironments } from '@/api/endpoints'
import {
  type EnvPayloads,
  EnvPayloadsEditor,
} from '@/components/plugin-options/EnvPayloadsEditor'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { KeyValueEditor } from '@/components/ui/key-value-editor'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import { useOrganization } from '@/contexts/OrganizationContext'
import { capabilityMeta } from '@/lib/capabilities'
import { settingsPath } from '@/lib/nav'
import { plural } from '@/lib/plural'
import { cn } from '@/lib/utils'
import type { PluginOption } from '@/types'

import { FieldDescription } from './FieldDescription'

export interface CapabilityProjectType {
  name: string
  slug: string
}

export interface CapabilityRowProps {
  assignedTypeSlugs: string[]
  /** Blocks assignment edits while the current list is unknown or saving. */
  assignmentDisabled?: boolean
  callbackUrl?: null | string
  description?: null | string
  editable?: boolean
  enabled: boolean
  /**
   * Per-environment payloads of each assigned project type, by type slug.
   * The editor shows only when `onEnvPayloadsChange` is passed.
   */
  envPayloadsByType?: Record<string, EnvPayloads>
  /** Identity Integration picker of the capability itself. */
  identityField?: ReactNode
  kind: string
  label: string
  note?: null | string
  onAssignmentChange: (slugs: string[]) => void
  onEnvPayloadsChange?: (typeSlug: string, next: EnvPayloads) => void
  onOptionChange: (name: string, value: unknown) => void
  onToggle: (enabled: boolean) => void
  options: PluginOption[]
  optionValues: Record<string, unknown>
  projectScoped: boolean
  projectTypes: CapabilityProjectType[]
  /** Identity Integration picker of one assigned project type. */
  typeIdentityField?: (type: CapabilityProjectType) => ReactNode
  /**
   * Gateway delivery URLs for this integration's webhooks. Only passed
   * for webhook-surface capabilities; an empty array renders a hint to
   * create a webhook first.
   */
  webhookUrls?: null | WebhookDeliveryUrl[]
}

export interface WebhookDeliveryUrl {
  name: string
  url: string
}

interface CapabilityOptionFieldProps {
  disabled: boolean
  onChange: (value: unknown) => void
  option: PluginOption
  value: unknown
}

// One capability of an integration: a toggle plus an expandable panel that
// reveals capability options, project-type assignment (zero = "all project
// types"), an optional callback URL, and an optional note.
// fallow-ignore-next-line complexity
export function CapabilityRow({
  assignedTypeSlugs,
  assignmentDisabled = false,
  callbackUrl,
  description,
  editable = true,
  enabled,
  envPayloadsByType = {},
  identityField,
  kind,
  label,
  note,
  onAssignmentChange,
  onEnvPayloadsChange,
  onOptionChange,
  onToggle,
  options,
  optionValues,
  projectScoped,
  projectTypes,
  typeIdentityField,
  webhookUrls,
}: CapabilityRowProps) {
  const meta = capabilityMeta(kind)
  const Icon = meta?.icon ?? Circle
  const surfaces = meta?.surfaces ?? []

  const [expanded, setExpanded] = useState(enabled)
  const [assignMode, setAssignMode] = useState(false)
  const [copied, setCopied] = useState(false)
  const [copiedWebhook, setCopiedWebhook] = useState<null | string>(null)

  const hasOptions = options.length > 0
  const hasPanel =
    hasOptions ||
    projectScoped ||
    !!note ||
    !!callbackUrl ||
    !!webhookUrls ||
    !!identityField
  const showPanel = enabled && expanded && hasPanel

  const handleToggle = (next: boolean) => {
    if (!editable) return
    onToggle(next)
    setExpanded(next)
    if (!next) setAssignMode(false)
  }

  const toggleType = (slug: string) => {
    onAssignmentChange(
      assignedTypeSlugs.includes(slug)
        ? assignedTypeSlugs.filter((s) => s !== slug)
        : [...assignedTypeSlugs, slug],
    )
  }

  const copyCallback = () => {
    if (callbackUrl && navigator.clipboard) {
      void navigator.clipboard.writeText(callbackUrl).catch(() => {})
    }
    setCopied(true)
    window.setTimeout(() => setCopied(false), 1600)
  }

  const copyWebhookUrl = (url: string) => {
    if (navigator.clipboard) {
      void navigator.clipboard.writeText(url).catch(() => {})
    }
    setCopiedWebhook(url)
    // Only clear if this URL is still the one showing "Copied" — a stale
    // timer from an earlier copy must not clear a newer indicator.
    window.setTimeout(
      () => setCopiedWebhook((current) => (current === url ? null : current)),
      1600,
    )
  }

  return (
    <div className="border-tertiary border-b last:border-b-0">
      <div className="flex items-start gap-3.5 p-4">
        <Switch
          aria-label={`Toggle ${label}`}
          checked={enabled}
          disabled={!editable}
          onCheckedChange={handleToggle}
        />
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <Icon className="text-secondary size-4 shrink-0" />
            <span className="text-primary text-sm font-semibold">{label}</span>
            <span className="flex gap-1">
              {surfaces.map((s) => (
                <span
                  className="bg-secondary text-tertiary rounded px-1.5 font-mono text-[10.5px] leading-normal"
                  key={s}
                >
                  {s}
                </span>
              ))}
            </span>
          </div>
          {description && (
            <FieldDescription
              className="text-secondary mt-1 text-[13px] leading-snug"
              text={description}
            />
          )}
        </div>
        {enabled && hasPanel && (
          <button
            aria-expanded={expanded}
            aria-label={`${label} settings`}
            className="text-tertiary hover:text-primary shrink-0 p-1"
            onClick={() => setExpanded((e) => !e)}
            type="button"
          >
            {expanded ? (
              <ChevronUp className="size-4" />
            ) : (
              <ChevronDown className="size-4" />
            )}
          </button>
        )}
      </div>

      {showPanel && (
        <div className="flex flex-col gap-4 px-4 pb-4 pl-11.5">
          {hasOptions && (
            <div className="flex flex-col gap-3">
              {options.map((opt) => (
                <CapabilityOptionField
                  disabled={!editable}
                  key={opt.name}
                  onChange={(value) => onOptionChange(opt.name, value)}
                  option={opt}
                  value={optionValues[opt.name]}
                />
              ))}
            </div>
          )}

          {identityField && (
            <div>
              <div className="text-tertiary mb-1.5 text-xs font-semibold tracking-wide uppercase">
                Identity integration
              </div>
              {identityField}
              <div className="text-tertiary mt-1.5 text-xs">
                Whose per-user connection powers this capability.
              </div>
            </div>
          )}

          {projectScoped && (
            <div>
              <div className="mb-2 flex items-center gap-2">
                <div className="text-tertiary text-xs font-semibold tracking-wide uppercase">
                  Applies to
                </div>
                {editable && (
                  <Button
                    className={cn(
                      'ml-auto',
                      assignMode && 'bg-amber-bg text-amber-text',
                    )}
                    onClick={() => setAssignMode((a) => !a)}
                    size="sm"
                    variant="ghost"
                  >
                    {assignMode ? (
                      <ChevronUp className="size-3.5" />
                    ) : (
                      <Pencil className="size-3.5" />
                    )}
                    {assignMode ? 'Done' : 'Edit'}
                  </Button>
                )}
              </div>
              {assignMode ? (
                <div className="flex flex-wrap items-center gap-2">
                  {projectTypes.map((t) => {
                    const selected = assignedTypeSlugs.includes(t.slug)
                    return (
                      <button
                        className={cn(
                          'inline-flex h-7.5 items-center gap-1.5 rounded-md border px-2.5 text-xs font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50',
                          selected
                            ? 'border-amber-border bg-amber-bg text-amber-text'
                            : 'border-secondary bg-primary text-secondary hover:bg-secondary',
                        )}
                        disabled={assignmentDisabled}
                        key={t.slug}
                        onClick={() => toggleType(t.slug)}
                        type="button"
                      >
                        <Box className="size-3.5" />
                        {t.name}
                      </button>
                    )
                  })}
                  {assignedTypeSlugs.length > 0 && (
                    <Button
                      className="text-tertiary"
                      disabled={assignmentDisabled}
                      onClick={() => onAssignmentChange([])}
                      size="sm"
                      variant="ghost"
                    >
                      <X className="size-3.5" />
                      Clear all
                    </Button>
                  )}
                </div>
              ) : (
                <div className="flex flex-wrap items-center gap-2.5">
                  {assignedTypeSlugs.length === 0 ? (
                    <span className="bg-amber-bg text-amber-text inline-flex h-6.5 items-center gap-1.5 rounded-md px-2.5 text-xs font-medium">
                      <Layers className="size-3.5" />
                      All project types
                    </span>
                  ) : (
                    projectTypes
                      .filter((t) => assignedTypeSlugs.includes(t.slug))
                      .map((t) => (
                        <span
                          className="border-secondary bg-secondary text-primary inline-flex h-6.5 items-center gap-1.5 rounded-md border px-2.5 text-xs font-medium"
                          key={t.slug}
                        >
                          <Box className="text-tertiary size-3" />
                          {t.name}
                        </span>
                      ))
                  )}
                </div>
              )}
            </div>
          )}

          {projectScoped &&
            onEnvPayloadsChange &&
            !assignMode &&
            assignedTypeSlugs.length > 0 && (
              <div>
                <div className="text-tertiary mb-2 text-xs font-semibold tracking-wide uppercase">
                  Environment payloads
                </div>
                <div className="flex max-w-130 flex-col gap-3">
                  {projectTypes
                    .filter((t) => assignedTypeSlugs.includes(t.slug))
                    .map((t) => (
                      <div key={t.slug}>
                        <div className="text-secondary mb-1 text-xs">
                          {t.name}
                        </div>
                        <EnvPayloadsEditor
                          disabled={!editable || assignmentDisabled}
                          id={`env-payloads-${kind}-${t.slug}`}
                          label={`${t.name} environment payloads`}
                          onChange={(next) => onEnvPayloadsChange(t.slug, next)}
                          value={envPayloadsByType[t.slug] ?? {}}
                        />
                      </div>
                    ))}
                </div>
                <div className="text-tertiary mt-1.5 text-xs">
                  A JSON object keyed by environment slug. Each value is sent
                  with that environment's requests, for example as workflow
                  inputs.
                </div>
              </div>
            )}

          {projectScoped &&
            typeIdentityField &&
            !assignMode &&
            assignedTypeSlugs.length > 0 && (
              <div>
                <div className="text-tertiary mb-2 text-xs font-semibold tracking-wide uppercase">
                  Identity integration
                </div>
                <div className="flex max-w-130 flex-col gap-3">
                  {projectTypes
                    .filter((t) => assignedTypeSlugs.includes(t.slug))
                    .map((t) => (
                      <div key={t.slug}>
                        <div className="text-secondary mb-1 text-xs">
                          {t.name}
                        </div>
                        {typeIdentityField(t)}
                      </div>
                    ))}
                </div>
              </div>
            )}

          {callbackUrl && (
            <div>
              <div className="text-tertiary mb-2 text-xs font-semibold tracking-wide uppercase">
                Callback URL
              </div>
              <div className="flex max-w-130 items-center gap-2">
                <code className="border-tertiary bg-secondary text-primary min-w-0 flex-1 truncate rounded-md border px-3 py-2 font-mono text-xs">
                  {callbackUrl}
                </code>
                <Button
                  className="shrink-0"
                  onClick={copyCallback}
                  size="sm"
                  variant="secondary"
                >
                  {copied ? (
                    <Check className="size-3.5" />
                  ) : (
                    <Copy className="size-3.5" />
                  )}
                  {copied ? 'Copied' : 'Copy'}
                </Button>
              </div>
              <div className="text-tertiary mt-1.5 text-xs">
                Add this as an authorized redirect URL in the plugin's OAuth
                settings.
              </div>
            </div>
          )}

          {webhookUrls && (
            <div>
              <div className="text-tertiary mb-2 text-xs font-semibold tracking-wide uppercase">
                {plural(webhookUrls.length, {
                  one: 'Delivery URL',
                  other: 'Delivery URLs',
                })}
              </div>
              {webhookUrls.length === 0 ? (
                <div className="text-tertiary text-xs">
                  No webhooks are configured for this integration yet. Create
                  one under{' '}
                  <Link
                    className="text-amber-text-mid hover:underline"
                    to={settingsPath('webhooks')}
                  >
                    Admin → Webhooks
                  </Link>{' '}
                  to get a delivery URL.
                </div>
              ) : (
                <div className="flex flex-col gap-2">
                  {webhookUrls.map((hook) => (
                    <div key={hook.url}>
                      {webhookUrls.length > 1 && (
                        <div className="text-secondary mb-1 text-xs">
                          {hook.name}
                        </div>
                      )}
                      <div className="flex max-w-130 items-center gap-2">
                        <code className="border-tertiary bg-secondary text-primary min-w-0 flex-1 truncate rounded-md border px-3 py-2 font-mono text-xs">
                          {hook.url}
                        </code>
                        <Button
                          className="shrink-0"
                          onClick={() => copyWebhookUrl(hook.url)}
                          size="sm"
                          variant="secondary"
                        >
                          {copiedWebhook === hook.url ? (
                            <Check className="size-3.5" />
                          ) : (
                            <Copy className="size-3.5" />
                          )}
                          {copiedWebhook === hook.url ? 'Copied' : 'Copy'}
                        </Button>
                      </div>
                    </div>
                  ))}
                  <div className="text-tertiary text-xs">
                    Configure the remote service (e.g. GitHub) to send webhook
                    deliveries to this URL.
                  </div>
                </div>
              )}
            </div>
          )}

          {note && (
            <div className="text-secondary flex items-start gap-2 text-[13px] leading-snug">
              <Info className="text-tertiary mt-0.5 size-3.5 shrink-0" />
              <span>{note}</span>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

// Render a single capability option control from its manifest declaration.
// fallow-ignore-next-line complexity
/** An older form saved a string; that is not a mapping. */
const asMapping = (value: unknown): Record<string, number | string> =>
  value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, number | string>)
    : {}

function CapabilityOptionField({
  disabled,
  onChange,
  option,
  value,
}: CapabilityOptionFieldProps) {
  const labelNode = (
    <div className="text-tertiary mb-1.5 text-xs font-semibold tracking-wide uppercase">
      {option.label}
    </div>
  )

  if (option.type === 'boolean') {
    return (
      <label className="flex items-center gap-2.5">
        <Switch
          checked={value === true}
          disabled={disabled}
          onCheckedChange={(v) => onChange(v)}
        />
        <span className="text-primary text-sm">{option.label}</span>
      </label>
    )
  }

  if (option.type === 'mapping') {
    return (
      <div>
        {labelNode}
        <div className="max-w-90">
          {option.key_choices === 'environments' ? (
            <EnvironmentMapping
              disabled={disabled}
              onChange={onChange}
              value={asMapping(value)}
            />
          ) : (
            <KeyValueEditor
              disabled={disabled}
              onChange={onChange}
              value={asMapping(value)}
            />
          )}
        </div>
        {option.description && (
          <FieldDescription className="mt-1.5" text={option.description} />
        )}
      </div>
    )
  }

  if (option.choices && option.choices.length > 0) {
    return (
      <div>
        {labelNode}
        <div className="max-w-90">
          <Select
            disabled={disabled}
            onValueChange={(v) => onChange(v)}
            value={typeof value === 'string' ? value : undefined}
          >
            <SelectTrigger className="h-9">
              <SelectValue placeholder="Select…" />
            </SelectTrigger>
            <SelectContent>
              {option.choices.map((choice) => (
                <SelectItem key={choice} value={choice}>
                  {choice}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        {option.description && (
          <FieldDescription className="mt-1.5" text={option.description} />
        )}
      </div>
    )
  }

  return (
    <div>
      {labelNode}
      <Input
        className="max-w-90"
        disabled={disabled}
        onChange={(e) =>
          onChange(
            option.type === 'integer'
              ? e.target.value === ''
                ? null
                : Number(e.target.value)
              : e.target.value,
          )
        }
        type={
          option.type === 'integer'
            ? 'number'
            : option.type === 'secret'
              ? 'password'
              : 'text'
        }
        value={value === null || value === undefined ? '' : String(value)}
      />
      {option.description && (
        <FieldDescription className="mt-1.5" text={option.description} />
      )}
    </div>
  )
}

/** A mapping whose keys are the environments of the organization. */
function EnvironmentMapping(
  props: Pick<
    ComponentProps<typeof KeyValueEditor>,
    'disabled' | 'onChange' | 'value'
  >,
) {
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  const {
    data = [],
    isError,
    refetch,
  } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listEnvironments(orgSlug, signal),
    queryKey: ['environments', orgSlug],
  })
  return (
    <>
      <KeyValueEditor
        {...props}
        keyOptions={data.map((e) => ({ label: e.name, value: e.slug }))}
        keyPlaceholder="Environment"
        valuePlaceholder="Project ID"
      />
      {isError && (
        <p className="text-danger mt-1.5 flex items-center gap-2 text-sm">
          Could not load the environments.
          <Button
            onClick={() => void refetch()}
            size="sm"
            type="button"
            variant="ghost"
          >
            Retry
          </Button>
        </p>
      )}
    </>
  )
}
