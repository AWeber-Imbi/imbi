import { Link } from 'react-router-dom'

import { Bot, FolderKanban, Layers, Target, User } from 'lucide-react'

import { agentsPath } from '@/components/agents/agentsNav'
import { initiativePath } from '@/components/initiatives/initiativeData'
import type { DocumentAttachment } from '@/types'

import { ATTACHMENT_KIND_LABELS } from './documentsHelpers'

const KIND_ICONS: Record<DocumentAttachment['kind'], typeof User> = {
  agent: Bot,
  initiative: Target,
  project: FolderKanban,
  project_type: Layers,
  user: User,
}

/**
 * The attachment eyebrow shown above a document's title in the org-wide
 * reader, where the container no longer implies what the document is
 * bound to. Encodes the attachment kind (project, project type, agent,
 * or personal) with a matching icon and label; a project, agent, or
 * initiative name links to it.
 */
export function DocumentAttachmentBadge({
  attachment,
}: {
  attachment: DocumentAttachment
}) {
  const Icon = KIND_ICONS[attachment.kind]
  const label = ATTACHMENT_KIND_LABELS[attachment.kind]
  const name = attachment.name || attachment.id
  const href =
    attachment.kind === 'project'
      ? `/projects/${attachment.id}`
      : attachment.kind === 'agent'
        ? agentsPath('manage', attachment.id)
        : attachment.kind === 'initiative'
          ? initiativePath(attachment.id)
          : null

  return (
    <div className="mb-2.5 flex items-center gap-1.5 text-[12.5px] leading-none">
      <Icon className="text-tertiary size-3.5 shrink-0" />
      <span className="text-overline text-tertiary uppercase">{label}</span>
      <span className="text-tertiary">·</span>
      {href ? (
        <Link
          className="text-secondary hover:text-action truncate font-medium no-underline"
          to={href}
        >
          {name}
        </Link>
      ) : (
        <span className="text-secondary truncate font-medium">{name}</span>
      )}
    </div>
  )
}
