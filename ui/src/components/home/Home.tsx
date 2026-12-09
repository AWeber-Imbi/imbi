import { useParams } from 'react-router-dom'

import { PageTabs, ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'

import { ConnectionsBanner } from './ConnectionsBanner'
import { Overview } from './Overview'
import { TodoTab } from './TodoTab'

// Each tab is a URL. `/dashboard` opens To do.
const TABS = [
  { id: 'todo', label: 'To do', path: '/dashboard/todo' },
  { id: 'overview', label: 'Overview', path: '/dashboard/overview' },
]

/** Home: what waits on the user, and the organization at a glance. */
export function Home() {
  const { tab } = useParams<{ tab?: string }>()
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug
  const active = tab === 'overview' ? 'overview' : 'todo'
  return (
    <ZonePage>
      {!orgSlug ? (
        <p className="text-tertiary text-sm">
          Select an organization to see its overview.
        </p>
      ) : (
        <div className="flex flex-col gap-4">
          <ConnectionsBanner orgSlug={orgSlug} />
          <PageTabs active={active} tabs={TABS} />
          {active === 'todo' ? (
            <TodoTab orgSlug={orgSlug} />
          ) : (
            <Overview orgSlug={orgSlug} />
          )}
        </div>
      )}
    </ZonePage>
  )
}
