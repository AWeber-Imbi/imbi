import { useEffect, useState } from 'react'

import { useParams } from 'react-router-dom'

import { useTicket } from '@/components/agents/taskQueries'
import { TasksPage } from '@/components/agents/TasksPage'
import { ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'

/**
 * Work › Tickets. The inbox and the open ticket fill the viewport under
 * the title: the height is the viewport less the top chrome
 * (--app-top), the
 * padding (4rem) and the breadcrumb and title (about 5.5rem).
 *
 * The org in the URL becomes the selected org before the page gate
 * runs: the gate checks `ticket:read` in the selected org.
 */
export function TicketsPage() {
  const { action, slug } = useParams<{ action?: string; slug?: string }>()
  const { organizations, selectedOrganization, setSelectedOrganization } =
    useOrganization()
  const urlOrg = organizations.find((o) => o.slug === slug)
  // Select the URL org once per URL; a later change in the header wins
  // (TasksPage then closes the ticket).
  const [synced, setSynced] = useState<string>()
  const switching =
    !!urlOrg &&
    synced !== urlOrg.slug &&
    urlOrg.slug !== selectedOrganization?.slug
  const selectedSlug = selectedOrganization?.slug
  useEffect(() => {
    if (!urlOrg || synced === urlOrg.slug) return
    // Synced once the URL org is selected, not when it is requested.
    if (selectedSlug === urlOrg.slug) setSynced(urlOrg.slug)
    else setSelectedOrganization(urlOrg)
  }, [urlOrg, synced, selectedSlug, setSelectedOrganization])
  // An old link (`/tickets/<short id>/<tab>`) has no org: TasksPage
  // redirects it.
  const shortId = urlOrg ? action : undefined
  const { data: ticket } = useTicket(urlOrg?.slug ?? '', shortId ?? '')
  if (switching) return null
  return (
    <ZonePage
      entity={ticket ? `${ticket.short_id}: ${ticket.title}` : shortId}
      oneLine
    >
      <div
        className="border-tertiary overflow-hidden rounded-lg border"
        style={{ height: 'calc(100vh - var(--app-top) - 9.5rem)' }}
      >
        <TasksPage />
      </div>
    </ZonePage>
  )
}
