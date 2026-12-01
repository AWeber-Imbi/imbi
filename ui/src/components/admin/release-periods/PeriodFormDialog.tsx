import { useState } from 'react'

import { Lock } from 'lucide-react'

import type { ReleasePeriod, ReleasePeriodCreate } from '@/api/releasePeriods'
import { Alert } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { EnvironmentBadge } from '@/components/ui/environment-badge'
import { FormField } from '@/components/ui/form-field'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { todayIn } from '@/lib/releasePeriodDates'
import { sortEnvironments } from '@/lib/utils'
import type { Environment } from '@/types'

/** Create or edit a period. Ended periods keep dates and environments. */
export function PeriodFormDialog({
  environments,
  isSaving,
  onClose,
  onSave,
  period,
  timezone,
}: {
  environments: Environment[]
  isSaving: boolean
  onClose: () => void
  onSave: (values: ReleasePeriodCreate) => void
  period: null | ReleasePeriod
  timezone: string
}) {
  const [name, setName] = useState(period?.name ?? '')
  const [description, setDescription] = useState(period?.description ?? '')
  const [start, setStart] = useState(period?.start_date ?? '')
  const [end, setEnd] = useState(period?.end_date ?? '')
  const [selected, setSelected] = useState<string[]>(period?.environments ?? [])
  const ended = period?.state === 'past'
  const today = todayIn(timezone)
  const activeNow = !ended && !!start && !!end && start <= today && today <= end
  const valid =
    !!name.trim() && !!start && !!end && end >= start && selected.length > 0
  const ordered = sortEnvironments(environments)
  const blockedNames = ordered
    .filter((e) => selected.includes(e.slug))
    .map((e) => e.name)

  const toggle = (slug: string, on: boolean) =>
    setSelected((s) => (on ? [...s, slug] : s.filter((x) => x !== slug)))

  return (
    <Dialog onOpenChange={(open) => !open && onClose()} open>
      <DialogContent className="max-w-xl">
        <DialogHeader>
          <DialogTitle>
            {period ? 'Edit release period' : 'New release period'}
          </DialogTitle>
          <DialogDescription>
            Dates are inclusive in {timezone}.
            {ended &&
              ' This period has ended: only the name and description can change.'}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-4 p-6">
          <FormField htmlFor="period-name" label="Name" required>
            <Input
              id="period-name"
              onChange={(e) => setName(e.target.value)}
              value={name}
            />
          </FormField>
          <FormField htmlFor="period-description" label="Description">
            <Textarea
              id="period-description"
              onChange={(e) => setDescription(e.target.value)}
              value={description}
            />
          </FormField>
          <div className="grid grid-cols-2 gap-4">
            <FormField htmlFor="period-start" label="Start date" required>
              <Input
                disabled={ended}
                id="period-start"
                onChange={(e) => setStart(e.target.value)}
                type="date"
                value={start}
              />
            </FormField>
            <FormField htmlFor="period-end" label="End date" required>
              <Input
                disabled={ended}
                id="period-end"
                min={start || undefined}
                onChange={(e) => setEnd(e.target.value)}
                type="date"
                value={end}
              />
            </FormField>
          </div>
          <FormField label="Environments to block" required>
            <div className="divide-tertiary border-secondary divide-y rounded-lg border">
              {ordered.map((env) => (
                <label
                  className="flex items-center gap-3 px-3 py-2"
                  key={env.slug}
                >
                  <Checkbox
                    aria-label={env.name}
                    checked={selected.includes(env.slug)}
                    disabled={ended}
                    onCheckedChange={(on) => toggle(env.slug, on === true)}
                  />
                  <EnvironmentBadge
                    label_color={env.label_color}
                    name={env.name}
                    slug={env.slug}
                  />
                </label>
              ))}
            </div>
          </FormField>
          {activeNow && blockedNames.length > 0 && (
            <Alert
              icon={Lock}
              title="This period is active now"
              variant="warning"
            >
              Saving blocks deploys into {blockedNames.join(' and ')} until each
              change has an admin approval.
            </Alert>
          )}
        </div>
        <DialogFooter>
          <Button onClick={onClose} variant="outline">
            Cancel
          </Button>
          <Button
            disabled={isSaving || !valid}
            onClick={() =>
              onSave({
                description: description.trim() || null,
                end_date: end,
                environments: selected,
                name: name.trim(),
                start_date: start,
              })
            }
          >
            Save period
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
