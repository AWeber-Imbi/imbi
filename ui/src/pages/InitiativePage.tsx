import { Navigate, useParams } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'

import { countInitiativeProposals } from '@/api/endpoints'
import { TicketBoard } from '@/components/agents/TicketBoard'
import {
  initiativePath,
  useInitiative,
} from '@/components/initiatives/initiativeData'
import { InitiativeDecisions } from '@/components/initiatives/InitiativeDecisions'
import { InitiativeDocuments } from '@/components/initiatives/InitiativeDocuments'
import { InitiativeNumbers } from '@/components/initiatives/InitiativeNumbers'
import { InitiativeOverview } from '@/components/initiatives/InitiativeOverview'
import { InitiativePM } from '@/components/initiatives/InitiativePM'
import { InitiativeProcess } from '@/components/initiatives/InitiativeProcess'
import { InitiativeSettings } from '@/components/initiatives/InitiativeSettings'
import { InitiativeTargets } from '@/components/initiatives/InitiativeTargets'
import { InitiativeTickets } from '@/components/initiatives/InitiativeTickets'
import { PMFailure } from '@/components/initiatives/PMFailure'
import { StatusActions } from '@/components/initiatives/StatusActions'
import { ErrorBanner } from '@/components/ui/error-banner'
import { Sk } from '@/components/ui/skeleton'
import { PageTabs, ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useTopic } from '@/hooks/useRealtime'
import { queryKeys } from '@/lib/queryKeys'

const TABS = [
  ['overview', 'Overview'],
  ['pm', 'PM'],
  ['tickets', 'Tickets'],
  ['board', 'Board'],
  ['process', 'Process'],
  ['targets', 'Targets'],
  ['documents', 'Documents'],
  ['decisions', 'Decisions'],
  ['numbers', 'Numbers'],
  ['settings', 'Settings'],
] as const

/** Work › Initiatives › an initiative. */
export function InitiativePage() {
  const {
    key = '',
    subAction,
    subId,
    tab = 'overview',
  } = useParams<{
    key: string
    subAction?: string
    subId?: string
    tab?: string
  }>()
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  useTopic(!!orgSlug && !!key && `initiative:${orgSlug}:${key.toUpperCase()}`)
  // The PM agent records and clears its failures in the background.
  const { data: initiative, error } = useInitiative(
    orgSlug,
    key,
    tab === 'pm' && 30_000,
  )
  // The count of the pending decisions on their tab.
  const pending = useQuery({
    enabled: !!orgSlug && !!key,
    queryFn: ({ signal }) =>
      countInitiativeProposals(orgSlug, key.toUpperCase(), {}, signal),
    queryKey: queryKeys.initiatives(
      orgSlug,
      key.toUpperCase(),
      'proposals',
      'pending',
    ),
    refetchInterval: 60_000,
  }).data?.pending
  if (!TABS.some(([id]) => id === tab))
    return <Navigate replace to={initiativePath(key)} />
  // A failed refresh keeps the page, with the edits in its form.
  if (error && !initiative)
    return <ErrorBanner error={error} title="Failed to load the initiative" />
  return (
    <ZonePage
      actions={
        initiative && (
          <StatusActions initiative={initiative} orgSlug={orgSlug} />
        )
      }
      entity={initiative?.name ?? key}
      loading={!initiative}
      note={initiative?.key}
    >
      {!initiative ? (
        <div aria-busy className="space-y-4">
          <Sk h={40} />
          <Sk h={240} />
        </div>
      ) : (
        <>
          <PageTabs
            active={tab}
            tabs={TABS.map(([id, label]) => ({
              gate:
                id === 'tickets' || id === 'board'
                  ? { anyPermission: ['ticket:read'] }
                  : undefined,
              id,
              label:
                id === 'tickets'
                  ? `${label} ${initiative.open_tickets}`
                  : id === 'decisions' && pending
                    ? `${label} ${pending}`
                    : label,
              path: initiativePath(
                initiative.key,
                ...(id === 'overview' ? [] : [id]),
              ),
            }))}
          />
          <PMFailure initiative={initiative} />
          {tab === 'pm' && (
            <InitiativePM
              initiative={initiative}
              key={initiative.id}
              orgSlug={orgSlug}
            />
          )}
          {tab === 'overview' && (
            <InitiativeOverview initiative={initiative} orgSlug={orgSlug} />
          )}
          {tab === 'tickets' && (
            <InitiativeTickets initiative={initiative} orgSlug={orgSlug} />
          )}
          {tab === 'board' && (
            <TicketBoard
              filter={{ initiative: [initiative.key] }}
              key={initiative.id}
              orgSlug={orgSlug}
            />
          )}
          {tab === 'documents' && (
            <InitiativeDocuments
              initialAction={subAction}
              initialDocumentId={subId}
              initiativeKey={initiative.key}
              orgSlug={orgSlug}
            />
          )}
          {tab === 'decisions' && (
            <InitiativeDecisions
              initiative={initiative}
              open={subId}
              orgSlug={orgSlug}
            />
          )}
          {tab === 'numbers' && (
            <InitiativeNumbers initiative={initiative} orgSlug={orgSlug} />
          )}
          {tab === 'process' && (
            <InitiativeProcess
              initiative={initiative}
              key={initiative.id}
              linked={subId}
              orgSlug={orgSlug}
            />
          )}
          {tab === 'targets' && (
            <InitiativeTargets
              initiative={initiative}
              key={initiative.id}
              orgSlug={orgSlug}
            />
          )}
          {tab === 'settings' && (
            <InitiativeSettings
              initiative={initiative}
              key={initiative.id}
              orgSlug={orgSlug}
            />
          )}
        </>
      )}
    </ZonePage>
  )
}
