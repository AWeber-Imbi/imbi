import { Copy } from 'lucide-react'
import { toast } from 'sonner'

import { Button } from '@/components/ui/button'
import { IconTooltip } from '@/components/ui/tooltip'
import { useClipboard } from '@/hooks/useClipboard'

/** A row id, shortened, that copies the full id to the clipboard. */
export function CopyId({ id }: { id: string }) {
  const { copy } = useClipboard()
  return (
    <IconTooltip label={id}>
      <Button
        aria-label={`Copy id ${id}`}
        className="text-secondary hover:text-primary h-auto gap-1 p-0 font-mono text-xs"
        onClick={() =>
          void copy(id).then((ok) =>
            ok
              ? toast.success('Id copied')
              : toast.error('Could not copy the id'),
          )
        }
        variant="ghost"
      >
        {id.slice(0, 8)}
        <Copy className="size-3" />
      </Button>
    </IconTooltip>
  )
}
