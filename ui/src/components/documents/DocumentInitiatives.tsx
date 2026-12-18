// The initiatives that a document is linked to (A18), with a link to
// each, and a picker that links the document to one more.
import { Link } from 'react-router-dom'

import {
  initiativePath,
  useLinkInitiativeDocument,
} from '@/components/initiatives/initiativeData'
import { InitiativePicker } from '@/components/initiatives/parts'
import { Badge } from '@/components/ui/badge'
import { useHasPermission } from '@/hooks/useHasPermission'
import type { Document } from '@/types'

export function DocumentInitiatives({
  document,
  orgSlug,
}: {
  document: Document
  orgSlug: string
}) {
  const canLink = useHasPermission('initiative:write', orgSlug)
  const link = useLinkInitiativeDocument(orgSlug)
  if (!document.initiatives.length && !canLink) return null
  const own =
    document.attached_to?.kind === 'initiative' ? [document.attached_to.id] : []
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      {document.initiatives.map((i) => (
        <Link key={i.key} to={initiativePath(i.key, 'documents', document.id)}>
          <Badge variant="outline">{i.name}</Badge>
        </Link>
      ))}
      {canLink && (
        <InitiativePicker
          className="h-7 w-48"
          disabled={link.isPending}
          exclude={[...own, ...document.initiatives.map((i) => i.key)]}
          none={null}
          onChange={(key) =>
            key && link.mutate({ documentId: document.id, key })
          }
          orgSlug={orgSlug}
          placeholder="Link to an initiative…"
          value=""
        />
      )}
    </div>
  )
}
