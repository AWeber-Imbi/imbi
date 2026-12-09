import { useSearchParams } from 'react-router-dom'

import { PromptLibrary } from '@/components/prompts/PromptLibrary'
import { PromptOrgContext } from '@/components/prompts/promptOrg'
import { ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'

/**
 * Automate › Prompts: the prompts of the selected organization. A null
 * prompt organization means the defaults, so the library does not render
 * without an organization. An open prompt (`?prompt=`) is the page entity.
 */
export function PromptsPage() {
  const orgSlug = useOrganization().selectedOrganization?.slug
  const ref = useSearchParams()[0].get('prompt') ?? undefined
  return (
    <ZonePage entity={ref}>
      {orgSlug ? (
        <PromptOrgContext.Provider value={orgSlug}>
          <PromptLibrary key={orgSlug} showTitle={false} />
        </PromptOrgContext.Provider>
      ) : (
        <div className="text-tertiary py-12 text-center">
          Select an organization to manage prompts.
        </div>
      )}
    </ZonePage>
  )
}
