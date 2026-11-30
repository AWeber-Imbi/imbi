import { type ReactNode, useState } from 'react'

import { useMutation, useQueryClient } from '@tanstack/react-query'
import { FileCode2, Info } from 'lucide-react'
import { toast } from 'sonner'

import { createPrompt } from '@/api/endpoints'
import { NewPromptDialog } from '@/components/prompts/NewPromptDialog'
import { PromptEditor } from '@/components/prompts/PromptEditor'
import { usePromptOrg } from '@/components/prompts/promptOrg'
import { Button } from '@/components/ui/button'
import { useHasPermission } from '@/hooks/useHasPermission'
import { extractApiErrorDetail } from '@/lib/apiError'
import { queryKeys } from '@/lib/queryKeys'
import type { PromptCreate } from '@/types'

interface ServicePromptTabProps {
  /** Display name, for example "Assistant" or "Slackbot". */
  label: string
  /** Replaces the note about how the service picks its system prompt. */
  note?: ReactNode
  /** The service, which is also the prompt namespace. */
  service: 'imbi-api' | 'imbi-assistant' | 'imbi-slackbot'
  slug?: string
}

/** A prompt of a service, by default its system prompt, edited in
 * place through the CMS. */
export function ServicePromptTab({
  label,
  note,
  service,
  slug = 'system',
}: ServicePromptTabProps) {
  const noun = label.toLowerCase()
  const queryClient = useQueryClient()
  const orgSlug = usePromptOrg()
  const canCreate = useHasPermission('prompt:create')
  const [creating, setCreating] = useState(false)

  const create = useMutation({
    mutationFn: (body: PromptCreate) => createPrompt(body, orgSlug),
    onError: (err) => toast.error(extractApiErrorDetail(err)),
    onSuccess: async () => {
      setCreating(false)
      await queryClient.invalidateQueries({
        queryKey: queryKeys.prompts(),
      })
    },
  })

  return (
    <div className="space-y-4">
      <div
        className="border-tertiary bg-secondary text-secondary flex items-center gap-2 rounded-md border px-3 py-2 text-sm"
        style={{ borderWidth: '0.5px' }}
      >
        <Info className="size-3.5 flex-none" />
        {note ?? (
          <>
            Without a system-prompt override, {service} uses the version that
            its configured prompt reference points at (default{' '}
            {`${service}/${slug}@stable`}). If that label does not exist, it
            uses the version that the default label of this prompt points at. If
            neither label exists, it uses its built-in prompt. Run imbi-api
            setup-prompts to create a missing prompt.
          </>
        )}
      </div>
      <PromptEditor
        emptyState={
          <div className="grid place-items-center py-16">
            <div className="max-w-sm text-center">
              <div className="bg-secondary text-tertiary mx-auto mb-3 grid size-11 place-items-center rounded-lg">
                <FileCode2 className="size-5" />
              </div>
              <div className="text-primary text-[15px] font-medium">
                The {noun} prompt is not in the CMS yet
              </div>
              <p className="text-secondary mt-1 text-sm">
                Create {service}/{slug} to version the {noun} prompt, model, and
                parameters.
              </p>
              {canCreate && (
                <Button
                  className="mt-4"
                  onClick={() => setCreating(true)}
                  size="sm"
                >
                  Create {noun} prompt
                </Button>
              )}
            </div>
          </div>
        }
        namespace={service}
        slug={slug}
      />
      {creating && (
        <NewPromptDialog
          defaults={{
            name: slug === 'system' ? `${label} system prompt` : label,
            namespace: service,
            slug,
            type: 'core_system',
          }}
          locked
          namespaces={[service]}
          onClose={() => setCreating(false)}
          onSubmit={(body) => create.mutate(body)}
          open
          pending={create.isPending}
        />
      )}
    </div>
  )
}
