import { type ReactNode, useMemo, useState } from 'react'

import { Webhook as WebhookIcon } from 'lucide-react'

import {
  createWebhook,
  deleteWebhook,
  listWebhooks,
  updateWebhook,
} from '@/api/endpoints'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Card, CardContent, CardDescription } from '@/components/ui/card'
import { SortButton, useSort } from '@/components/ui/sortable'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useAdminCrud } from '@/hooks/useAdminCrud'
import { useAdminNav } from '@/hooks/useAdminNav'
import { buildDiffPatch } from '@/lib/json-patch'
import type { PatchOperation, Webhook, WebhookCreate } from '@/types'

import { AdminSection } from './AdminSection'
import { ColumnPicker, useHiddenColumns } from './ColumnPicker'
import { WebhookDetail } from './webhooks/WebhookDetail'
import { WebhookForm, type WebhookSaveData } from './webhooks/WebhookForm'

const integrationOf = (wh: Webhook) =>
  (wh.integration?.name as string | undefined) ?? ''

const SORT = {
  integration: integrationOf,
  name: (wh: Webhook) => wh.name,
  path: (wh: Webhook) => wh.notification_path,
  rules: (wh: Webhook) => wh.rules.length,
}

type SortKey = keyof typeof SORT

const OPTIONAL_COLUMNS: [string, string][] = [
  ['path', 'Path'],
  ['integration', 'Integration'],
  ['rules', 'Rules'],
]

export function WebhookManagement() {
  const { selectedOrganization } = useOrganization()
  const {
    editPath,
    goToCreate,
    goToEdit,
    goToList,
    slug: selectedSlug,
    viewMode,
  } = useAdminNav()
  const [searchQuery, setSearchQuery] = useState('')
  const [hidden, setHidden] = useHiddenColumns('webhooks')

  const orgSlug = selectedOrganization?.slug

  const {
    createMutation,
    deleteMutation,
    error,
    isLoading,
    items: webhooks,
    updateMutation,
  } = useAdminCrud<
    Webhook,
    WebhookCreate,
    { operations: PatchOperation[]; slug: string },
    string
  >({
    createFn: (data) => {
      if (!orgSlug) throw new Error('No organization selected')
      return createWebhook(orgSlug, data)
    },
    deleteErrorLabel: 'webhook',
    deleteFn: (webhookSlug) => {
      if (!orgSlug) throw new Error('No organization selected')
      return deleteWebhook(orgSlug, webhookSlug)
    },
    listFn: orgSlug ? (signal) => listWebhooks(orgSlug, signal) : null,
    onMutationSuccess: goToList,
    queryKey: ['webhooks', orgSlug],
    updateFn: ({ operations, slug: webhookSlug }) => {
      if (!orgSlug) throw new Error('No organization selected')
      return updateWebhook(orgSlug, webhookSlug, operations)
    },
  })

  const { facet, matches } = useTableFacets(
    ['integration'] as const,
    (wh: Webhook) => [integrationOf(wh)],
    webhooks,
  )
  const query = searchQuery.toLowerCase()
  const filteredWebhooks = webhooks.filter(
    (wh) =>
      matches(wh) &&
      `${wh.name} ${wh.slug} ${wh.notification_path} ${wh.description ?? ''}`
        .toLowerCase()
        .includes(query),
  )
  const sort = useSort(filteredWebhooks, SORT)
  const header = (key: SortKey, label: string, filter?: ReactNode) => ({
    ariaSort: sort.ariaSort(key),
    header: headerWithFilter(
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>,
      filter,
    ),
    key,
  })

  const selectedWebhook = useMemo(
    () => webhooks.find((w) => w.slug === selectedSlug) || null,
    [webhooks, selectedSlug],
  )

  const handleDelete = (wh: Webhook) => {
    deleteMutation.mutate(wh.slug)
  }

  const handleSave = (data: WebhookSaveData) => {
    if (viewMode === 'create') {
      // slug is not included in create payload — it's system-generated.
      const { slug: _slug, ...createData } = data
      createMutation.mutate(createData)
    } else if (selectedSlug && selectedWebhook) {
      // diff against all editable fields, including slug.
      const fields = Object.keys(data).filter(
        (k) => k !== 'id' && k !== 'notification_path',
      )
      const operations = buildDiffPatch(
        selectedWebhook as unknown as Record<string, unknown>,
        data as unknown as Record<string, unknown>,
        { fields },
      )
      if (operations.length === 0) {
        goToList()
        return
      }
      updateMutation.mutate({ operations, slug: selectedSlug })
    }
  }

  if (viewMode === 'create' || viewMode === 'edit') {
    return (
      <WebhookForm
        error={createMutation.error || updateMutation.error}
        isLoading={createMutation.isPending || updateMutation.isPending}
        onCancel={goToList}
        onSave={handleSave}
        webhook={viewMode === 'edit' ? selectedWebhook : null}
      />
    )
  }

  if (viewMode === 'detail' && selectedWebhook) {
    return (
      <WebhookDetail
        onBack={goToList}
        onEdit={() => goToEdit(selectedWebhook.slug)}
        webhook={selectedWebhook}
      />
    )
  }

  return (
    <AdminSection
      createLabel="New Webhook"
      error={error}
      errorTitle="Failed to load webhooks"
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      onCreate={goToCreate}
      onSearchChange={setSearchQuery}
      search={searchQuery}
      searchPlaceholder="Search webhooks..."
    >
      {/* Stats */}
      <div className="grid grid-cols-2 gap-4 md:grid-cols-3">
        <Card>
          <CardContent className="p-4">
            <CardDescription className="text-secondary">
              Total Webhooks
            </CardDescription>
            <div className="text-primary mt-1 text-2xl">
              {filteredWebhooks.length}
            </div>
          </CardContent>
        </Card>
        <Card>
          <CardContent className="p-4">
            <CardDescription className="text-secondary">
              With Integration
            </CardDescription>
            <div className="text-info mt-1 text-2xl">
              {filteredWebhooks.filter((w) => w.integration).length}
            </div>
          </CardContent>
        </Card>
        <Card>
          <CardContent className="p-4">
            <CardDescription className="text-secondary">
              Total Rules
            </CardDescription>
            <div className="mt-1 text-2xl text-purple-600 dark:text-purple-400">
              {filteredWebhooks.reduce((sum, w) => sum + w.rules.length, 0)}
            </div>
          </CardContent>
        </Card>
      </div>

      {/* Webhooks Table */}
      <AdminTable
        columns={(
          [
            {
              ...header('name', 'Webhook'),
              render: (wh) => (
                <div className="flex items-center gap-3">
                  <div
                    className={
                      'flex size-8 shrink-0 items-center justify-center rounded-lg bg-indigo-50 dark:bg-indigo-900/30'
                    }
                  >
                    <WebhookIcon className="size-4 text-indigo-600 dark:text-indigo-400" />
                  </div>
                  <div>
                    <div className="text-primary font-medium">{wh.name}</div>
                    {wh.description && (
                      <div className="text-tertiary max-w-xs truncate text-sm">
                        {wh.description}
                      </div>
                    )}
                  </div>
                </div>
              ),
            },
            {
              ...header('path', 'Path'),
              render: (wh) => (
                <span className="text-tertiary font-mono text-xs">
                  {wh.notification_path}
                </span>
              ),
            },
            {
              ...header(
                'integration',
                'Integration',
                facet('integration', 'Integration', (v) => v || 'None'),
              ),
              render: (wh) =>
                integrationOf(wh) || <span className="text-tertiary">—</span>,
            },
            {
              ...header('rules', 'Rules'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (wh) => (
                <span className="text-secondary">{wh.rules.length}</span>
              ),
            },
          ] satisfies AdminTableColumn<Webhook>[]
        ).filter((c) => !hidden.includes(c.key))}
        emptyMessage={
          filteredWebhooks.length < webhooks.length
            ? 'No webhooks found matching your search.'
            : selectedOrganization
              ? `No webhooks in ${selectedOrganization.name} yet.`
              : 'No webhooks created yet.'
        }
        getDeleteLabel={(wh) => wh.name}
        getRowHref={(wh) => editPath(wh.slug)}
        getRowKey={(wh) => wh.slug}
        isDeleting={deleteMutation.isPending}
        loading={isLoading}
        onDelete={handleDelete}
        rows={sort.sorted}
      />
    </AdminSection>
  )
}
