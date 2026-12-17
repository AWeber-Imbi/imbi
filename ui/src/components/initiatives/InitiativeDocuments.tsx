import { useMemo } from 'react'

import {
  createInitiativeDocument,
  deleteOrgDocument,
  listInitiativeDocuments,
  patchOrgDocument,
} from '@/api/endpoints'
import {
  type DocumentsScope,
  DocumentsTab,
} from '@/components/documents/DocumentsTab'

import { initiativePath } from './initiativeData'

/** The documents attached to an initiative. */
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
  const scope = useMemo<DocumentsScope>(
    () => ({
      basePath: initiativePath(initiativeKey, 'documents'),
      commentsProjectId: null,
      create: (draft) =>
        createInitiativeDocument(orgSlug, initiativeKey, draft),
      emptyHeading: 'No documents yet for this initiative',
      list: (signal) => listInitiativeDocuments(orgSlug, initiativeKey, signal),
      patch: (documentId, operations) =>
        patchOrgDocument(orgSlug, documentId, operations),
      queryKey: ['initiativeDocuments', orgSlug, initiativeKey] as const,
      remove: (documentId) => deleteOrgDocument(orgSlug, documentId),
      templateContext: 'initiative',
    }),
    [orgSlug, initiativeKey],
  )
  return (
    <DocumentsTab
      initialAction={initialAction}
      initialDocumentId={initialDocumentId}
      orgSlug={orgSlug}
      scope={scope}
    />
  )
}
