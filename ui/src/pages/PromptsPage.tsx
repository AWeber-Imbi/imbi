import { useState } from 'react'

import { useSearchParams } from 'react-router-dom'

import { Plus } from 'lucide-react'

import { PromptLibrary } from '@/components/prompts/PromptLibrary'
import { PromptOrgContext } from '@/components/prompts/promptOrg'
import { Button } from '@/components/ui/button'
import { ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'

/**
 * Automate › Prompts: the prompts of the selected organization. A null
 * prompt organization means the defaults, so the library does not render
 * without an organization. An open prompt (`?prompt=`) is the page entity.
 */
export function PromptsPage() {
  const orgSlug = useOrganization().selectedOrganization?.slug
  const ref = useSearchParams()[0].get('prompt') ?? undefined
  const canCreate = useHasPermission('prompt:create', orgSlug ?? '')
  const [creating, setCreating] = useState(false)
  return (
    <ZonePage
      actions={
        orgSlug &&
        !ref &&
        canCreate && (
          <Button onClick={() => setCreating(true)}>
            <Plus className="mr-2 size-4" />
            New prompt
          </Button>
        )
      }
      entity={ref}
    >
      {orgSlug ? (
        <PromptOrgContext.Provider value={orgSlug}>
          <PromptLibrary
            creating={creating}
            key={orgSlug}
            onCreatingChange={setCreating}
          />
        </PromptOrgContext.Provider>
      ) : (
        <div className="text-tertiary py-12 text-center">
          Select an organization to manage prompts.
        </div>
      )}
    </ZonePage>
  )
}
