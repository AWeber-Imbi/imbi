import { useMemo } from 'react'

import { useQuery } from '@tanstack/react-query'

import {
  createInitiativeDocument,
  deleteOrgDocument,
  listInitiativeDocuments,
  listOrgDocuments,
  patchOrgDocument,
  unlinkInitiativeDocument,
} from '@/api/endpoints'
import {
  type DocumentsScope,
  DocumentsTab,
} from '@/components/documents/DocumentsTab'
import { Combobox } from '@/components/ui/combobox'
import { useHasPermission } from '@/hooks/useHasPermission'
import { queryKeys } from '@/lib/queryKeys'
import type { Document } from '@/types'

import { initiativePath, useLinkInitiativeDocument } from './initiativeData'

/** The documents of an initiative: its own, and those linked to it. */
export function InitiativeDocuments({
  initialAction,
  initialDocumentId,
  initiativeKey,
  orgSlug,
}: {
  initialAction?: string
  initialDocumentId?: string
  initiativeKey: string
  orgSlug: string
}) {
  const scope = useMemo<DocumentsScope>(() => {
    // A linked document belongs to something else: remove takes the link
    // away and keeps the document.
    const isLinked = (document: Document) =>
      document.initiatives.some((i) => i.key === initiativeKey)
    return {
      basePath: initiativePath(initiativeKey, 'documents'),
      commentsProjectId: null,
      create: (draft) =>
        createInitiativeDocument(orgSlug, initiativeKey, draft),
      emptyHeading: 'No documents yet for this initiative',
      list: (signal) => listInitiativeDocuments(orgSlug, initiativeKey, signal),
      patch: (documentId, operations) =>
        patchOrgDocument(orgSlug, documentId, operations),
      queryKey: queryKeys.initiatives(orgSlug, initiativeKey, 'documents'),
      remove: (document) =>
        isLinked(document)
          ? unlinkInitiativeDocument(orgSlug, initiativeKey, document.id)
          : deleteOrgDocument(orgSlug, document.id),
      templateContext: 'initiative',
      unlinks: isLinked,
    }
  }, [orgSlug, initiativeKey])
  return (
    <div className="flex flex-col gap-3">
      <LinkDocument initiativeKey={initiativeKey} orgSlug={orgSlug} />
      <DocumentsTab
        initialAction={initialAction}
        initialDocumentId={initialDocumentId}
        orgSlug={orgSlug}
        scope={scope}
      />
    </div>
  )
}

/** Link a document that exists in the org to the initiative (A18). */
function LinkDocument({
  initiativeKey,
  orgSlug,
}: {
  initiativeKey: string
  orgSlug: string
}) {
  const canLink = useHasPermission('initiative:write', orgSlug)
  const { data: documents = [] } = useQuery({
    enabled: canLink,
    queryFn: ({ signal }) => listOrgDocuments(orgSlug, undefined, signal),
    queryKey: ['orgDocuments', orgSlug, 'link'] as const,
  })
  const link = useLinkInitiativeDocument(orgSlug)
  if (!canLink) return null
  return (
    <div className="flex items-center gap-2">
      <Combobox
        className="h-8 w-80"
        disabled={link.isPending}
        onChange={(id) =>
          id && link.mutate({ documentId: id, key: initiativeKey })
        }
        options={documents
          .filter(
            (d) =>
              d.attached_to?.id !== initiativeKey &&
              !d.initiatives.some((i) => i.key === initiativeKey),
          )
          .map((d) => ({ label: d.title, value: d.id }))}
        placeholder="Link a document…"
        value=""
      />
    </div>
  )
}
