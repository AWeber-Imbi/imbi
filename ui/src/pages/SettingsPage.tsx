import { SettingsArea } from '@/components/settings/SettingsArea'
import { usePageTitle } from '@/hooks/usePageTitle'

export function SettingsPage() {
  usePageTitle('Settings')
  return (
    <main>
      <SettingsArea />
    </main>
  )
}
