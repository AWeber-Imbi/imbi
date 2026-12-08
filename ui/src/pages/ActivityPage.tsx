import { OperationsLogReport } from '@/components/reports/OperationsLogReport'
import { ZonePage } from '@/components/ZonePage'

/** Work › Activity: the operations log of the organization. */
export function ActivityPage() {
  return (
    <ZonePage>
      <OperationsLogReport />
    </ZonePage>
  )
}
