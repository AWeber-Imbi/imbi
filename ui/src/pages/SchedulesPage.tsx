import { ScheduledJobsManagement } from '@/components/admin/ScheduledJobsManagement'
import { ZonePage } from '@/components/ZonePage'

/** Automate › Schedules: the jobs that imbi-scheduler fires. */
export function SchedulesPage() {
  return (
    <ZonePage>
      <ScheduledJobsManagement />
    </ZonePage>
  )
}
