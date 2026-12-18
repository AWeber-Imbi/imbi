import { Download } from 'lucide-react'

import { exportMemory } from '@/api/memory'
import { Button } from '@/components/ui/button'
import { useOrganization } from '@/contexts/OrganizationContext'
import { downloadBlob } from '@/lib/csv'

import { MemoryPanel } from './MemoryPanel'

/** Settings › Organization › Memory: the `org/` folder, and an export. */
export function OrgMemoryPage() {
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center justify-between gap-4">
        <p className="text-secondary text-sm">
          What Imbi remembers about the organization. Agents, workflows and
          people read these files.
        </p>
        <Button
          onClick={async () =>
            downloadBlob(`${orgSlug}-memory.zip`, await exportMemory(orgSlug))
          }
          size="sm"
          variant="outline"
        >
          <Download className="size-4" /> Export all
        </Button>
      </div>
      <MemoryPanel folder="org/" />
    </div>
  )
}
