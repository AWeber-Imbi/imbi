import { useState } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Pause, Play } from 'lucide-react'
import { toast } from 'sonner'

import type { PausableService, ServicePause } from '@/api/endpoints'
import { getServicePauses, pauseService, resumeService } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { FormField } from '@/components/ui/form-field'
import { Input } from '@/components/ui/input'
import { extractApiErrorDetail } from '@/lib/apiError'
import { formatRelativeDate } from '@/lib/formatDate'

const QUERY_KEY = ['service-pauses']
const POLL_MS = 5000

const LABELS: Record<PausableService, string> = {
  harness: 'Agent harness',
  scheduler: 'Scheduler',
  workflows: 'Workflow engine',
}

// Pause the services that claim work (ADR 0034). A paused service starts
// no new work and finishes what it started; the row shows "Drained" when
// nothing is left, so a deploy or maintenance window can begin.
export function ServicePauses() {
  const queryClient = useQueryClient()
  const [pausing, setPausing] = useState<null | PausableService>(null)
  const query = useQuery({
    queryFn: ({ signal }) => getServicePauses(signal),
    queryKey: QUERY_KEY,
    // Poll while a service drains, so "Drained" appears without a reload.
    refetchInterval: (q) =>
      q.state.data?.some((s) => s.paused && s.in_flight !== 0)
        ? POLL_MS
        : false,
  })
  // Refetch after each mutation settles, so a late response to a
  // concurrent Pause or Resume cannot restore an older list.
  const onSettled = () => queryClient.invalidateQueries({ queryKey: QUERY_KEY })
  const onError = (err: Error) =>
    toast.error(extractApiErrorDetail(err) ?? 'Failed to change the service')
  const pause = useMutation({
    mutationFn: ({
      reason,
      service,
    }: {
      reason: string
      service: PausableService
    }) => pauseService(service, reason),
    onError,
    onSettled,
  })
  const resume = useMutation({
    mutationFn: resumeService,
    onError,
    onSettled,
  })

  return (
    <section className="space-y-3">
      <div>
        <h2 className="text-primary text-sm font-medium">Services</h2>
        <p className="text-secondary text-sm">
          Pause a service to stop new work and let the work in progress finish.
        </p>
      </div>
      <Card>
        <CardContent className="divide-border/50 divide-y p-0">
          {query.isError ? (
            <div className="text-destructive py-6 text-center text-sm">
              {extractApiErrorDetail(query.error) ??
                'Failed to load the services'}
            </div>
          ) : query.isPending ? (
            <div className="text-tertiary py-6 text-center text-sm">
              Loading services…
            </div>
          ) : (
            query.data.map((s) => (
              <div
                className="flex items-center gap-4 px-4 py-3"
                key={s.service}
              >
                <div className="min-w-0 flex-1">
                  <div className="text-primary text-sm font-medium">
                    {LABELS[s.service]}
                  </div>
                  {s.paused && (
                    <div className="text-tertiary mt-0.5 text-xs">
                      Paused {formatRelativeDate(s.paused_at)}
                      {s.paused_by ? ` by ${s.paused_by}` : ''}
                      {s.reason ? ` — ${s.reason}` : ''}
                    </div>
                  )}
                </div>
                <PauseStatus pause={s} />
                <Button
                  disabled={s.paused ? resume.isPending : pause.isPending}
                  onClick={() =>
                    s.paused ? resume.mutate(s.service) : setPausing(s.service)
                  }
                  size="sm"
                  variant="outline"
                >
                  {s.paused ? (
                    <Play className="size-3.5" />
                  ) : (
                    <Pause className="size-3.5" />
                  )}
                  {s.paused ? 'Resume' : 'Pause'}
                </Button>
              </div>
            ))
          )}
        </CardContent>
      </Card>
      {pausing && (
        <PauseDialog
          onClose={() => setPausing(null)}
          onConfirm={(reason) => {
            pause.mutate({ reason, service: pausing })
            setPausing(null)
          }}
          service={pausing}
        />
      )}
    </section>
  )
}

function PauseDialog({
  onClose,
  onConfirm,
  service,
}: {
  onClose: () => void
  onConfirm: (reason: string) => void
  service: PausableService
}) {
  const [reason, setReason] = useState('')
  return (
    <Dialog onOpenChange={(open) => !open && onClose()} open>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Pause {LABELS[service]}?</DialogTitle>
          <DialogDescription>
            It starts no new work until you resume it. Work in progress
            continues to its end.
          </DialogDescription>
        </DialogHeader>
        <div className="p-6">
          <FormField htmlFor="pause-reason" label="Reason">
            <Input
              id="pause-reason"
              maxLength={1000}
              onChange={(e) => setReason(e.target.value)}
              placeholder="For example: deploy 2.67.0"
              value={reason}
            />
          </FormField>
        </div>
        <DialogFooter>
          <Button onClick={onClose} variant="outline">
            Cancel
          </Button>
          <Button onClick={() => onConfirm(reason.trim())}>Pause</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function PauseStatus({ pause }: { pause: ServicePause }) {
  // `null`: the API cannot count the work, so it never shows "Drained".
  const count = `${pause.in_flight ?? 'unknown'} in progress`
  if (pause.paused && pause.in_flight === 0) {
    return <span className="text-success shrink-0 text-xs">Drained</span>
  }
  if (pause.paused) {
    return (
      <span className="text-amber-text shrink-0 text-xs">
        Draining — {count}
      </span>
    )
  }
  return (
    <span className="text-tertiary shrink-0 text-xs">Running — {count}</span>
  )
}
