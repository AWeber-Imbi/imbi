import { PromptLibrary } from '@/components/prompts/PromptLibrary'
import { PromptOrgContext } from '@/components/prompts/promptOrg'
import { ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'

/**
 * Automate › Prompts: the prompts of the selected organization. A null
 * prompt organization means the defaults, so the library does not render
 * without an organization.
 */
export function PromptsPage() {
  const orgSlug = useOrganization().selectedOrganization?.slug
  return (
    <ZonePage>
      {orgSlug ? (
        <PromptOrgContext.Provider value={orgSlug}>
          <PromptLibrary key={orgSlug} />
        </PromptOrgContext.Provider>
      ) : (
        <div className="py-12 text-center text-tertiary">
          Select an organization to manage prompts.
        </div>
      )}
    </ZonePage>
  )
}
