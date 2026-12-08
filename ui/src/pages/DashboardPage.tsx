import { Dashboard } from '@/components/Dashboard'
import { usePageTitle } from '@/hooks/usePageTitle'

export function DashboardPage() {
  usePageTitle('Dashboard')
  return (
    <main className="pt-16">
      <Dashboard />
    </main>
  )
}
