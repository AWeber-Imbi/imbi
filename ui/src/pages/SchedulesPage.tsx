import { Link } from 'react-router-dom'

import { Plus } from 'lucide-react'

import { ScheduledJobsManagement } from '@/components/admin/ScheduledJobsManagement'
import { Button } from '@/components/ui/button'
import { ZonePage } from '@/components/ZonePage'
import { useAdminNav } from '@/hooks/useAdminNav'
import { useHasPermission } from '@/hooks/useHasPermission'

/** Automate › Schedules: the jobs that imbi-scheduler fires. */
export function SchedulesPage() {
  const { createPath, viewMode } = useAdminNav('/schedules')
  const canCreate = useHasPermission('scheduled_task:create')
  return (
    <ZonePage
      actions={
        viewMode === 'list' &&
        canCreate && (
          <Button asChild>
            <Link to={createPath}>
              <Plus className="mr-2 size-4" />
              New job
            </Link>
          </Button>
        )
      }
    >
      <ScheduledJobsManagement />
    </ZonePage>
  )
}
