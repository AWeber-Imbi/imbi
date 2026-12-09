import { useMemo, useState } from 'react'

import { StickyNote } from 'lucide-react'

import {
  createDocumentTemplate,
  deleteDocumentTemplate,
  listDocumentTemplates,
  updateDocumentTemplate,
} from '@/api/endpoints'
import { SettingsCreateButton } from '@/components/settings/SettingsCreateButton'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { EntityIcon } from '@/components/ui/entity-icon'
import { SortButton, useSort } from '@/components/ui/sortable'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useAdminCrud } from '@/hooks/useAdminCrud'
import { useAdminNav } from '@/hooks/useAdminNav'
import { formatRelativeDate } from '@/lib/formatDate'
import { buildDiffPatch } from '@/lib/json-patch'
import type {
  DocumentTemplate,
  DocumentTemplateCreate,
  PatchOperation,
} from '@/types'

import { AdminSection } from './AdminSection'
import { ColumnPicker, useHiddenColumns } from './ColumnPicker'
import { DocumentTemplateForm } from './document-templates/DocumentTemplateForm'

const SORT = {
  name: (t: DocumentTemplate) => t.name,
  project_types: (t: DocumentTemplate) => t.project_type_slugs?.length ?? 0,
  slug: (t: DocumentTemplate) => t.slug,
  sort_order: (t: DocumentTemplate) => t.sort_order ?? 0,
  tags: (t: DocumentTemplate) => t.tags?.length ?? 0,
  updated: (t: DocumentTemplate) =>
    Date.parse(t.updated_at ?? t.created_at ?? ''),
}

type SortKey = keyof typeof SORT

const OPTIONAL_COLUMNS: [string, string][] = [
  ['slug', 'Slug'],
  ['project_types', 'Project types'],
  ['tags', 'Tags'],
  ['sort_order', 'Sort order'],
  ['updated', 'Last updated'],
]

export function DocumentTemplateManagement() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug
  const {
    editPath,
    goToCreate,
    goToList,
    slug: selectedSlug,
    viewMode,
  } = useAdminNav()
  const [searchQuery, setSearchQuery] = useState('')
  const [hidden, setHidden] = useHiddenColumns('document-templates')

  const {
    createMutation,
    deleteMutation,
    error,
    isLoading,
    items: documentTemplates,
    updateMutation,
  } = useAdminCrud<
    DocumentTemplate,
    { data: DocumentTemplateCreate; orgSlug: string },
    { operations: PatchOperation[]; orgSlug: string; slug: string },
    { orgSlug: string; slug: string }
  >({
    createFn: ({ data, orgSlug }) => createDocumentTemplate(orgSlug, data),
    deleteErrorLabel: 'document template',
    deleteFn: ({ orgSlug, slug }) => deleteDocumentTemplate(orgSlug, slug),
    listFn: orgSlug ? (signal) => listDocumentTemplates(orgSlug, signal) : null,
    onMutationSuccess: goToList,
    queryKey: ['documentTemplates', orgSlug],
    updateFn: ({ operations, orgSlug, slug }) =>
      updateDocumentTemplate(orgSlug, slug, operations),
  })

  const filteredDocumentTemplates = documentTemplates.filter((nt) => {
    if (searchQuery) {
      const query = searchQuery.toLowerCase()
      return (
        nt.name.toLowerCase().includes(query) ||
        nt.slug.toLowerCase().includes(query) ||
        (nt.description?.toLowerCase().includes(query) ?? false)
      )
    }
    return true
  })

  const sort = useSort(filteredDocumentTemplates, SORT)
  const header = (key: SortKey, label: string) => ({
    ariaSort: sort.ariaSort(key),
    header: (
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>
    ),
    key,
  })

  const selectedDocumentTemplate = useMemo(
    () => documentTemplates.find((nt) => nt.slug === selectedSlug) || null,
    [documentTemplates, selectedSlug],
  )

  const handleDelete = (nt: DocumentTemplate) => {
    deleteMutation.mutate({ orgSlug: nt.organization.slug, slug: nt.slug })
  }

  const handleSave = (formOrgSlug: string, data: DocumentTemplateCreate) => {
    if (viewMode === 'create') {
      createMutation.mutate({ data, orgSlug: formOrgSlug })
    } else if (selectedSlug && selectedDocumentTemplate) {
      const beforeFields: Record<string, unknown> = {
        content: selectedDocumentTemplate.content ?? '',
        description: selectedDocumentTemplate.description ?? null,
        icon: selectedDocumentTemplate.icon ?? null,
        name: selectedDocumentTemplate.name,
        project_type_slugs: selectedDocumentTemplate.project_type_slugs ?? [],
        slug: selectedDocumentTemplate.slug,
        sort_order: selectedDocumentTemplate.sort_order ?? 0,
        tags: (selectedDocumentTemplate.tags ?? []).map((t) => t.slug),
        title: selectedDocumentTemplate.title ?? null,
      }
      const operations = buildDiffPatch(
        beforeFields,
        data as unknown as Record<string, unknown>,
        { fields: Object.keys(data) },
      )
      if (operations.length === 0) {
        goToList()
        return
      }
      updateMutation.mutate({
        operations,
        orgSlug: selectedDocumentTemplate.organization.slug || formOrgSlug,
        slug: selectedSlug,
      })
    }
  }

  const handleCancel = () => {
    goToList()
  }

  if (!orgSlug && !isLoading && !error) {
    return (
      <div className="text-tertiary py-12 text-center">
        Select an organization to manage document templates.
      </div>
    )
  }

  if (viewMode === 'edit' && !selectedDocumentTemplate) {
    return (
      <div className="text-tertiary py-12 text-center">
        {isLoading
          ? 'Loading document template...'
          : 'Document template not found.'}
      </div>
    )
  }

  if (viewMode === 'create' || viewMode === 'edit') {
    return (
      <DocumentTemplateForm
        documentTemplate={selectedDocumentTemplate}
        error={createMutation.error || updateMutation.error}
        isLoading={createMutation.isPending || updateMutation.isPending}
        key={selectedSlug ?? 'create'}
        onCancel={handleCancel}
        onSave={handleSave}
      />
    )
  }

  if (viewMode === 'detail' && selectedDocumentTemplate) {
    return (
      <DocumentTemplateForm
        documentTemplate={selectedDocumentTemplate}
        error={updateMutation.error}
        isLoading={updateMutation.isPending}
        onCancel={handleCancel}
        onSave={handleSave}
      />
    )
  }

  return (
    <AdminSection
      error={error}
      errorTitle="Failed to load document templates"
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      onSearchChange={setSearchQuery}
      search={searchQuery}
      searchPlaceholder="Search document templates..."
    >
      <SettingsCreateButton
        label="New document template"
        onClick={goToCreate}
      />
      <AdminTable
        columns={(
          [
            {
              ...header('name', 'Name'),
              render: (nt) => (
                <div className="flex items-center gap-3">
                  <div className="bg-info flex size-8 shrink-0 items-center justify-center rounded-lg">
                    {nt.icon ? (
                      <EntityIcon
                        className="size-5 object-cover"
                        icon={nt.icon}
                      />
                    ) : (
                      <StickyNote className="text-info size-4" />
                    )}
                  </div>
                  <div>
                    <div className="text-primary font-medium">{nt.name}</div>
                    {nt.description && (
                      <div className="text-tertiary text-sm">
                        {nt.description}
                      </div>
                    )}
                  </div>
                </div>
              ),
            },
            {
              ...header('slug', 'Slug'),
              render: (nt) => (
                <span className="text-tertiary font-mono text-xs">
                  {nt.slug}
                </span>
              ),
            },
            {
              ...header('project_types', 'Project types'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (nt) => {
                const count = nt.project_type_slugs?.length ?? 0
                return (
                  <span
                    className={count === 0 ? 'text-tertiary' : 'text-secondary'}
                  >
                    {count === 0 ? 'All' : count}
                  </span>
                )
              },
            },
            {
              ...header('tags', 'Tags'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (nt) => <Count value={nt.tags?.length ?? 0} />,
            },
            {
              ...header('sort_order', 'Sort order'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (nt) => (
                <span className="text-secondary">{nt.sort_order ?? 0}</span>
              ),
            },
            {
              ...header('updated', 'Last updated'),
              render: (nt) =>
                formatRelativeDate(nt.updated_at ?? nt.created_at),
            },
          ] satisfies AdminTableColumn<DocumentTemplate>[]
        ).filter((c) => !hidden.includes(c.key))}
        emptyMessage={
          searchQuery
            ? 'No document templates found matching your search.'
            : selectedOrganization
              ? `No document templates in ${selectedOrganization.name} yet.`
              : 'No document templates created yet.'
        }
        getDeleteLabel={(nt) => nt.name}
        getRowHref={(nt) => editPath(nt.slug)}
        getRowKey={(nt) => nt.slug}
        isDeleting={deleteMutation.isPending}
        loading={isLoading}
        onDelete={handleDelete}
        rows={sort.sorted}
      />
    </AdminSection>
  )
}

/** A count, muted at zero. */
function Count({ value }: { value: number }) {
  return (
    <span className={value === 0 ? 'text-tertiary' : 'text-secondary'}>
      {value}
    </span>
  )
}
