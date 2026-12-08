import { Settings } from '@/components/Settings'
import { usePageTitle } from '@/hooks/usePageTitle'

export function SettingsPage() {
  usePageTitle('Settings')
  return (
    <main className="pt-16">
      <Settings />
    </main>
  )
}
