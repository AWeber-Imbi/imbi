import { RelativeTime } from '@/components/ui/RelativeTime'
import type { Initiative } from '@/types'

/** The time and error code of the last PM run, when it failed. */
export function PMFailure({ initiative }: { initiative: Initiative }) {
  if (!initiative.pm_failed_at) return null
  return (
    <p className="text-danger text-sm" role="alert">
      The last PM agent run failed{' '}
      <RelativeTime value={initiative.pm_failed_at} /> with{' '}
      {initiative.pm_failure_code}.
    </p>
  )
}
