import { useMemo } from 'react'

import {
  createAgentDocument,
  deleteOrgDocument,
  listAgentDocuments,
  patchOrgDocument,
} from '@/api/endpoints'
import {
  type DocumentsScope,
  DocumentsTab,
} from '@/components/documents/DocumentsTab'

import { agentsPath } from './agentsNav'

interface Props {
  agentSlug: string
  initialAction?: string
  initialDocumentId?: string
  orgSlug: string
}

/**
 * The agent Documents tab: the documents attached to this agent. The
 * org-wide Documents page hides these unless asked to show them.
 */
export function AgentDocumentsTab({
  agentSlug,
  initialAction,
  initialDocumentId,
  orgSlug,
}: Props) {
  const scope = useMemo<DocumentsScope>(
    () => ({
      basePath: agentsPath('manage', agentSlug, 'documents'),
      commentsProjectId: null,
      create: (draft) => createAgentDocument(orgSlug, agentSlug, draft),
      emptyHeading: 'No documents yet for this agent',
      list: (signal) => listAgentDocuments(orgSlug, agentSlug, signal),
      patch: (documentId, operations) =>
        patchOrgDocument(orgSlug, documentId, operations),
      queryKey: ['agentDocuments', orgSlug, agentSlug] as const,
      remove: (documentId) => deleteOrgDocument(orgSlug, documentId),
      templateContext: 'agent',
    }),
    [orgSlug, agentSlug],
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
