import { OpenPullRequestsReport } from '@/components/reports/OpenPullRequestsReport'
import { ZonePage } from '@/components/ZonePage'

/** Work › Pull requests: the open pull requests of every project. */
export function PullRequestsPage() {
  return (
    <ZonePage>
      <OpenPullRequestsReport />
    </ZonePage>
  )
}
