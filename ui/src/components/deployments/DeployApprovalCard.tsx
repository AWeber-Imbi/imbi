// The approval of one deploy to an environment that needs one (J24). The
// Deployments tab opens it from `?env=<slug>&approve=<sha>`.
import { useState } from 'react'

import { useMutation } from '@tanstack/react-query'
import { toast } from 'sonner'

import { approveDeploy } from '@/api/deployApprovals'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { extractApiErrorDetail } from '@/lib/apiError'

interface Props {
  environment: string
  /** Called with the commit that closed: the approved one, or `sha`. */
  onDone: (sha: string) => void
  orgSlug: string
  projectId: string
  sha: string
}

export function DeployApprovalCard({
  environment,
  onDone,
  orgSlug,
  projectId,
  sha,
}: Props) {
  const [reason, setReason] = useState('')
  const approve = useMutation({
    // The commit is the variable, so a late answer names what it approved.
    mutationFn: (committish: string) =>
      approveDeploy(orgSlug, projectId, {
        committish,
        environment,
        reason: reason.trim() || undefined,
      }),
    onSuccess: (_, approved) => {
      toast.success(`Approved the deploy of ${approved.slice(0, 7)}`)
      onDone(approved)
    },
  })
  return (
    <div className="border-tertiary flex flex-col gap-3 rounded-lg border p-4">
      <p className="text-primary text-sm">
        Approve the deploy of commit{' '}
        <code className="font-mono">{sha.slice(0, 7)}</code> to{' '}
        <span className="font-medium">{environment}</span>?
      </p>
      <p className="text-tertiary text-xs">
        A member of the team of the environment approves. An administrator who
        is not a member must give a reason.
      </p>
      <Input
        aria-label="Reason"
        onChange={(e) => setReason(e.target.value)}
        placeholder="Reason (optional for a member)"
        value={reason}
      />
      {approve.error && (
        <p className="text-danger text-xs" role="alert">
          {extractApiErrorDetail(approve.error)}
        </p>
      )}
      <div className="flex gap-2">
        <Button
          disabled={approve.isPending}
          onClick={() => approve.mutate(sha)}
          size="sm"
        >
          Approve
        </Button>
        <Button onClick={() => onDone(sha)} size="sm" variant="outline">
          Cancel
        </Button>
      </div>
    </div>
  )
}
