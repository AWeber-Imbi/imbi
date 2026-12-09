import { type ReactNode, useMemo, useState } from 'react'

import { useMutation } from '@tanstack/react-query'
import {
  Check,
  CheckCircle,
  Copy,
  RefreshCw,
  Upload,
  XCircle,
} from 'lucide-react'

import {
  createScoringPolicy,
  deleteScoringPolicy,
  listScoringPolicies,
  rescoreAll,
  updateScoringPolicy,
} from '@/api/endpoints'
import { SettingsCreateButton } from '@/components/settings/SettingsCreateButton'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import { SortButton, useSort } from '@/components/ui/sortable'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from '@/components/ui/tooltip'
import { useAdminCrud } from '@/hooks/useAdminCrud'
import { useAdminNav } from '@/hooks/useAdminNav'
import { useClipboard } from '@/hooks/useClipboard'
import { buildDiffPatch } from '@/lib/json-patch'
import type {
  AttributeScoringPolicy,
  EdgeAttributeScoringPolicy,
  PatchOperation,
  ScoringPolicy,
  ScoringPolicyCategory,
  ScoringPolicyCreate,
} from '@/types'

import { AdminSection } from './AdminSection'
import { ColumnPicker, useHiddenColumns } from './ColumnPicker'
import { ImportScoringPolicyDialog } from './scoring-policies/ImportScoringPolicyDialog'
import { ScoringPolicyForm } from './scoring-policies/ScoringPolicyForm'

const CATEGORY_LABELS: Record<ScoringPolicyCategory, string> = {
  age: 'Age',
  analysis_result: 'Analysis Result',
  attribute: 'Attribute',
  condition: 'Condition',
  deployment_status: 'Deployment Status',
  edge_attribute: 'Environment Attribute',
  link_presence: 'Link Presence',
  presence: 'Presence',
}

const FACET_KEYS = ['category', 'enabled', 'targets'] as const

const OPTIONAL_COLUMNS: [string, string][] = [
  ['category', 'Category'],
  ['subject', 'Subject'],
  ['weight', 'Weight'],
  ['priority', 'Priority'],
  ['targets', 'Targets'],
  ['enabled', 'Enabled'],
]

const enabledLabel = (p: ScoringPolicy) => (p.enabled ? 'Enabled' : 'Disabled')

// fallow-ignore-next-line complexity
export function ScoringPolicyManagement() {
  const {
    editPath,
    goToCreate,
    goToList,
    slug: selectedSlug,
    viewMode,
  } = useAdminNav()
  const [searchQuery, setSearchQuery] = useState('')
  const [hidden, setHidden] = useHiddenColumns('scoring-policies')
  const [rescoreResult, setRescoreResult] = useState<null | number>(null)
  const [importDialogOpen, setImportDialogOpen] = useState(false)
  const { copied: copiedSlug, copy } = useClipboard()

  const rescoreMutation = useMutation({
    mutationFn: rescoreAll,
    onSuccess: (data) => {
      setRescoreResult(data.enqueued)
      setTimeout(() => setRescoreResult(null), 4000)
    },
  })

  const {
    createMutation,
    deleteMutation,
    error,
    isLoading,
    items: policies,
    updateMutation,
  } = useAdminCrud<
    ScoringPolicy,
    ScoringPolicyCreate,
    { operations: PatchOperation[]; slug: string },
    string
  >({
    createFn: createScoringPolicy,
    deleteErrorLabel: 'scoring policy',
    deleteFn: deleteScoringPolicy,
    listFn: listScoringPolicies,
    onMutationSuccess: goToList,
    queryKey: ['scoring-policies'],
    updateFn: ({ operations, slug }) => updateScoringPolicy(slug, operations),
  })

  const selectedPolicy = useMemo(
    () => policies.find((p) => p.slug === selectedSlug) ?? null,
    [policies, selectedSlug],
  )

  const q = searchQuery.toLowerCase()
  const searched = policies.filter(
    (p) =>
      p.name.toLowerCase().includes(q) ||
      p.slug.toLowerCase().includes(q) ||
      (p.description?.toLowerCase().includes(q) ?? false) ||
      policySubjectKey(p).toLowerCase().includes(q),
  )
  const { facet, matches } = useTableFacets(
    FACET_KEYS,
    (p, key) =>
      key === 'category'
        ? [p.category]
        : key === 'enabled'
          ? [enabledLabel(p)]
          : (p.targets ?? []).length
            ? (p.targets ?? [])
            : ['All types'],
    searched,
  )
  const filteredPolicies = searched.filter(matches)
  const sort = useSort(filteredPolicies, {
    category: (p: ScoringPolicy) => CATEGORY_LABELS[p.category],
    enabled: enabledLabel,
    name: (p: ScoringPolicy) => p.name,
    priority: (p: ScoringPolicy) => p.priority,
    subject: (p: ScoringPolicy) => policySubjectKey(p),
    weight: (p: ScoringPolicy) => p.weight,
  })
  const header = (
    key: Parameters<typeof sort.toggle>[0],
    label: string,
    filter?: ReactNode,
  ) => {
    const button = (
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>
    )
    return {
      ariaSort: sort.ariaSort(key),
      header: filter ? headerWithFilter(button, filter) : button,
      key,
    }
  }

  const handleCopy = (policy: ScoringPolicy) => {
    const exportObj = policyToExportPayload(policy)
    void copy(JSON.stringify(exportObj, null, 2), policy.slug)
  }

  const handleImport = (data: ScoringPolicyCreate) => {
    createMutation.mutate(data, {
      onSuccess: () => setImportDialogOpen(false),
    })
  }

  const handleOpenImport = () => {
    createMutation.reset()
    setImportDialogOpen(true)
  }

  // fallow-ignore-next-line complexity
  const handleSave = (data: ScoringPolicyCreate) => {
    if (viewMode === 'create') {
      createMutation.mutate(data)
    } else if (selectedSlug && selectedPolicy) {
      const operations = buildDiffPatch(
        selectedPolicy as unknown as Record<string, unknown>,
        data as unknown as Record<string, unknown>,
        { fields: Object.keys(data) },
      )
      if (operations.length === 0) {
        goToList()
        return
      }
      updateMutation.mutate({ operations, slug: selectedSlug })
    }
  }

  const handleCancel = () => {
    createMutation.reset()
    updateMutation.reset()
    goToList()
  }

  if (viewMode === 'create' || viewMode === 'edit') {
    return (
      <ScoringPolicyForm
        error={createMutation.error ?? updateMutation.error}
        isLoading={createMutation.isPending || updateMutation.isPending}
        onCancel={handleCancel}
        onSave={handleSave}
        policy={viewMode === 'edit' ? selectedPolicy : null}
      />
    )
  }

  return (
    <>
      <AdminSection
        error={error}
        errorTitle="Failed to load scoring policies"
        headerActions={
          <>
            <ColumnPicker
              columns={OPTIONAL_COLUMNS}
              hidden={hidden}
              onChange={setHidden}
            />
            <Button onClick={handleOpenImport} variant="outline">
              <Upload className="mr-2 size-4" />
              Import
            </Button>
            <Button
              disabled={rescoreMutation.isPending}
              onClick={() => rescoreMutation.mutate()}
              variant="outline"
            >
              <RefreshCw
                className={`mr-2 size-4 ${rescoreMutation.isPending ? 'animate-spin' : ''}`}
              />
              {rescoreResult !== null
                ? `Enqueued ${rescoreResult}`
                : 'Recompute Scores'}
            </Button>
          </>
        }
        onSearchChange={setSearchQuery}
        search={searchQuery}
        searchPlaceholder="Search policies..."
      >
        <SettingsCreateButton label="New policy" onClick={goToCreate} />
        <AdminTable<ScoringPolicy>
          actions={(p) => (
            <TooltipProvider delayDuration={200}>
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    aria-label={`Copy ${p.name}`}
                    onClick={(e) => {
                      e.stopPropagation()
                      handleCopy(p)
                    }}
                    size="sm"
                    variant="ghost"
                  >
                    {copiedSlug === p.slug ? (
                      <Check className="size-4 text-green-500" />
                    ) : (
                      <Copy className="text-secondary size-4" />
                    )}
                  </Button>
                </TooltipTrigger>
                <TooltipContent>
                  <p>Copy Definition</p>
                </TooltipContent>
              </Tooltip>
            </TooltipProvider>
          )}
          columns={(
            [
              {
                ...header('name', 'Policy'),
                render: (p) => (
                  <div>
                    <div className="text-primary font-medium">{p.name}</div>
                    {p.description && (
                      <div className="text-tertiary mt-0.5 text-xs">
                        {p.description}
                      </div>
                    )}
                  </div>
                ),
              },
              {
                ...header(
                  'category',
                  'Category',
                  facet(
                    'category',
                    'Category',
                    (c) => CATEGORY_LABELS[c as ScoringPolicyCategory] ?? c,
                  ),
                ),
                render: (p) => (
                  <span className="bg-secondary text-secondary rounded px-1.5 py-0.5 text-xs whitespace-nowrap">
                    {CATEGORY_LABELS[p.category]}
                  </span>
                ),
              },
              {
                ...header('subject', 'Subject'),
                render: (p) => (
                  <span className="text-secondary font-mono text-xs">
                    {policySubjectKey(p)}
                  </span>
                ),
              },
              {
                ...header('weight', 'Weight'),
                cellAlign: 'right',
                headerAlign: 'right',
                render: (p) => (
                  <span className="text-secondary">{p.weight}</span>
                ),
              },
              {
                ...header('priority', 'Priority'),
                cellAlign: 'right',
                headerAlign: 'right',
                render: (p) => (
                  <span className="text-secondary">{p.priority}</span>
                ),
              },
              {
                header: headerWithFilter(
                  'Targets',
                  facet('targets', 'Targets', (t) => t),
                ),
                key: 'targets',
                render: (p) => (
                  <span className="text-tertiary text-xs">
                    {(p.targets ?? []).length === 0
                      ? 'All types'
                      : (p.targets ?? []).join(', ')}
                  </span>
                ),
              },
              {
                ...header(
                  'enabled',
                  'Enabled',
                  facet('enabled', 'Enabled', (v) => v),
                ),
                cellAlign: 'center',
                headerAlign: 'center',
                render: (p) =>
                  p.enabled ? (
                    <CheckCircle
                      aria-label="Enabled"
                      className="text-success mx-auto size-4"
                    />
                  ) : (
                    <XCircle
                      aria-label="Disabled"
                      className="text-tertiary mx-auto size-4"
                    />
                  ),
              },
            ] satisfies AdminTableColumn<ScoringPolicy>[]
          ).filter((c) => !hidden.includes(c.key))}
          emptyMessage={
            filteredPolicies.length < policies.length
              ? 'No policies match your filters.'
              : 'No scoring policies defined yet.'
          }
          getDeleteLabel={(p) => p.name}
          getRowHref={(p) => editPath(p.slug)}
          getRowKey={(p) => p.slug}
          isDeleting={deleteMutation.isPending}
          loading={isLoading}
          onDelete={(p) => deleteMutation.mutate(p.slug)}
          rows={sort.sorted}
        />
      </AdminSection>

      <ImportScoringPolicyDialog
        apiError={createMutation.error}
        isLoading={createMutation.isPending}
        isOpen={importDialogOpen}
        onClose={() => setImportDialogOpen(false)}
        onImport={handleImport}
      />
    </>
  )
}

function attributeExport(
  policy: AttributeScoringPolicy | EdgeAttributeScoringPolicy,
): Record<string, unknown> {
  const out: Record<string, unknown> = { attribute_name: policy.attribute_name }
  if (policy.value_score_map) out.value_score_map = policy.value_score_map
  if (policy.range_score_map) out.range_score_map = policy.range_score_map
  return out
}

// fallow-ignore-next-line complexity
function categorySpecificExport(
  policy: ScoringPolicy,
): Record<string, unknown> {
  switch (policy.category) {
    case 'age':
      return {
        age_score_map: policy.age_score_map,
        attribute_name: policy.attribute_name,
      }
    case 'analysis_result':
      return {
        result_slug: policy.result_slug,
        ...(policy.status_score_map
          ? { status_score_map: policy.status_score_map }
          : {}),
      }
    case 'attribute':
      return attributeExport(policy)
    case 'condition':
      return {
        condition: policy.condition,
        false_score: policy.false_score,
        true_score: policy.true_score,
      }
    case 'deployment_status':
      return {
        environment_slug: policy.environment_slug,
        ...(policy.status_score_map
          ? { status_score_map: policy.status_score_map }
          : {}),
      }
    case 'edge_attribute':
      return {
        ...attributeExport(policy),
        ...presenceExport({
          missing_score: policy.missing_score,
          present_score: policy.present_score,
          subject: policy.environment_slug
            ? { environment_slug: policy.environment_slug }
            : {},
        }),
      }
    case 'link_presence':
      return presenceExport({
        missing_score: policy.missing_score,
        present_score: policy.present_score,
        subject: { link_slug: policy.link_slug },
      })
    case 'presence':
      return presenceExport({
        missing_score: policy.missing_score,
        present_score: policy.present_score,
        subject: { attribute_name: policy.attribute_name },
      })
  }
}

function policySubjectKey(policy: ScoringPolicy): string {
  if (policy.category === 'link_presence') return policy.link_slug
  if (policy.category === 'analysis_result') return policy.result_slug
  if (policy.category === 'deployment_status') return policy.environment_slug
  if (policy.category === 'condition') return ''
  return policy.attribute_name
}

function policyToExportPayload(policy: ScoringPolicy): Record<string, unknown> {
  const base: Record<string, unknown> = {
    category: policy.category,
    enabled: policy.enabled,
    name: policy.name,
    priority: policy.priority,
    slug: policy.slug,
    targets: policy.targets ?? [],
    weight: policy.weight,
  }
  if (policy.description) base.description = policy.description
  return { ...base, ...categorySpecificExport(policy) }
}

function presenceExport(args: {
  missing_score?: null | number
  present_score?: null | number
  subject: Record<string, unknown>
}): Record<string, unknown> {
  const out: Record<string, unknown> = { ...args.subject }
  if (args.present_score != null) out.present_score = args.present_score
  if (args.missing_score != null) out.missing_score = args.missing_score
  return out
}
