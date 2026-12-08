import { WaitingOnMe } from '@/components/agents/WaitingOnMe'
import { usePageTitle } from '@/hooks/usePageTitle'

export function WaitingPage() {
  usePageTitle('Waiting on me')
  return (
    <main className="pt-16">
      <WaitingOnMe />
    </main>
  )
}
