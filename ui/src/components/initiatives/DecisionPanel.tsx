import { Link } from 'react-router-dom'

import { X } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { StatusBadge } from '@/components/ui/status-badge'
import { useHasPermission } from '@/hooks/useHasPermission'
import type { Initiative, InitiativeProposal } from '@/types'

import { initiativePath } from './initiativeData'
import {
  kindLabel,
  OUTCOME,
  outcomeLabel,
  ProposalBody,
  proposalTitle,
} from './proposalParts'

/** One decision beside the log: every action, and Accept and Reject. */
export function DecisionPanel({
  initiative,
  onClose,
  orgSlug,
  proposal: p,
}: {
  initiative: Initiative
  onClose: () => void
  orgSlug: string
  proposal: InitiativeProposal
}) {
  // What it takes to send the PM agent a message.
  const canRun = useHasPermission('initiative:write', orgSlug)
  const canDirect = useHasPermission('initiative:process', orgSlug)
  return (
    <aside
      aria-label="Decision"
      className="border-tertiary flex h-[35rem] min-w-0 flex-[1_1_26rem] flex-col rounded-lg border"
    >
      <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-auto p-4">
        <div className="flex items-start gap-3">
          <div className="flex min-w-0 flex-1 flex-col gap-1">
            <span className="text-tertiary text-xs">
              {kindLabel(p.actions[0])}
            </span>
            <h2 className="text-primary text-base font-medium wrap-break-word">
              {proposalTitle(p)}
            </h2>
            <StatusBadge
              className="self-start"
              status={OUTCOME[p.outcome].kind}
            >
              {outcomeLabel(p.outcome, p.may_decide)}
            </StatusBadge>
          </div>
          <Button
            aria-label="Close decision"
            onClick={onClose}
            size="sm"
            variant="ghost"
          >
            <X className="size-4" />
          </Button>
        </div>
        <p className="text-secondary text-sm wrap-break-word">{p.summary}</p>
        {/* A new one per proposal: the cleared actions are its own. */}
        <ProposalBody
          initiative={initiative}
          key={p.id}
          orgSlug={orgSlug}
          proposal={p}
        />
      </div>
      {canRun && canDirect && initiative.status === 'active' && (
        <div className="border-tertiary flex justify-end border-t px-4 py-3">
          <Button asChild size="sm" variant="outline">
            <Link to={`${initiativePath(initiative.key, 'pm')}?about=${p.id}`}>
              Discuss with PM
            </Link>
          </Button>
        </div>
      )}
    </aside>
  )
}
