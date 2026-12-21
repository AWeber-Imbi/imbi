import { getTeamReviewLimit, setTeamReviewLimit } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useTeamSetting } from '@/hooks/useTeamSetting'
import { queryKeys } from '@/lib/queryKeys'

/** The most tickets of the team that wait for a review before its new
 *  agent work waits (PRD G7). */
export function TeamReviewLimitField({
  orgSlug,
  teamSlug,
}: {
  orgSlug: string
  teamSlug: string
}) {
  const { canUpdate, data, draft, isError, refetch, save, setDraft } =
    useTeamSetting({
      get: (signal) => getTeamReviewLimit(orgSlug, teamSlug, signal),
      orgSlug,
      queryKey: queryKeys.teamReviewLimit(orgSlug, teamSlug),
      set: (limit: null | number) =>
        setTeamReviewLimit(orgSlug, teamSlug, limit),
    })
  if (!data) {
    return isError ? (
      <p className="text-danger flex items-center gap-2 text-xs">
        Could not load the review limit.
        <Button onClick={() => void refetch()} size="sm" variant="ghost">
          Retry
        </Button>
      </p>
    ) : null
  }
  const full = data.review_limit !== null && data.waiting >= data.review_limit
  const status = (
    <p
      className={
        full ? 'text-danger mt-1 text-xs' : 'text-tertiary mt-1 text-xs'
      }
    >
      {data.waiting} waiting for a review now.
      {full && ' The queue is full: new agent work of the team waits.'}
    </p>
  )
  if (!canUpdate) {
    return (
      <>
        <div className="text-primary">{data.review_limit ?? 'No limit'}</div>
        {status}
      </>
    )
  }
  const stored = data.review_limit === null ? '' : String(data.review_limit)
  const value = (draft ?? stored).trim()
  return (
    <form
      onSubmit={(e) => {
        e.preventDefault()
        save.mutate(value === '' ? null : Number(value))
      }}
    >
      <div className="flex gap-2">
        <Input
          aria-label="Review limit"
          className="w-28"
          disabled={save.isPending}
          max={1000}
          min={0}
          onChange={(e) => setDraft(e.target.value)}
          placeholder="No limit"
          type="number"
          value={draft ?? stored}
        />
        <Button
          disabled={save.isPending || value === stored}
          type="submit"
          variant="outline"
        >
          Save
        </Button>
      </div>
      {status}
    </form>
  )
}
