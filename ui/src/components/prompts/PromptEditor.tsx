import { type ReactNode, useMemo, useState } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  ArrowUpCircle,
  Copy,
  Download,
  Info,
  Tag,
  Trash2,
  TriangleAlert,
  Undo2,
  X,
} from 'lucide-react'
import { toast } from 'sonner'

import { ApiError } from '@/api/client'
import {
  createPromptOverride,
  deletePrompt,
  deletePromptLabel,
  getPrompt,
  listPromptVersions,
  setPromptDefaultLabel,
  setPromptLabel,
} from '@/api/endpoints'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { ErrorBanner } from '@/components/ui/error-banner'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { Sk } from '@/components/ui/skeleton'
import { StatusBadge } from '@/components/ui/status-badge'
import { useUrlParam } from '@/hooks/useUrlParam'
import { extractApiErrorDetail } from '@/lib/apiError'
import { queryKeys } from '@/lib/queryKeys'
import { cn } from '@/lib/utils'
import type { Prompt, PromptEvalSummary, PromptVersion } from '@/types'

import { PromoteDialog, type PromoteValues } from './PromoteDialog'
import { usePromptOrg, usePromptPermission } from './promptOrg'
import { VersionWorkspace } from './VersionWorkspace'

const HAIRLINE = { borderWidth: '0.5px' }

/** The sections of a prompt: its labels, and its versions. */
export type PromptSection = 'overview' | 'versions'

interface PromptEditorProps {
  className?: string
  /** Rendered instead of the editor when the prompt does not exist. */
  emptyState?: ReactNode
  namespace: string
  /** Called after the prompt is deleted. */
  onDeleted?: () => void
  /** Show only this section, under `tabs`. Unset: every section. */
  section?: PromptSection
  /** Unset or true: show the prompt ref as the h1. */
  showTitle?: boolean
  slug: string
  /** The section tabs, rendered under the prompt header. */
  tabs?: ReactNode
}

/**
 * One prompt from the CMS: labels, versions, and the version editor.
 * It needs no router and no tree, so any page can embed it.
 */
export function PromptEditor({
  className,
  emptyState,
  namespace,
  onDeleted,
  section,
  showTitle,
  slug,
  tabs,
}: PromptEditorProps) {
  const orgSlug = usePromptOrg()
  const promptQuery = useQuery({
    queryFn: ({ signal }) => getPrompt(namespace, slug, signal, orgSlug),
    queryKey: queryKeys.prompt(namespace, slug, orgSlug),
    // A missing prompt is an answer, not a failure: show the empty state
    // at once instead of retrying.
    retry: (failures, error) =>
      !(error instanceof ApiError && error.status === 404) && failures < 1,
  })
  // ``isPending``, not ``isLoading``: a retry paused while the window is
  // not focused is pending but not loading, and must not render nothing.
  if (promptQuery.isPending) return <Sk className="h-40 w-full" />
  if (
    promptQuery.error instanceof ApiError &&
    promptQuery.error.status === 404
  ) {
    return <>{emptyState ?? null}</>
  }
  if (promptQuery.error != null) {
    return (
      <ErrorBanner error={promptQuery.error} title="Failed to load prompt" />
    )
  }
  if (!promptQuery.data) return null
  return (
    <PromptView
      className={className}
      key={promptQuery.data.id}
      onDeleted={onDeleted}
      prompt={promptQuery.data}
      section={section}
      showTitle={showTitle}
      tabs={tabs}
    />
  )
}

function downloadJson(filename: string, data: unknown) {
  const blob = new Blob([JSON.stringify(data, null, 2) + '\n'], {
    type: 'application/json',
  })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  anchor.click()
  // Some browsers start the download after click() returns.
  setTimeout(() => URL.revokeObjectURL(url), 0)
}

/**
 * In an organization: the organization uses the default prompt (with
 * Customize), or its override of it (with the default version it
 * copied, a notice when the default changed since, and Revert).
 */
function OrgPromptBanner({
  canRevert,
  isOverride,
  onRevert,
  orgSlug,
  prompt,
}: {
  canRevert: boolean
  isOverride: boolean
  onRevert: () => void
  orgSlug: string
  prompt: Prompt
}) {
  const queryClient = useQueryClient()
  const canCustomize = usePromptPermission('prompt:create')
  // The default prompt, for its newest version.
  const defaultQuery = useQuery({
    enabled: isOverride,
    queryFn: ({ signal }) => getPrompt(prompt.namespace, prompt.slug, signal),
    queryKey: queryKeys.prompt(prompt.namespace, prompt.slug),
  })
  const customize = useMutation({
    mutationFn: () =>
      createPromptOverride(orgSlug, prompt.namespace, prompt.slug),
    onError: (err) => toast.error(extractApiErrorDetail(err)),
    onSuccess: async () => {
      toast.success(`${prompt.ref} is now customized for this organization`)
      await queryClient.invalidateQueries({ queryKey: queryKeys.prompts() })
    },
  })
  const newest = defaultQuery.data?.latest_version
  const changed =
    isOverride &&
    newest != null &&
    prompt.based_on_version != null &&
    newest > prompt.based_on_version

  return (
    <div
      className="border-tertiary bg-secondary text-secondary my-3.5 flex items-center gap-2 rounded-md border px-3 py-2 text-sm"
      style={HAIRLINE}
    >
      <Info className="size-3.5 flex-none" />
      {isOverride ? (
        <span>
          This organization uses its own copy of the default prompt (from v
          {prompt.based_on_version}).
          {changed && ` The default has changed since: it is at v${newest}.`}
        </span>
      ) : (
        <span>
          This organization uses the default prompt. Customize it to change it
          for this organization only.
        </span>
      )}
      <div className="ml-auto flex-none">
        {isOverride
          ? canRevert && (
              <Button onClick={onRevert} size="sm" variant="outline">
                <Undo2 />
                Revert to default
              </Button>
            )
          : canCustomize && (
              <Button
                disabled={customize.isPending}
                onClick={() => customize.mutate()}
                size="sm"
              >
                <Copy />
                Customize
              </Button>
            )}
      </div>
    </div>
  )
}

function PromptView({
  className,
  onDeleted,
  prompt,
  section,
  showTitle = true,
  tabs,
}: {
  className?: string
  onDeleted?: () => void
  prompt: Prompt
  section?: PromptSection
  showTitle?: boolean
  tabs?: ReactNode
}) {
  const shows = (s: PromptSection) => section === undefined || section === s
  const queryClient = useQueryClient()
  const orgSlug = usePromptOrg()
  // In an organization, a default prompt that it does not override is
  // read only: it changes only through an override (ADR 0035).
  const inherited = orgSlug != null && prompt.scope === 'default'
  const isOverride = prompt.scope === 'override'
  const canUpdate = usePromptPermission('prompt:update') && !inherited
  const canPromote = usePromptPermission('prompt:promote') && !inherited
  const canDelete = usePromptPermission('prompt:delete') && !inherited
  const [versionParam, setVersion] = useUrlParam('version', '')
  const selectedN = Number(versionParam)
  const setSelectedN = (n: number) => setVersion(String(n))
  const [promoting, setPromoting] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)

  const versionsKey = queryKeys.promptVersions(
    prompt.namespace,
    prompt.slug,
    orgSlug,
  )
  const versionsQuery = useQuery({
    queryFn: ({ signal }) =>
      listPromptVersions(prompt.namespace, prompt.slug, signal, orgSlug),
    queryKey: versionsKey,
  })
  const versions = useMemo(() => versionsQuery.data ?? [], [versionsQuery.data])
  const version =
    versions.find((v) => v.n === selectedN) ??
    versions.find((v) => v.n === prompt.latest_version) ??
    versions[0]

  const invalidate = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: queryKeys.prompts() }),
      queryClient.invalidateQueries({ queryKey: versionsKey }),
    ])

  const promote = useMutation({
    mutationFn: async (values: PromoteValues) => {
      await setPromptLabel(
        prompt.namespace,
        prompt.slug,
        values.label,
        values.version,
        orgSlug,
      )
      if (values.makeDefault) {
        await setPromptDefaultLabel(
          prompt.namespace,
          prompt.slug,
          values.label,
          orgSlug,
        )
      }
      return values
    },
    onError: (err) => toast.error(extractApiErrorDetail(err)),
    onSettled: () => invalidate(),
    onSuccess: (values) => {
      setPromoting(false)
      toast.success(
        `${prompt.ref}@${values.label} now points at v${values.version}`,
      )
    },
  })

  const removeLabel = useMutation({
    mutationFn: (label: string) =>
      deletePromptLabel(prompt.namespace, prompt.slug, label, orgSlug),
    onError: (err) => toast.error(extractApiErrorDetail(err)),
    onSuccess: invalidate,
  })

  const remove = useMutation({
    mutationFn: () => deletePrompt(prompt.namespace, prompt.slug, orgSlug),
    onError: (err) => toast.error(extractApiErrorDetail(err)),
    onSuccess: async () => {
      setConfirmDelete(false)
      toast.success(
        isOverride
          ? `${prompt.ref} uses the default prompt again`
          : `Deleted ${prompt.ref}`,
      )
      await queryClient.invalidateQueries({
        queryKey: queryKeys.prompts(),
      })
      // An override's prompt still exists: the default.
      if (!isOverride) onDeleted?.()
    },
  })

  const shaFor = (n: number) =>
    versions.find((v) => v.n === n)?.content_sha256.slice(0, 8) ?? ''

  return (
    <div className={cn('min-w-0', className)}>
      <div className="mb-1.5 flex items-start gap-3.5">
        <div className="min-w-0">
          <div className="flex items-center gap-2.5">
            {showTitle && (
              <h1 className="text-primary font-mono text-base font-medium">
                {prompt.ref}
              </h1>
            )}
            {prompt.type && <Badge variant="neutral">{prompt.type}</Badge>}
            {prompt.kind === 'decision' && (
              <Badge variant="info">decision</Badge>
            )}
          </div>
          <p className="text-secondary mt-1 text-sm">
            {prompt.name}
            {prompt.description ? ` — ${prompt.description}` : ''}
          </p>
        </div>
        <div className="ml-auto flex items-center gap-2">
          {canDelete && !isOverride && (
            <Button
              aria-label="Delete prompt"
              className="size-9"
              onClick={() => setConfirmDelete(true)}
              size="icon"
              variant="ghost"
            >
              <Trash2 />
            </Button>
          )}
          <Button
            disabled={!version}
            onClick={() =>
              version &&
              downloadJson(
                `${prompt.namespace}-${prompt.slug}-v${version.n}.json`,
                { prompt: { ...prompt }, version },
              )
            }
            size="sm"
            variant="outline"
          >
            <Download />
            Export
          </Button>
          {canPromote && (
            <Button
              disabled={versions.length === 0}
              onClick={() => setPromoting(true)}
              size="sm"
            >
              <ArrowUpCircle />
              Promote
            </Button>
          )}
        </div>
      </div>

      {orgSlug != null && (inherited || isOverride) && (
        <OrgPromptBanner
          canRevert={canDelete}
          isOverride={isOverride}
          onRevert={() => setConfirmDelete(true)}
          orgSlug={orgSlug}
          prompt={prompt}
        />
      )}

      {tabs && <div className="mt-4">{tabs}</div>}

      {shows('overview') && (
        <>
          <div
            className="border-warning bg-warning text-warning my-3.5 flex items-center gap-2 rounded-md border px-3 py-2 text-sm"
            style={HAIRLINE}
          >
            <TriangleAlert className="size-3.5 flex-none" />
            {prompt.labels.length === 0 ? (
              <span>
                No label points at a version yet, so{' '}
                <span className="font-mono">
                  {prompt.ref}@{prompt.default_label}
                </span>{' '}
                does not resolve. Promote a version to put it in use.
              </span>
            ) : (
              <span>
                Promoting {prompt.default_label} changes what every consumer of{' '}
                <span className="font-mono">
                  {prompt.ref}@{prompt.default_label}
                </span>{' '}
                receives.
              </span>
            )}
          </div>

          {prompt.labels.length === 0 && (
            <div
              className="border-tertiary text-tertiary mb-4 rounded-lg border border-dashed px-3.5 py-3 text-sm"
              style={HAIRLINE}
            >
              No labels yet.
              {canPromote
                ? ' Use Promote to point a label at a version.'
                : ' Someone with promote permission must point a label at a version.'}
            </div>
          )}

          <div className="mb-4 grid grid-cols-1 gap-2.5 md:grid-cols-3">
            {prompt.labels.map((label) => {
              const isDefault = label.name === prompt.default_label
              return (
                <div
                  className={cn(
                    'rounded-lg border bg-primary px-3.5 py-3',
                    isDefault ? 'border-amber-border' : 'border-tertiary',
                  )}
                  key={label.name}
                  style={HAIRLINE}
                >
                  <div className="flex items-center gap-1.5">
                    <Tag className="text-tertiary size-3.5" />
                    <span className="text-primary font-mono text-sm font-medium">
                      {label.name}
                    </span>
                    {isDefault ? (
                      <span className="bg-amber-bg text-amber-text ml-auto rounded px-1.5 py-px text-[10.5px] font-medium tracking-wide uppercase">
                        default
                      </span>
                    ) : (
                      canPromote && (
                        <Button
                          aria-label={`Remove label ${label.name}`}
                          className="text-tertiary hover:text-primary ml-auto size-auto p-0 hover:bg-transparent"
                          onClick={() => removeLabel.mutate(label.name)}
                          size="icon"
                          variant="ghost"
                        >
                          <X className="size-3.5" />
                        </Button>
                      )
                    )}
                  </div>
                  <div className="mt-2 flex items-baseline gap-2">
                    <span className="text-primary font-mono text-lg font-medium tabular-nums">
                      v{label.version}
                    </span>
                    <span className="text-tertiary font-mono text-xs">
                      {shaFor(label.version)}
                    </span>
                  </div>
                  <div className="text-tertiary mt-0.5 text-xs">
                    promoted by {label.updated_by} ·{' '}
                    <RelativeTime value={label.updated_at} />
                  </div>
                </div>
              )
            })}
          </div>
        </>
      )}

      {/* Hidden, not unmounted, so an unsaved draft survives a tab switch. */}
      <div className="flex items-start gap-3.5" hidden={!shows('versions')}>
        <VersionList
          onSelect={setSelectedN}
          selectedN={version?.n}
          versions={versions}
        />
        {version ? (
          <VersionWorkspace
            canEdit={canUpdate}
            key={`${prompt.id}@${version.n}`}
            onSaved={setSelectedN}
            prompt={prompt}
            version={version}
          />
        ) : (
          versionsQuery.error != null && (
            <ErrorBanner
              error={versionsQuery.error}
              title="Failed to load versions"
            />
          )
        )}
      </div>

      {promoting && version && (
        <PromoteDialog
          initialVersion={version.n}
          onClose={() => setPromoting(false)}
          onSubmit={(values) => promote.mutate(values)}
          open
          pending={promote.isPending}
          prompt={prompt}
          versions={versions}
        />
      )}
      <ConfirmDialog
        confirmLabel={isOverride ? 'Revert' : 'Delete'}
        description={
          isOverride
            ? `Deletes this organization's ${prompt.latest_version} versions of ${prompt.ref}. The organization uses the default prompt again.`
            : `Deletes ${prompt.ref} and all ${prompt.latest_version} versions. Consumers that resolve it will fail.`
        }
        onCancel={() => setConfirmDelete(false)}
        onConfirm={() => remove.mutate()}
        open={confirmDelete}
        title={
          isOverride
            ? `Revert ${prompt.ref} to the default?`
            : `Delete ${prompt.ref}?`
        }
      />
    </div>
  )
}

function verdictKind(verdict: PromptEvalSummary['verdict']) {
  if (verdict === 'pass') return 'success' as const
  if (verdict === 'fail') return 'danger' as const
  return 'warning' as const
}

function VersionList({
  onSelect,
  selectedN,
  versions,
}: {
  onSelect: (n: number) => void
  selectedN?: number
  versions: PromptVersion[]
}) {
  return (
    <div
      className="border-tertiary bg-primary w-67 flex-none overflow-hidden rounded-lg border"
      style={HAIRLINE}
    >
      <div
        className="border-tertiary text-tertiary border-b px-3 py-2.5 text-xs font-medium tracking-wider uppercase"
        style={{ borderBottomWidth: '0.5px' }}
      >
        Versions
      </div>
      {versions.map((v) => {
        const active = v.n === selectedN
        const evaluation = v.eval_summary as
          | null
          | PromptEvalSummary
          | undefined
        return (
          <Button
            aria-current={active ? 'true' : undefined}
            className={cn(
              'block h-auto w-full rounded-none border-b border-l-2 border-tertiary px-3 py-2.5 text-left font-normal whitespace-normal last:border-b-0',
              active
                ? 'border-l-amber-border bg-amber-bg'
                : 'border-l-transparent hover:bg-secondary',
            )}
            key={v.n}
            onClick={() => onSelect(v.n)}
            style={{ borderBottomWidth: '0.5px' }}
            variant="ghost"
          >
            <div className="flex items-center gap-2">
              <span className="text-primary font-mono text-sm font-medium">
                v{v.n}
              </span>
              <span className="text-tertiary font-mono text-xs">
                {v.content_sha256.slice(0, 8)}
              </span>
              {evaluation && (
                <StatusBadge status={verdictKind(evaluation.verdict)}>
                  {evaluation.verdict}
                </StatusBadge>
              )}
            </div>
            {v.summary && (
              <div className="text-secondary mt-0.5 truncate text-xs">
                {v.summary}
              </div>
            )}
            <div className="text-tertiary mt-1 flex items-center gap-1.5 text-xs">
              <span className="truncate">{v.created_by}</span>
              <span>·</span>
              <RelativeTime value={v.created_at} variant="narrow" />
              {v.labels.map((label) => (
                <span
                  className="bg-secondary text-secondary ml-auto rounded px-1.5 font-mono text-[11px]"
                  key={label}
                >
                  @{label}
                </span>
              ))}
            </div>
          </Button>
        )
      })}
    </div>
  )
}
