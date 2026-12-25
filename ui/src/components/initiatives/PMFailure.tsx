import { RelativeTime } from '@/components/ui/RelativeTime'

import { usePMRuns } from './pmRuns'

/** The time and error code of the last PM run, when it failed. */
export function PMFailure({
  initiativeKey,
  orgSlug,
}: {
  initiativeKey: string
  orgSlug: string
}) {
  const { data } = usePMRuns(orgSlug, initiativeKey)
  if (!data?.failed_at) return null
  return (
    <p className="text-danger text-sm" role="alert">
      The last PM agent run failed <RelativeTime value={data.failed_at} /> with{' '}
      {data.code}.
    </p>
  )
}
