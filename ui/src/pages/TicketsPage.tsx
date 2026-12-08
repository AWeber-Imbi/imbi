import { TasksPage } from '@/components/agents/TasksPage'
import { usePageTitle } from '@/hooks/usePageTitle'

export function TicketsPage() {
  usePageTitle('Tickets')
  return (
    <main className="pt-16">
      <TasksPage />
    </main>
  )
}
