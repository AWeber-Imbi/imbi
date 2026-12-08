import { Admin } from '@/components/Admin'
import { usePageTitle } from '@/hooks/usePageTitle'

export function AdminPage() {
  usePageTitle('Admin')
  return (
    <main className="pt-16">
      <Admin />
    </main>
  )
}
