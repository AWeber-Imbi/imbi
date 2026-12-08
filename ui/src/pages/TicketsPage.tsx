import { TasksPage } from '@/components/agents/TasksPage'
import { ZonePage } from '@/components/ZonePage'

/**
 * Work › Tickets. The inbox and the open ticket fill the viewport under
 * the title: the height is the viewport less the top chrome
 * (--app-top), the
 * padding (4rem) and the breadcrumb and title (about 5.5rem).
 */
export function TicketsPage() {
  return (
    <ZonePage>
      <div
        className="border-tertiary overflow-hidden rounded-lg border"
        style={{ height: 'calc(100vh - var(--app-top) - 9.5rem)' }}
      >
        <TasksPage />
      </div>
    </ZonePage>
  )
}
