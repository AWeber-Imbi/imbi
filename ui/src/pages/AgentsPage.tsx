import { AgentsArea } from '@/components/agents/AgentsArea'
import { usePageTitle } from '@/hooks/usePageTitle'

export function AgentsPage() {
  usePageTitle('Agents')
  return (
    <main className="pt-16">
      <AgentsArea />
    </main>
  )
}
