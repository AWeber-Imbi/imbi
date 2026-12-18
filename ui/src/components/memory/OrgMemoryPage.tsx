import { useMutation } from '@tanstack/react-query'
import { Download } from 'lucide-react'

import { exportMemory } from '@/api/memory'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { useOrganization } from '@/contexts/OrganizationContext'
import { downloadBlob } from '@/lib/csv'

import { MemoryPanel } from './MemoryPanel'

/** Settings › Organization › Memory: the `org/` folder, and an export. */
export function OrgMemoryPage() {
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  const download = useMutation({
    mutationFn: () => exportMemory(orgSlug),
    onSuccess: (blob) => downloadBlob(`${orgSlug}-memory.zip`, blob),
  })
  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center justify-between gap-4">
        <p className="text-secondary text-sm">
          What Imbi remembers about the organization. Agents, workflows and
          people read these files.
        </p>
        <Button
          disabled={download.isPending}
          onClick={() => download.mutate()}
          size="sm"
          variant="outline"
        >
          <Download className="size-4" /> Export all
        </Button>
      </div>
      {download.error && (
        <ErrorBanner error={download.error} title="Failed to export memory" />
      )}
      <MemoryPanel folder="org/" />
    </div>
  )
}
